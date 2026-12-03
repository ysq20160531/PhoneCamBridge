#!/usr/bin/env python3
# -*- coding: utf-8 -*-
"""
PhoneCamBridge - 手机 Wi-Fi 摄像头桥接器

把手机摄像头画面经 Wi-Fi 传到电脑，自由旋转 / 镜像 / 裁剪后，
输出成一个 OBS 可直接选用的虚拟摄像头（也可输出 MJPEG 地址给 OBS 媒体源）。

输入模式：
  1. 浏览器推流（免安装，Android / iOS 通用，HTTPS + WebSocket）
  2. 视频流地址（IP Webcam / DroidCam 等提供的 HTTP MJPEG 或 RTSP）
  3. 本地摄像头（用于测试）

输出：
  A. pyvirtualcam -> OBS Virtual Camera（OBS 里当普通摄像头用）
  B. http://<电脑IP>:8080/video （OBS 里用「媒体源」加载）

用法：
  python phone_cam_bridge.py
  python phone_cam_bridge.py --selftest    # 无 GUI 自检
"""

from __future__ import annotations

import argparse
import asyncio
import datetime
import ipaddress
import queue
import re
import socket
import ssl
import subprocess
import sys
import threading
import time
import traceback
from pathlib import Path

import cv2
import numpy as np

BASE_DIR = Path(__file__).resolve().parent
CERT_PATH = BASE_DIR / "cert.pem"
KEY_PATH = BASE_DIR / "key.pem"
PHONE_PAGE = BASE_DIR / "phone_page.html"

HTTPS_PORT = 8443
MJPEG_PORT = 8080

RESOLUTIONS = {
    "1280x720 横屏 (16:9)": (1280, 720),
    "1920x1080 横屏 (16:9)": (1920, 1080),
    "720x1280 竖屏 (9:16)": (720, 1280),
    "1080x1920 竖屏 (9:16)": (1080, 1920),
    "640x480 横屏 (4:3)": (640, 480),
    "480x640 竖屏 (4:3)": (480, 640),
    "960x960 方形 (1:1)": (960, 960),
}

ROTATIONS = {
    "不旋转 0°": 0,
    "顺时针 90°": 90,
    "旋转 180°": 180,
    "逆时针 90° (270°)": 270,
}

FIT_MODES = {
    "裁剪填满（无黑边，可能裁掉边缘）": "cover",
    "完整显示（保留黑边，不变形）": "contain",
    "拉伸铺满（画面会变形）": "stretch",
}


# --------------------------------------------------------------------------
# 工具函数
# --------------------------------------------------------------------------
_VIRTUAL_KEYWORDS = (
    "tun", "tailscale", "veth", "wsl", "hyper-v", "vmware", "virtualbox",
    "singbox", "docker", "loopback", "vpn", "蓝牙", "bluetooth", "virtual",
)


def _ipconfig_candidates() -> list[tuple[str, str, str]]:
    """Windows 下解析 ipconfig，返回 (网卡名, IPv4, 子网掩码)。"""
    if sys.platform != "win32":
        return []
    try:
        out = subprocess.run(
            ["ipconfig"], capture_output=True, text=True,
            encoding="gbk", errors="ignore", timeout=5,
        ).stdout
    except Exception:
        return []
    result = []
    current = None
    for raw in out.splitlines():
        line = raw.strip()
        if not line:
            continue
        # 网卡名行：以冒号结尾且含「适配器」/ adapter
        if line.endswith(":") and re.search(r"(适配器|adapter)", line, re.I):
            current = line.rstrip(":")
            continue
        m = re.search(r"IPv4[^:\n]*:\s*(\d+\.\d+\.\d+\.\d+)", line)
        if m and current:
            result.append((current, m.group(1), "255.255.255.0"))
            continue
        mm = re.search(r"(?:子网掩码|Subnet Mask)[^:\n]*:\s*(\d+\.\d+\.\d+\.\d+)",
                       line, re.I)
        if mm and result:
            name, ip, _ = result[-1]
            result[-1] = (name, ip, mm.group(1))
    return result


def _real_lan_interfaces() -> list[tuple[str, str]]:
    """排除 VPN / 虚拟网卡后的真实局域网 (IP, 掩码)。"""
    out = []
    for name, ip, mask in _ipconfig_candidates():
        if ip.startswith("127.") or ip.startswith("169.254."):
            continue
        if any(k in name.lower() for k in _VIRTUAL_KEYWORDS):
            continue
        out.append((ip, mask))
    return out


def broadcast_address(ip: str, mask: str) -> str:
    """根据 IP 和掩码计算定向广播地址（如 192.168.1.255）。"""
    try:
        raw = [int(ipaddress.IPv4Address(x)) for x in (ip, mask)]
        bcast = raw[0] | (~raw[1] & 0xFFFFFFFF)
        return str(ipaddress.IPv4Address(bcast))
    except Exception:
        parts = ip.split(".")
        return ".".join(parts[:3] + ["255"])


def local_ipv4() -> str:
    """获取真正连接局域网的 IPv4（排除 VPN / 虚拟网卡）。"""
    real = [ip for ip, _ in _real_lan_interfaces()]
    if real:
        # 优先家用路由器网段，其次按 10 / 172 / 192 顺序
        real.sort(key=lambda ip: (0 if ip.startswith("192.168.") else
                                  1 if ip.startswith("10.") else 2, ip))
        return real[0]

    s = socket.socket(socket.AF_INET, socket.SOCK_DGRAM)
    try:
        s.connect(("223.5.5.5", 80))
        return s.getsockname()[0]
    except Exception:
        pass
    finally:
        s.close()
    try:
        return socket.gethostbyname(socket.gethostname())
    except Exception:
        return "127.0.0.1"


def all_local_ips() -> list[str]:
    ips = {"127.0.0.1", local_ipv4()}
    ips.update(ip for ip, _ in _real_lan_interfaces())
    ips.update(ip for _, ip, _ in _ipconfig_candidates())
    try:
        for info in socket.getaddrinfo(socket.gethostname(), None, socket.AF_INET):
            ips.add(info[4][0])
    except Exception:
        pass
    return sorted(ips)


def ensure_ssl_cert() -> tuple[Path, Path]:
    """生成/更新自签名证书（含当前局域网 IP 的 SAN），供手机浏览器安全上下文使用。"""
    from cryptography import x509
    from cryptography.hazmat.primitives import hashes, serialization
    from cryptography.hazmat.primitives.asymmetric import rsa
    from cryptography.x509.oid import NameOID

    need_regen = not (CERT_PATH.exists() and KEY_PATH.exists())
    if not need_regen:
        try:
            cert = x509.load_pem_x509_certificate(CERT_PATH.read_bytes())
            san = cert.extensions.get_extension_for_class(x509.SubjectAlternativeName).value
            existing = {str(v) for v in san.get_values_for_type(x509.IPAddress)}
            need_regen = not set(all_local_ips()).issubset(existing)
        except Exception:
            need_regen = True

    if need_regen:
        key = rsa.generate_private_key(public_exponent=65537, key_size=2048)
        subject = issuer = x509.Name([
            x509.NameAttribute(NameOID.COMMON_NAME, "PhoneCamBridge"),
            x509.NameAttribute(NameOID.ORGANIZATION_NAME, "PhoneCamBridge"),
        ])
        san = x509.SubjectAlternativeName(
            [x509.DNSName("localhost")]
            + [x509.IPAddress(ipaddress.ip_address(ip)) for ip in all_local_ips()]
        )
        now = datetime.datetime.now(datetime.timezone.utc)
        cert = (
            x509.CertificateBuilder()
            .subject_name(subject)
            .issuer_name(issuer)
            .public_key(key.public_key())
            .serial_number(x509.random_serial_number())
            .not_valid_before(now - datetime.timedelta(days=1))
            .not_valid_after(now + datetime.timedelta(days=3650))
            .add_extension(san, critical=False)
            .sign(key, hashes.SHA256())
        )
        KEY_PATH.write_bytes(key.private_bytes(
            serialization.Encoding.PEM,
            serialization.PrivateFormat.TraditionalOpenSSL,
            serialization.NoEncryption(),
        ))
        CERT_PATH.write_bytes(cert.public_bytes(serialization.Encoding.PEM))
    return CERT_PATH, KEY_PATH


def transform_frame(
    frame: np.ndarray,
    rotation: int,
    mirror: bool,
    fit: str,
    out_w: int,
    out_h: int,
) -> np.ndarray:
    """旋转 / 镜像 / 按目标宽高比裁剪或补边。"""
    if rotation == 90:
        frame = cv2.rotate(frame, cv2.ROTATE_90_CLOCKWISE)
    elif rotation == 180:
        frame = cv2.rotate(frame, cv2.ROTATE_180)
    elif rotation == 270:
        frame = cv2.rotate(frame, cv2.ROTATE_90_COUNTERCLOCKWISE)

    if mirror:
        frame = cv2.flip(frame, 1)

    h, w = frame.shape[:2]
    if fit == "stretch":
        if (w, h) == (out_w, out_h):
            return frame
        return cv2.resize(frame, (out_w, out_h), interpolation=cv2.INTER_LINEAR)

    scale = (max(out_w / w, out_h / h) if fit == "cover"
             else min(out_w / w, out_h / h))
    nw, nh = max(1, round(w * scale)), max(1, round(h * scale))
    # 尺寸本来就一样时跳过 resize：竖屏 1080x1920 直接对应输出时能省下约 10ms/帧
    if (nw, nh) == (w, h):
        resized = frame
    else:
        resized = cv2.resize(frame, (nw, nh), interpolation=cv2.INTER_LINEAR)

    if fit == "cover":
        x0 = (nw - out_w) // 2
        y0 = (nh - out_h) // 2
        return resized[y0:y0 + out_h, x0:x0 + out_w]

    canvas = np.zeros((out_h, out_w, 3), dtype=np.uint8)
    x0 = (out_w - nw) // 2
    y0 = (out_h - nh) // 2
    canvas[y0:y0 + nh, x0:x0 + nw] = resized
    return canvas


def parse_phone_frame(data: bytes) -> tuple[str, bytes, dict | None]:
    """
    拆帧头，返回 (codec, payload, meta)。codec 为 "jpeg" 或 "h264"。

    原生 App 协议：'P' + version + rotation_code + facing + uint32 BE 长度 + 负载
      version 1 = JPEG，version 2 = H.264（Annex-B）
    旧版网页推流直接发纯 JPEG，自动兼容。
    """
    if len(data) >= 8 and data[0:1] == b"P" and data[1] in (1, 2):
        length = int.from_bytes(data[4:8], "big")
        if 0 < length <= len(data) - 8:
            meta = {
                "rotation": (data[2] % 4) * 90,
                "facing": "front" if data[3] else "back",
            }
            return ("h264" if data[1] == 2 else "jpeg"), data[8:8 + length], meta
    return "jpeg", data, None


def decode_phone_frame(data: bytes) -> tuple[np.ndarray | None, dict | None]:
    """兼容旧接口：只处理 JPEG 帧（H.264 需要按连接维护解码器状态）。"""
    codec, payload, meta = parse_phone_frame(data)
    if codec != "jpeg":
        return None, meta
    frame = cv2.imdecode(np.frombuffer(payload, dtype=np.uint8), cv2.IMREAD_COLOR)
    return frame, meta


class H264Decoder:
    """
    把手机推来的 H.264 Annex-B 码流解成 BGR 帧。

    手机端每个关键帧前面都拼了 SPS/PPS，所以任何时刻接入都能独立解码，
    不需要额外的握手或参数集交换。
    """

    def __init__(self) -> None:
        self._ctx = None
        self._error: str | None = None
        self.frames = 0
        self.last_error: str | None = None
        self.errors = 0

    def _ensure(self) -> bool:
        if self._ctx is not None:
            return True
        try:
            import av
        except ImportError as exc:  # pragma: no cover
            self._error = f"缺少 PyAV，请运行 pip install av（{exc}）"
            return False
        try:
            self._ctx = av.CodecContext.create("h264", "r")
            try:
                self._ctx.flags |= av.codec.context.Flags.low_delay
            except Exception:
                pass
        except Exception as exc:  # pragma: no cover
            self._error = f"H.264 解码器初始化失败：{exc}"
            return False
        return True

    def reset(self) -> None:
        self._ctx = None

    def decode(self, data: bytes) -> np.ndarray | None:
        """解出一帧 BGR；没有完整帧返回 None。码流损坏时自动重建解码器。"""
        if not self._ensure():
            raise RuntimeError(self._error)
        last = None
        try:
            for packet in self._ctx.parse(data):
                for frame in self._ctx.decode(packet):
                    last = frame.to_ndarray(format="bgr24")
        except Exception as exc:
            # 丢包/码流损坏：记下原因再重建解码器，等下一个关键帧（每秒一个）自动恢复
            self.last_error = f"{type(exc).__name__}: {exc}"
            self.errors += 1
            self.reset()
            return None
        if last is not None:
            self.frames += 1
        return last


def selftest_frame_encoding() -> None:
    """验证协议解析（自检用）。"""
    jpeg = cv2.imencode(".jpg", np.zeros((480, 640, 3), np.uint8))[1].tobytes()
    frame = np.zeros((8 + len(jpeg)), dtype=np.uint8)
    frame[0] = ord("P")
    frame[1] = 1
    frame[2] = 1
    frame[3] = 0
    frame[4:8] = np.frombuffer(len(jpeg).to_bytes(4, "big"), dtype=np.uint8)
    frame[8:] = np.frombuffer(jpeg, dtype=np.uint8)
    img, meta = decode_phone_frame(frame.tobytes())
    assert img is not None and meta == {"rotation": 90, "facing": "back"}
    img2, meta2 = decode_phone_frame(jpeg)
    assert img2 is not None and meta2 is None


# --------------------------------------------------------------------------
# 画面处理 + 输出引擎
# --------------------------------------------------------------------------
class FrameEngine:
    def __init__(self, log, config: dict):
        self.log = log
        self.cfg = config
        self.running = False
        self.raw_q: queue.Queue = queue.Queue(maxsize=2)
        self.preview_q: queue.Queue = queue.Queue(maxsize=1)
        self.latest_jpeg: bytes | None = None
        self.latest_meta: dict | None = None
        self.thread: threading.Thread | None = None
        self.vcam = None
        self._vcam_key = None
        self.source_thread: threading.Thread | None = None
        self.cap = None
        self.last_frame_time = 0.0
        self.fps_counter = 0
        self.fps_time = time.time()
        self.current_fps = 0.0
        # 收到帧的速率（网络侧），和 current_fps（处理/输出侧）分开统计，
        # 这样一眼就能看出瓶颈在网络还是在电脑端处理。
        self.recv_counter = 0
        self.recv_time = time.time()
        self.recv_fps = 0.0
        # GUI 缩略图的目标尺寸（由界面按面板实际大小设置）
        self.preview_box = (640, 400)

    # ---- 输入源 ----
    def start_source(self) -> None:
        mode = self.cfg["source_mode"]
        if mode != "browser":
            self.latest_meta = None
        if mode == "browser":
            self.log("输入源：等待手机浏览器推流")
        elif mode == "url":
            self.cap = cv2.VideoCapture(self.cfg["url"], cv2.CAP_FFMPEG)
            if not self.cap.isOpened():
                raise RuntimeError(f"无法打开视频流：{self.cfg['url']}")
            self.log(f"输入源已连接：{self.cfg['url']}")
            self.source_thread = threading.Thread(target=self._read_cap, daemon=True)
            self.source_thread.start()
        else:
            idx = int(self.cfg.get("camera_index", 0))
            self.cap = cv2.VideoCapture(idx)
            if not self.cap.isOpened():
                raise RuntimeError(f"无法打开本地摄像头 {idx}")
            self.log(f"输入源：本地摄像头 {idx}")
            self.source_thread = threading.Thread(target=self._read_cap, daemon=True)
            self.source_thread.start()

    def _read_cap(self) -> None:
        while self.running and self.cap is not None:
            ok, frame = self.cap.read()
            if not ok:
                time.sleep(0.1)
                continue
            self.push_frame(frame)
        if self.cap is not None:
            self.cap.release()
            self.cap = None

    def push_frame(self, frame: np.ndarray, meta: dict | None = None) -> None:
        """收到一帧（来自 WebSocket 或 VideoCapture），只保留最新帧。"""
        if frame is None or not self.running:
            return
        if meta is not None:
            self.latest_meta = meta
        if self.raw_q.full():
            try:
                self.raw_q.get_nowait()
            except queue.Empty:
                pass
        self.raw_q.put_nowait(frame)
        self.last_frame_time = time.time()

        # 网络侧收帧速率统计
        self.recv_counter += 1
        now = self.last_frame_time
        if now - self.recv_time >= 1.0:
            self.recv_fps = self.recv_counter / (now - self.recv_time)
            self.recv_counter = 0
            self.recv_time = now

    # ---- 输出 ----
    def _ensure_vcam(self, w: int, h: int, fps: int) -> None:
        if not self.cfg.get("use_vcam", True):
            if self.vcam is not None:
                self.vcam.close()
                self.vcam = None
            return
        key = (w, h, fps)
        if self._vcam_key == key and self.vcam is not None:
            return
        import pyvirtualcam
        if self.vcam is not None:
            try:
                self.vcam.close()
            except Exception:
                pass
            self.vcam = None
        self.vcam = pyvirtualcam.Camera(width=w, height=h, fps=fps)
        self._vcam_key = key
        self.log(f"虚拟摄像头已启动：{self.vcam.device}  {w}x{h}@{fps}")

    def start(self) -> None:
        self.start_source()
        self.running = True
        self.thread = threading.Thread(target=self._loop, daemon=True)
        self.thread.start()
        self.log("画面处理引擎已启动")

    def stop(self) -> None:
        self.running = False
        if self.cap is not None:
            self.cap.release()
            self.cap = None
        if self.vcam is not None:
            try:
                self.vcam.close()
            except Exception:
                pass
            self.vcam = None
        self._vcam_key = None
        while not self.raw_q.empty():
            try:
                self.raw_q.get_nowait()
            except queue.Empty:
                break
        self.log("已停止")

    def _loop(self) -> None:
        last_preview = 0.0
        last_jpeg = 0.0
        while self.running:
            try:
                frame = self.raw_q.get(timeout=0.25)
            except queue.Empty:
                continue

            rotation = self.cfg["rotation"]
            w, h = self.cfg["out_w"], self.cfg["out_h"]
            meta = self.latest_meta
            if self.cfg.get("auto_orientation") and meta and "rotation" in meta:
                rotation = int(meta["rotation"]) % 360
                fh, fw = frame.shape[:2]
                if (rotation // 90) % 2 == 1:
                    fw, fh = fh, fw
                if fw >= fh:
                    w, h = 1920, 1080
                else:
                    w, h = 1080, 1920
                auto_key = (rotation, w, h)
                if auto_key != getattr(self, "_last_auto_key", None):
                    self._last_auto_key = auto_key
                    self.log(f"自动识别：{'横屏' if w > h else '竖屏'}，旋转 {rotation}°，输出 {w}x{h}")
            try:
                out = transform_frame(
                    frame, rotation, self.cfg["mirror"],
                    self.cfg["fit"], w, h,
                )
                self._ensure_vcam(w, h, self.cfg["fps"])
                if self.vcam is not None:
                    rgb = cv2.cvtColor(out, cv2.COLOR_BGR2RGB)
                    self.vcam.send(rgb)
                    self.vcam.sleep_until_next_frame()
            except Exception as exc:
                self.log(f"画面处理/虚拟摄像头异常：{exc}")
                time.sleep(0.5)
                continue

            now = time.time()
            # /video（MJPEG 回环）10fps 足够，没必要每帧都重新编码 JPEG
            if now - last_jpeg >= 0.1:
                ok, buf = cv2.imencode(
                    ".jpg", out, [int(cv2.IMWRITE_JPEG_QUALITY), 82]
                )
                if ok:
                    self.latest_jpeg = buf.tobytes()
                last_jpeg = now

            # GUI 缩略图走 PPM：编码几乎零成本，Tk 解码也比 PNG 快 4 倍。
            # 之前这里用 cv2.imencode(".png") 每帧编码 1080x1920，单次就要 143ms，
            # 直接把整条管线压到 2fps —— 这是「只有 2FPS」的真正原因。
            if now - last_preview >= 0.1:
                self._push_preview(out)
                last_preview = now

            self.fps_counter += 1
            if now - self.fps_time >= 1.0:
                self.current_fps = self.fps_counter / (now - self.fps_time)
                self.fps_counter = 0
                self.fps_time = now

    def _push_preview(self, frame: np.ndarray) -> None:
        """生成 GUI 缩略图。用 PPM(P6) 原始像素，Tk 原生支持，避免 PNG 编码开销。"""
        try:
            bh, bw = frame.shape[:2]
            box_w = min(int(self.preview_box[0]), 720)
            box_h = min(int(self.preview_box[1]), 720)
            scale = min(box_w / bw, box_h / bh, 1.0)
            if scale < 0.999:
                tw = max(1, int(bw * scale))
                th = max(1, int(bh * scale))
                small = cv2.resize(frame, (tw, th), interpolation=cv2.INTER_AREA)
            else:
                small = frame
            h, w = small.shape[:2]
            rgb = cv2.cvtColor(small, cv2.COLOR_BGR2RGB)
            ppm = b"P6\n%d %d\n255\n" % (w, h) + rgb.tobytes()
            if self.preview_q.full():
                try:
                    self.preview_q.get_nowait()
                except queue.Empty:
                    pass
            self.preview_q.put_nowait(ppm)
        except Exception as exc:
            self.log(f"预览缩略图异常：{exc}")


# --------------------------------------------------------------------------
# Web 服务：手机推流页 + WebSocket 接收 + MJPEG 回环输出
# --------------------------------------------------------------------------
class WebServer:
    def __init__(self, engine: FrameEngine, log, config: dict):
        self.engine = engine
        self.log = log
        self.cfg = config
        self.loop: asyncio.AbstractEventLoop | None = None
        self.thread: threading.Thread | None = None
        self.runner = None
        self.http_runner = None
        self.phone_count = 0
        self._stopping = False
        self._broadcast_stop = threading.Event()
        self._broadcast_thread: threading.Thread | None = None

    def start(self) -> None:
        if self.thread is not None and self.thread.is_alive():
            self.thread.join(timeout=3)
        self._stopping = False
        self._broadcast_stop.clear()
        self._broadcast_thread = threading.Thread(target=self._broadcast_loop, daemon=True)
        self._broadcast_thread.start()
        self.thread = threading.Thread(target=self._run, daemon=True)
        self.thread.start()
        for _ in range(50):
            if self.loop is not None:
                break
            time.sleep(0.1)
        self.log(f"HTTPS 服务已启动：https://{local_ipv4()}:{HTTPS_PORT}/")
        self.log(f"MJPEG 输出：http://{local_ipv4()}:{MJPEG_PORT}/video")

    def stop(self) -> None:
        if self._stopping:
            return
        self._stopping = True
        self._broadcast_stop.set()
        loop = self.loop
        if loop is not None and loop.is_running():
            asyncio.run_coroutine_threadsafe(self._shutdown(), loop)

    async def _shutdown(self) -> None:
        for runner in (getattr(self, "runner", None),
                       getattr(self, "http_runner", None)):
            if runner is None:
                continue
            try:
                await runner.cleanup()
            except Exception:
                pass
        self.loop.stop()

    def _broadcast_loop(self) -> None:
        """向局域网广播电脑 IP，原生 App 可自动填写服务器地址。

        电脑可能同时有以太网、Wi-Fi、VPN 多个网卡；只往默认路由发
        255.255.255.255 时广播可能走错网卡，导致手机收不到。
        因此对每个真实局域网网卡绑定源 IP 后，再发该子网的定向广播。
        """
        msg = f"PHONECAM:{local_ipv4()}:{MJPEG_PORT}".encode("ascii")
        socks: list[socket.socket] = []
        targets: list[tuple[socket.socket, str]] = []
        try:
            default = socket.socket(socket.AF_INET, socket.SOCK_DGRAM)
            default.setsockopt(socket.SOL_SOCKET, socket.SO_BROADCAST, 1)
            socks.append(default)
            targets.append((default, "255.255.255.255"))

            for ip, mask in _real_lan_interfaces():
                s = socket.socket(socket.AF_INET, socket.SOCK_DGRAM)
                s.setsockopt(socket.SOL_SOCKET, socket.SO_BROADCAST, 1)
                try:
                    s.bind((ip, 0))
                except Exception:
                    s.close()
                    continue
                socks.append(s)
                targets.append((s, broadcast_address(ip, mask)))

            while not self._broadcast_stop.wait(2.0):
                for s, target in targets:
                    try:
                        s.sendto(msg, (target, 9999))
                    except Exception:
                        pass
        finally:
            for s in socks:
                try:
                    s.close()
                except Exception:
                    pass

    def _run(self) -> None:
        asyncio.set_event_loop(asyncio.new_event_loop())
        self.loop = asyncio.get_event_loop()
        try:
            self.loop.run_until_complete(self._serve())
            self.loop.run_forever()
        except Exception as exc:
            self.log(f"Web 服务异常：{exc}")
        finally:
            pending = asyncio.all_tasks(self.loop)
            for task in pending:
                task.cancel()
            self.loop.close()
            self.loop = None

    async def _serve(self) -> None:
        from aiohttp import web

        app = web.Application(client_max_size=8 * 1024 * 1024)
        app.router.add_get("/", self.index)
        app.router.add_get("/ws/phone", self.phone_ws)
        app.router.add_get("/video", self.mjpeg)
        app.router.add_get("/status", self.status)

        cert, key = ensure_ssl_cert()
        ssl_ctx = ssl.SSLContext(ssl.PROTOCOL_TLS_SERVER)
        ssl_ctx.load_cert_chain(str(cert), str(key))

        http_app = web.Application()
        http_app.router.add_get("/ws/phone", self.phone_ws)
        http_app.router.add_get("/video", self.mjpeg)
        http_app.router.add_get("/status", self.status)

        self.runner = web.AppRunner(app)
        await self.runner.setup()
        await web.TCPSite(self.runner, "0.0.0.0", HTTPS_PORT,
                          ssl_context=ssl_ctx).start()

        self.http_runner = web.AppRunner(http_app)
        await self.http_runner.setup()
        await web.TCPSite(self.http_runner, "0.0.0.0", MJPEG_PORT).start()

    async def index(self, request):
        from aiohttp import web
        if not PHONE_PAGE.exists():
            return web.Response(text="phone_page.html 缺失", status=500)
        return web.FileResponse(PHONE_PAGE)

    async def phone_ws(self, request):
        from aiohttp import WSMsgType, web
        ws = web.WebSocketResponse(max_msg_size=16 * 1024 * 1024, heartbeat=20)
        await ws.prepare(request)
        self.phone_count += 1
        self.log("手机已连接推流")
        decoder: H264Decoder | None = None
        logged_codec = None
        h264_warned = False
        try:
            async for msg in ws:
                if msg.type == WSMsgType.BINARY:
                    codec, payload, meta = parse_phone_frame(msg.data)
                    if codec != logged_codec:
                        logged_codec = codec
                        self.log("视频编码：" + ("H.264 硬件编码" if codec == "h264" else "JPEG"))
                    if codec == "h264":
                        if decoder is None:
                            decoder = H264Decoder()
                            # 首帧诊断：参数集有没有随帧一起来。SPS 的 NAL 头通常是 0x67/0x68
                            start_code = ("Annex-B" if b"\x00\x00\x01" in payload[:8]
                                          else "无起始码")
                            self.log(f"H.264 首帧：{len(payload)} 字节，{start_code}，"
                                     f"头部 {payload[:12].hex()}")
                        try:
                            frame = decoder.decode(payload)
                        except Exception as exc:
                            self.log(f"H.264 解码不可用：{exc}")
                            break
                        if frame is None:
                            if not h264_warned and decoder.last_error:
                                h264_warned = True
                                self.log("H.264 解码失败：" + decoder.last_error
                                         + "（常见原因：手机端没送 SPS/PPS）")
                        else:
                            self.engine.push_frame(frame, meta)
                    else:
                        frame = cv2.imdecode(
                            np.frombuffer(payload, dtype=np.uint8), cv2.IMREAD_COLOR)
                        if frame is not None:
                            self.engine.push_frame(frame, meta)
                elif msg.type == WSMsgType.ERROR:
                    break
        finally:
            self.phone_count = max(0, self.phone_count - 1)
            if self.phone_count == 0:
                self.engine.latest_meta = None
            self.log("手机断开推流")
        return ws

    async def mjpeg(self, request):
        from aiohttp import web
        resp = web.StreamResponse(
            status=200,
            reason="OK",
            headers={
                "Content-Type": "multipart/x-mixed-replace; boundary=frame",
                "Cache-Control": "no-store",
                "Access-Control-Allow-Origin": "*",
            },
        )
        await resp.prepare(request)
        try:
            while True:
                jpg = self.engine.latest_jpeg
                if jpg:
                    await resp.write(
                        b"--frame\r\nContent-Type: image/jpeg\r\nContent-Length: "
                        + str(len(jpg)).encode("ascii")
                        + b"\r\n\r\n" + jpg + b"\r\n"
                    )
                await asyncio.sleep(0.066)
        except (asyncio.CancelledError, ConnectionResetError):
            pass
        return resp

    async def status(self, request):
        from aiohttp import web
        return web.json_response({
            "running": self.engine.running,
            "phones": self.phone_count,
            "fps": round(self.engine.current_fps, 1),
            "recv_fps": round(self.engine.recv_fps, 1),
        })


# --------------------------------------------------------------------------
# GUI
# --------------------------------------------------------------------------
class App:
    def __init__(self, root):
        import tkinter as tk
        from tkinter import ttk
        self.tk = tk
        self.root = root
        root.title("PhoneCamBridge - 手机 Wi-Fi 摄像头桥接器")
        root.geometry("960x480")

        self.cfg = {
            "source_mode": "browser",
            "url": "http://192.168.1.100:8080/video",
            "camera_index": 0,
            "rotation": 0,
            "mirror": False,
            "fit": "cover",
            "out_w": 1080,
            "out_h": 1920,
            "fps": 30,
            "use_vcam": True,
            "auto_orientation": True,
        }
        self.engine = FrameEngine(self.log, self.cfg)
        self.web = WebServer(self.engine, self.log, self.cfg)

        main = ttk.Frame(root, padding=10)
        main.pack(fill="both", expand=True)
        main.columnconfigure(0, weight=1)

        # --- 可折叠设置区（默认折叠，仅保留下方精简控制条 + 预览/日志） ---
        self.settings_visible = False
        self.settings_frame = ttk.Frame(main)
        self.settings_frame.grid(row=0, column=0, sticky="ew")
        self.settings_frame.columnconfigure(0, weight=1)

        # --- 输入 ---
        inp = ttk.LabelFrame(self.settings_frame, text="① 视频源", padding=8)
        inp.grid(row=0, column=0, sticky="ew", pady=4)
        ttk.Label(inp, text="模式：").grid(row=0, column=0)
        self.mode_var = tk.StringVar(value="浏览器推流（免安装，手机/平板通用）")
        self.source_modes = {
            "浏览器推流（免安装，手机/平板通用）": "browser",
            "视频流地址（IP Webcam / DroidCam / RTSP）": "url",
            "本地摄像头（测试用）": "local",
        }
        cb = ttk.Combobox(inp, textvariable=self.mode_var,
                          values=list(self.source_modes), state="readonly", width=42)
        cb.grid(row=0, column=1, sticky="w", padx=4)
        cb.bind("<<ComboboxSelected>>", self.on_mode_change)

        ttk.Label(inp, text="视频流地址：").grid(row=1, column=0, pady=6)
        self.url_var = tk.StringVar(value=self.cfg["url"])
        self.url_entry = ttk.Entry(inp, textvariable=self.url_var, width=70)
        self.url_entry.grid(row=1, column=1, columnspan=3, sticky="ew", pady=6)

        self.hint_var = tk.StringVar()
        hint = ttk.Label(inp, textvariable=self.hint_var, foreground="#4fc3f7",
                         wraplength=760, justify="left")
        hint.grid(row=2, column=0, columnspan=4, sticky="w")
        self.refresh_hint()

        # --- 画面处理 ---
        proc = ttk.LabelFrame(self.settings_frame, text="② 画面处理（横竖屏在这里改）", padding=8)
        proc.grid(row=1, column=0, sticky="ew", pady=4)
        ttk.Label(proc, text="旋转：").grid(row=0, column=0)
        self.rot_var = tk.StringVar(value="逆时针 90° (270°)")
        rot_cb = ttk.Combobox(proc, textvariable=self.rot_var, values=list(ROTATIONS),
                              state="readonly", width=20)
        rot_cb.grid(row=0, column=1, padx=4)
        rot_cb.bind("<<ComboboxSelected>>", lambda _e: self.read_config())

        ttk.Label(proc, text="填充：").grid(row=0, column=2, padx=(12, 0))
        self.fit_var = tk.StringVar(value="裁剪填满（无黑边，可能裁掉边缘）")
        fit_cb = ttk.Combobox(proc, textvariable=self.fit_var, values=list(FIT_MODES),
                              state="readonly", width=30)
        fit_cb.grid(row=0, column=3, padx=4)
        fit_cb.bind("<<ComboboxSelected>>", lambda _e: self.read_config())

        self.mirror_var = tk.BooleanVar(value=False)
        ttk.Checkbutton(proc, text="左右镜像（自拍模式）",
                        variable=self.mirror_var,
                        command=self.read_config).grid(row=0, column=4, padx=8)

        ttk.Label(proc, text="输出分辨率：").grid(row=1, column=0, pady=6)
        self.res_var = tk.StringVar(value="1080x1920 竖屏 (9:16)")
        res_cb = ttk.Combobox(proc, textvariable=self.res_var, values=list(RESOLUTIONS),
                              state="readonly", width=22)
        res_cb.grid(row=1, column=1, padx=4)
        res_cb.bind("<<ComboboxSelected>>", lambda _e: self.read_config())
        ttk.Label(proc, text="帧率：").grid(row=1, column=2, padx=(12, 0))
        self.fps_var = tk.StringVar(value="30")
        fps_cb = ttk.Combobox(proc, textvariable=self.fps_var,
                              values=["10", "15", "20", "24", "25", "30"],
                              state="readonly", width=8)
        fps_cb.grid(row=1, column=3, sticky="w", padx=4)
        fps_cb.bind("<<ComboboxSelected>>", lambda _e: self.read_config())

        self.vcam_var = tk.BooleanVar(value=True)
        ttk.Checkbutton(proc, text="输出到虚拟摄像头（OBS 可直接选用）",
                        variable=self.vcam_var,
                        command=self.read_config).grid(row=1, column=4, padx=8)

        self.auto_var = tk.BooleanVar(value=True)
        ttk.Checkbutton(proc, text="自动识别手机横竖屏（原生 App 推流时生效；网页推流仍用上面的手动设置）",
                        variable=self.auto_var,
                        command=self.read_config).grid(row=2, column=0, columnspan=5,
                                                       sticky="w", pady=(6, 0))
        self.settings_frame.grid_remove()

        # --- 精简控制条 ---
        bar = ttk.Frame(main)
        bar.grid(row=1, column=0, sticky="ew", pady=(0, 6))
        self.toggle_btn = ttk.Button(bar, text="设置 ▸", command=self.toggle_settings)
        self.toggle_btn.pack(side="left")
        self.start_btn = ttk.Button(bar, text="启动", command=self.start)
        self.start_btn.pack(side="left", padx=(6, 0))
        self.stop_btn = ttk.Button(bar, text="停止", command=self.stop, state="disabled")
        self.stop_btn.pack(side="left", padx=6)
        ttk.Button(bar, text="复制手机地址", command=self.copy_url).pack(side="left", padx=(0, 6))
        self.status_var = tk.StringVar(value="未启动")
        ttk.Label(bar, textvariable=self.status_var, foreground="#81c784").pack(side="left", padx=8)

        # --- 预览 + 日志 ---
        bottom = ttk.Frame(main)
        bottom.grid(row=2, column=0, sticky="nsew")
        main.rowconfigure(2, weight=1)
        bottom.columnconfigure(0, weight=3)
        bottom.columnconfigure(1, weight=2)
        bottom.rowconfigure(0, weight=1)

        prev_frame = ttk.LabelFrame(bottom, text="预览", padding=6)
        prev_frame.grid(row=0, column=0, sticky="nsew", padx=(0, 6))
        self.preview = tk.Label(prev_frame, text="启动后这里显示画面",
                                background="#202020", foreground="#aaaaaa")
        self.preview.pack(fill="both", expand=True)
        self.preview.bind("<Configure>", self._on_preview_resize)

        log_frame = ttk.LabelFrame(bottom, text="日志", padding=6)
        log_frame.grid(row=0, column=1, sticky="nsew")
        self.log_text = tk.Text(log_frame, height=12, wrap="word",
                                background="#1e1e1e", foreground="#d4d4d4",
                                insertbackground="#d4d4d4")
        self.log_text.pack(fill="both", expand=True, side="left")
        scroll = ttk.Scrollbar(log_frame, command=self.log_text.yview)
        scroll.pack(fill="y", side="right")
        self.log_text.config(yscrollcommand=scroll.set)

        root.protocol("WM_DELETE_WINDOW", self.on_close)
        self.poll()

    # ---- GUI 辅助 ----
    def log(self, msg: str) -> None:
        line = f"[{time.strftime('%H:%M:%S')}] {msg}\n"
        try:
            self.log_text.insert("end", line)
            self.log_text.see("end")
        except Exception:
            print(line, end="")

    def refresh_hint(self) -> None:
        ip = local_ipv4()
        if self.cfg["source_mode"] == "browser":
            self.hint_var.set(
                f"手机/平板浏览器打开 https://{ip}:{HTTPS_PORT}/  →  允许摄像头  →  点「开始推流」。"
                f"首次出现证书警告属正常，请点「继续访问」。电脑和手机需在同一 Wi-Fi。\n"
                f"推荐安装同目录原生 APK：自动发现电脑 IP，并支持横竖屏自动识别。"
            )
            self.url_entry.configure(state="disabled")
        elif self.cfg["source_mode"] == "url":
            self.hint_var.set("填写手机摄像头 App 提供的 MJPEG/RTSP 地址，例如 IP Webcam 的 http://手机IP:8080/video")
            self.url_entry.configure(state="normal")
        else:
            self.hint_var.set("本地摄像头仅用于测试界面与旋转裁剪效果。")
            self.url_entry.configure(state="disabled")

    def on_mode_change(self, event=None) -> None:
        self.cfg["source_mode"] = self.source_modes[self.mode_var.get()]
        self.refresh_hint()

    def toggle_settings(self) -> None:
        self.settings_visible = not self.settings_visible
        if self.settings_visible:
            self.settings_frame.grid()
            self.toggle_btn.configure(text="收起设置 ▾")
            if self.root.winfo_height() < 700 or self.root.winfo_width() < 1080:
                self.root.geometry(
                    f"{max(1080, self.root.winfo_width())}x{max(720, self.root.winfo_height())}"
                )
        else:
            self.settings_frame.grid_remove()
            self.toggle_btn.configure(text="设置 ▸")
            self.root.geometry(f"{min(960, self.root.winfo_width())}x480")

    def read_config(self) -> None:
        self.cfg.update({
            "url": self.url_var.get().strip(),
            "rotation": ROTATIONS[self.rot_var.get()],
            "mirror": self.mirror_var.get(),
            "fit": FIT_MODES[self.fit_var.get()],
            "out_w": RESOLUTIONS[self.res_var.get()][0],
            "out_h": RESOLUTIONS[self.res_var.get()][1],
            "fps": int(self.fps_var.get()),
            "use_vcam": self.vcam_var.get(),
            "auto_orientation": self.auto_var.get(),
            "source_mode": self.source_modes[self.mode_var.get()],
        })

    def copy_url(self) -> None:
        url = f"https://{local_ipv4()}:{HTTPS_PORT}/"
        self.root.clipboard_clear()
        self.root.clipboard_append(url)
        self.log(f"已复制手机地址：{url}")

    def start(self) -> None:
        if self.engine.running:
            return
        self.read_config()
        try:
            self.web.start()
            self.engine.start()
            self.start_btn.configure(state="disabled")
            self.stop_btn.configure(state="normal")
            self.status_var.set("服务已就绪，等待手机连接")
            self.log("服务已就绪，手机现在可以连接（无需再点启动）")
        except Exception as exc:
            self.log(f"启动失败：{exc}")
            self.log(traceback.format_exc())
            self.web.stop()
            self.engine.stop()

    def stop(self) -> None:
        self.engine.stop()
        self.web.stop()
        self.start_btn.configure(state="normal")
        self.stop_btn.configure(state="disabled")
        self.status_var.set("已停止")

    def on_close(self) -> None:
        self.engine.stop()
        self.web.stop()
        self.root.destroy()

    def poll(self) -> None:
        try:
            data = self.engine.preview_q.get_nowait()
            img = self.tk.PhotoImage(data=data)
            self.preview.configure(image=img, text="")
            self.preview.image = img
        except queue.Empty:
            pass
        except Exception as exc:
            now = time.time()
            if now - getattr(self, "_preview_err_at", 0.0) > 5:
                self._preview_err_at = now
                self.log(f"预览显示失败：{exc}")
        if self.engine.running:
            self.status_var.set(
                f"运行中  收到 {self.engine.recv_fps:.1f} fps / 输出 {self.engine.current_fps:.1f} fps  "
                f"手机连接数 {self.web.phone_count}"
            )
        self.root.after(60, self.poll)

    def _on_preview_resize(self, ev) -> None:
        """按预览面板实际大小设置缩略图目标尺寸，避免把整幅 1080x1920 塞进 Tk。"""
        w = max(160, min(ev.width - 6, 720))
        h = max(120, min(ev.height - 6, 720))
        if (w, h) != self.engine.preview_box:
            self.engine.preview_box = (w, h)


def selftest() -> int:
    print("PhoneCamBridge 自检")
    selftest_frame_encoding()
    print("  原生 App 帧协议解析：通过")
    frame = np.zeros((480, 640, 3), dtype=np.uint8)
    cv2.rectangle(frame, (0, 0), (100, 100), (0, 0, 255), -1)
    for rot in (0, 90, 180, 270):
        out = transform_frame(frame, rot, False, "cover", 540, 960)
        print(f"  旋转 {rot:3d}° cover -> {out.shape[1]}x{out.shape[0]}")
        out2 = transform_frame(frame, rot, True, "contain", 540, 960)
        print(f"  旋转 {rot:3d}° contain+镜像 -> {out2.shape[1]}x{out2.shape[0]}")
    cert, key = ensure_ssl_cert()
    print(f"  证书：{cert.name}, {key.name}")
    print(f"  局域网 IP：{local_ipv4()}")
    try:
        import pyvirtualcam
        print("  pyvirtualcam：已安装（虚拟摄像头需 OBS 已安装）")
    except Exception as exc:
        print(f"  pyvirtualcam：不可用 - {exc}")
    print("自检完成")
    return 0


def main() -> int:
    parser = argparse.ArgumentParser(description="手机 Wi-Fi 摄像头桥接器")
    parser.add_argument("--selftest", action="store_true", help="无界面自检")
    args = parser.parse_args()
    if args.selftest:
        return selftest()
    try:
        import tkinter as tk
    except ImportError:
        print("缺少 tkinter，无法启动图形界面")
        return 1
    root = tk.Tk()
    app = App(root)
    # 启动即自动开启服务，手机无需等用户手动点「启动」
    root.after(300, app.start)
    root.mainloop()
    return 0


if __name__ == "__main__":
    sys.exit(main())

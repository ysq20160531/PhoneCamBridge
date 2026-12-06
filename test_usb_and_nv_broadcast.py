#!/usr/bin/env python3
# -*- coding: utf-8 -*-
"""验证 USB 隧道/连接方式识别、NVIDIA Broadcast 横屏锁定与 1080p60 高吞吐链路。"""
from __future__ import annotations

import base64
import json
import os
import socket
import sys
import time
import urllib.error
import urllib.request

import av
import cv2
import numpy as np

import phone_cam_bridge as pcb

HTTP_PORT = 18083
HTTPS_PORT = 18446
pcb.MJPEG_PORT = HTTP_PORT
pcb.HTTPS_PORT = HTTPS_PORT

FAIL: list[str] = []


def check(name: str, ok: bool, detail: str = "") -> None:
    print(("  [OK]   " if ok else "  [FAIL] ") + name + (f"  {detail}" if detail else ""))
    if not ok:
        FAIL.append(name)


def ws_handshake(sock: socket.socket, port: int, path: str = "/ws/phone") -> bytes:
    key = base64.b64encode(os.urandom(16)).decode()
    req = (
        f"GET {path} HTTP/1.1\r\nHost: 127.0.0.1:{port}\r\n"
        f"Upgrade: websocket\r\nConnection: Upgrade\r\n"
        f"Sec-WebSocket-Key: {key}\r\nSec-WebSocket-Version: 13\r\n\r\n"
    )
    sock.sendall(req.encode())
    buf = b""
    while b"\r\n\r\n" not in buf:
        chunk = sock.recv(4096)
        if not chunk:
            break
        buf += chunk
    return buf


def send_masked(sock: socket.socket, payload: bytes) -> None:
    mask = os.urandom(4)
    n = len(payload)
    header = bytearray([0x82])
    if n < 126:
        header.append(0x80 | n)
    elif n < 65536:
        header.append(0x80 | 126)
        header.extend(n.to_bytes(2, "big"))
    else:
        header.append(0x80 | 127)
        header.extend(n.to_bytes(8, "big"))
    header.extend(mask)
    sock.sendall(bytes(header) + bytes(b ^ mask[i % 4] for i, b in enumerate(payload)))


def pack(version: int, rot: int, payload: bytes) -> bytes:
    return b"P" + bytes([version, rot, 0]) + len(payload).to_bytes(4, "big") + payload


def make_h264_frames(w: int, h: int, fps: int, n: int, bitrate: int):
    enc = av.CodecContext.create("h264", "w")
    enc.width, enc.height, enc.pix_fmt = w, h, "yuv420p"
    enc.bit_rate = bitrate
    enc.framerate = fps
    enc.options = {
        "preset": "ultrafast",
        "tune": "zerolatency",
        "x264-params": f"keyint={fps}:min-keyint={fps}",
    }
    enc.open()
    out = []
    for i in range(n):
        img = np.zeros((h, w, 3), np.uint8)
        img[:, :, 0] = (40 + i * 3) % 255
        img[h // 4: 3 * h // 4, w // 4: 3 * w // 4, 1] = 200
        frame = av.VideoFrame.from_ndarray(img, format="bgr24")
        frame.pts = i
        for pkt in enc.encode(frame):
            data = bytes(pkt)
            key = bool(pkt.is_keyframe)
            if key and enc.extradata:
                data = bytes(enc.extradata) + data
            out.append((data, key))
    for pkt in enc.encode():
        data = bytes(pkt)
        if pkt.is_keyframe and enc.extradata:
            data = bytes(enc.extradata) + data
        out.append((data, bool(pkt.is_keyframe)))
    return out


def test_parse_adb_devices():
    print("\n[1] 解析 adb devices -l 输出")
    sample = (
        "List of devices attached\n"
        "R5CR90123AB\tdevice usb:1-2 product:q2q model:SM_F9260 device:q2q transport_id:1\n"
        "ABCD1234\tunauthorized usb:1-3 transport_id:2\n"
        "emulator-5554\tdevice product:sdk_gphone64_x86_64 transport_id:3\n"
        "127.0.0.1:5555\tdevice product:mumu transport_id:4\n"
    )
    devs = pcb.parse_adb_devices(sample)
    check("共解析 4 条记录", len(devs) == 4, str(len(devs)))
    usb_devs = [d for d in devs if d["is_usb"]]
    check("识别出 2 个真实 USB 设备", len(usb_devs) == 2, str(usb_devs))
    check("识别出设备型号 SM F9260", usb_devs[0]["model"] == "SM F9260" and usb_devs[0]["state"] == "device")
    check("识别出未授权状态", usb_devs[1]["state"] == "unauthorized")


def test_transport_detection():
    print("\n[2] 服务端识别 USB / Wi-Fi / 网页连接方式及模式限制")
    logs = []
    cfg = dict(
        source_mode="auto", url="", camera_index=0, rotation=0,
        mirror=False, fit="cover", out_w=1080, out_h=1920, fps=30,
        use_vcam=False, auto_orientation=True, nvidia_broadcast=False, nv_fit="contain",
    )
    engine = pcb.FrameEngine(lambda m: logs.append(m), cfg)
    web = pcb.WebServer(engine, lambda m: logs.append(m), cfg)
    web.start()
    engine.start()
    try:
        for path, exp_conn, exp_label, exp_fps in (
            ("/ws/phone?transport=usb&profile=lossless&fps=60", "usb", "USB 无损", 60),
            ("/ws/phone?transport=wifi&fps=30", "wifi", "Wi-Fi 无线", 30),
            ("/ws/phone?transport=browser", "browser", "网页推流", 0),
        ):
            sock = socket.create_connection(("127.0.0.1", HTTP_PORT), timeout=5)
            hdr = ws_handshake(sock, HTTP_PORT, path)
            check(f"握手成功 {path}", b"101" in hdr.split(b"\r\n")[0])
            time.sleep(0.1)
            with urllib.request.urlopen(f"http://127.0.0.1:{HTTP_PORT}/status", timeout=3) as r:
                st = json.loads(r.read())
            check(f"状态识别 connection={exp_conn}", st.get("connection") == exp_conn, str(st))
            check(f"状态标签={exp_label}", st.get("transport_label") == exp_label, str(st))
            check(f"fps_hint={exp_fps}", engine.source_fps_hint == exp_fps, str(engine.source_fps_hint))
            sock.close()
            time.sleep(0.15)

        # 仅 USB 模式下拒绝 Wi-Fi 客户端
        cfg["source_mode"] = "usb"
        sock = socket.create_connection(("127.0.0.1", HTTP_PORT), timeout=5)
        hdr = ws_handshake(sock, HTTP_PORT, "/ws/phone?transport=wifi")
        check("仅 USB 模式拒绝 Wi-Fi (403)", b"403" in hdr.split(b"\r\n")[0], repr(hdr[:60]))
        sock.close()
    finally:
        engine.stop()
        web.stop()
        time.sleep(0.3)


def test_nvidia_broadcast_lock():
    print("\n[3] NVIDIA Broadcast 虚化模式锁定 16:9 横屏输出")
    cfg = dict(
        source_mode="auto", url="", camera_index=0, rotation=0,
        mirror=False, fit="cover", out_w=1080, out_h=1920, fps=30,
        use_vcam=False, auto_orientation=True, nvidia_broadcast=True, nv_fit="contain",
    )
    rot, w, h, fit = pcb.resolve_output_spec(1920, 1080, cfg, {"rotation": 90, "facing": "back"})
    check("竖屏手机在 NV 模式输出锁定 1920x1080", (rot, w, h, fit) == (90, 1920, 1080, "contain"), str((rot, w, h, fit)))

    cfg["nv_fit"] = "cover"
    rot2, w2, h2, fit2 = pcb.resolve_output_spec(1920, 1080, cfg, {"rotation": 270, "facing": "back"})
    check("NV 模式 cover 参数生效", (rot2, w2, h2, fit2) == (270, 1920, 1080, "cover"))

    # 实际渲染一帧：彩色竖屏输入 -> 1920x1080 contain 左右保留黑边、中间直立
    src = np.full((1080, 1920, 3), (0, 200, 0), dtype=np.uint8)
    out = pcb.transform_frame(src, 90, False, "contain", 1920, 1080)
    check("输出尺寸严格 1920x1080", out.shape == (1080, 1920, 3), str(out.shape))
    check("左右留黑边且中心有图像", out[540, 10].sum() == 0 and out[540, 960, 1] > 150)

    # 横屏转竖屏来回切换始终锁定 1920x1080
    rot_l, wl, hl, _ = pcb.resolve_output_spec(1920, 1080, cfg, {"rotation": 0, "facing": "back"})
    check("横屏手机在 NV 模式保持 1920x1080", (rot_l, wl, hl) == (0, 1920, 1080))


def test_1080p60_usb_throughput():
    print("\n[4] USB 1080p60 H.264 高帧率接收与解码压测（--no-vcam）")
    logs = []
    cfg = dict(
        source_mode="auto", url="", camera_index=0, rotation=0,
        mirror=False, fit="cover", out_w=1080, out_h=1920, fps=30,
        use_vcam=False, auto_orientation=True, nvidia_broadcast=False, nv_fit="contain",
    )
    engine = pcb.FrameEngine(lambda m: logs.append(m), cfg)
    web = pcb.WebServer(engine, lambda m: logs.append(m), cfg)
    web.start()
    engine.start()
    sock = None
    try:
        frames = make_h264_frames(1920, 1080, 60, 120, 20_000_000)
        sock = socket.create_connection(("127.0.0.1", HTTP_PORT), timeout=5)
        hdr = ws_handshake(sock, HTTP_PORT, "/ws/phone?transport=usb&profile=lossless&fps=60")
        check("1080p60 USB 握手成功", b"101" in hdr.split(b"\r\n")[0])

        t0 = time.perf_counter()
        next_at = t0
        for data, _ in frames:
            send_masked(sock, pack(2, 1, data))
            next_at += 1.0 / 60.0
            d = next_at - time.perf_counter()
            if d > 0:
                time.sleep(d)
        time.sleep(0.4)
        check("1080p60 收帧流畅 (>=45 fps)", engine.recv_fps >= 45.0, f"recv={engine.recv_fps:.1f} fps")
        check("1080p60 输出流畅 (>=45 fps)", engine.current_fps >= 45.0, f"out={engine.current_fps:.1f} fps")
        jpg = engine.latest_jpeg
        check("按需 JPEG 编码可用", jpg is not None and len(jpg) > 1000)
    finally:
        if sock is not None:
            try:
                sock.close()
            except Exception:
                pass
        engine.stop()
        web.stop()
        time.sleep(0.3)


def test_gui_smoke():
    print("\n[5] 桌面精简界面、设置折叠与 NVIDIA Broadcast 控件自检")
    import tkinter as tk
    root = tk.Tk()
    root.withdraw()
    try:
        app = pcb.App(root)
        check("默认折叠设置面板", not app.settings_visible and app.settings_frame.winfo_manager() == "")
        check("默认模式为自动识别", app.cfg["source_mode"] == "auto")
        app.toggle_settings()
        check("展开设置面板成功", app.settings_visible and app.settings_frame.winfo_manager() == "grid")
        app.nv_var.set(True)
        app.on_nv_toggle()
        check("开启 NV Broadcast 同步到 cfg", app.cfg["nvidia_broadcast"] is True)
        app.toggle_settings()
        check("收起设置面板成功", not app.settings_visible and app.settings_frame.winfo_manager() == "")
    finally:
        root.destroy()


if __name__ == "__main__":
    test_parse_adb_devices()
    test_transport_detection()
    test_nvidia_broadcast_lock()
    test_1080p60_usb_throughput()
    test_gui_smoke()
    print()
    if FAIL:
        print(f"失败 {len(FAIL)} 项：" + ", ".join(FAIL))
        sys.exit(1)
    print("全部通过：USB 无损链路、连接识别与 NVIDIA Broadcast 模式正常。")

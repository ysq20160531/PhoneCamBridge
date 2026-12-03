#!/usr/bin/env python3
# -*- coding: utf-8 -*-
"""H.264 链路端到端测试：模拟手机推 H.264，验证电脑端解码 + 旋转 + 输出。

    python test_h264_pipeline.py

背景：之前用逐帧 JPEG，720p 只有 9-10fps、1080p 只有 3-4fps——安卓的 JPEG 编码器
是为拍照设计的，连续编码能力很差。改用硬件 H.264 后码率只有 1/14，帧率也不再受编码器限制。
这个脚本用 PyAV 编一段 H.264（每个关键帧前拼 SPS/PPS，和手机端 H264Encoder 的做法一致），
通过 WebSocket 按 version=2 协议推给电脑端，断言能正常解码出画面。
"""
from __future__ import annotations

import base64
import os
import socket
import sys
import time

import av
import cv2
import numpy as np

import phone_cam_bridge as pcb

HTTP_PORT = 18082
HTTPS_PORT = 18445
pcb.MJPEG_PORT = HTTP_PORT
pcb.HTTPS_PORT = HTTPS_PORT

FAIL = []


def check(name: str, ok: bool, detail: str = "") -> None:
    print(("  [OK]   " if ok else "  [FAIL] ") + name + (f"  {detail}" if detail else ""))
    if not ok:
        FAIL.append(name)


# ---------------------------------------------------------------- 造码流
def make_h264_frames(w: int, h: int, fps: int, n: int, bitrate: int):
    """用 PyAV 编出逐帧的 Annex-B 数据，关键帧前拼 SPS/PPS（与手机端一致）。"""
    enc = av.CodecContext.create("h264", "w")
    enc.width, enc.height, enc.pix_fmt = w, h, "yuv420p"
    enc.bit_rate = bitrate
    enc.framerate = fps
    enc.options = {"preset": "ultrafast", "tune": "zerolatency",
                   "x264-params": f"keyint={fps}:min-keyint={fps}"}
    enc.open()

    yy, xx = np.mgrid[0:h, 0:w]
    out = []
    for i in range(n):
        img = np.empty((h, w, 3), np.uint8)
        img[..., 0] = (100 + 40 * np.sin((xx + i * 8) / 90)).astype(np.uint8)
        img[..., 1] = (95 + 35 * np.cos(yy / 70)).astype(np.uint8)
        img[..., 2] = 85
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


# ---------------------------------------------------------------- WS 客户端
def ws_handshake(sock, port):
    key = base64.b64encode(os.urandom(16)).decode()
    req = (f"GET /ws/phone HTTP/1.1\r\nHost: 127.0.0.1:{port}\r\n"
           f"Upgrade: websocket\r\nConnection: Upgrade\r\n"
           f"Sec-WebSocket-Key: {key}\r\nSec-WebSocket-Version: 13\r\n\r\n")
    sock.sendall(req.encode())
    buf = b""
    while b"\r\n\r\n" not in buf:
        chunk = sock.recv(4096)
        if not chunk:
            break
        buf += chunk
    assert b"101" in buf.split(b"\r\n")[0], buf[:200]


def send_masked(sock, payload: bytes):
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
    return (b"P" + bytes([version, rot, 0])
            + len(payload).to_bytes(4, "big") + payload)


# ---------------------------------------------------------------- 测试
def test_decoder_standalone():
    print("\n[1] H264Decoder 单独解码（含中途接入：只有关键帧也能解）")
    frames = make_h264_frames(1280, 720, 30, 20, 2_000_000)
    key_at = next(i for i, (_, k) in enumerate(frames) if k)
    dec = pcb.H264Decoder()
    got = None
    for data, _ in frames[key_at:]:          # 从关键帧开始，模拟中途连上
        f = dec.decode(data)
        if f is not None:
            got = f
    check("从关键帧接入可解出画面", got is not None)
    if got is not None:
        check("分辨率 1280x720", got.shape == (720, 1280, 3), str(got.shape))

    dec2 = pcb.H264Decoder()
    n = 0
    for data, _ in frames:
        if dec2.decode(data) is not None:
            n += 1
    check("全程解码帧数合理", n >= len(frames) * 0.8, f"{n}/{len(frames)}")


def test_ws_pipeline():
    print("\n[2] 走完整 WebSocket 链路（version=2 协议）")
    logs = []
    cfg = dict(source_mode="browser", url="", camera_index=0, rotation=0,
               mirror=False, fit="cover", out_w=1920, out_h=1080, fps=30,
               use_vcam=False, auto_orientation=True)
    engine = pcb.FrameEngine(lambda m: logs.append(m), cfg)
    web = pcb.WebServer(engine, lambda m: logs.append(m), cfg)
    web.start()
    engine.start()

    sock = None
    try:
        sock = socket.create_connection(("127.0.0.1", HTTP_PORT), timeout=5)
        ws_handshake(sock, HTTP_PORT)
        frames = make_h264_frames(1280, 720, 30, 45, 2_500_000)
        total = sum(len(d) for d, _ in frames)
        print(f"  模拟 1280x720@30fps：{len(frames)} 帧，共 {total / 1024:.0f} KB，"
              f"折合 {total * 8 / (len(frames) / 30) / 1e6:.1f} Mbps")

        for data, _ in frames:
            send_masked(sock, pack(2, 1, data))   # rot=1 -> 顺时针 90° -> 竖屏
            time.sleep(1 / 30)
        time.sleep(1.0)

        check("电脑端收到并解码出画面", engine.recv_fps > 0, f"recv {engine.recv_fps:.1f} fps")
        check("电脑端输出正常", engine.current_fps > 0, f"out {engine.current_fps:.1f} fps")
        check("日志识别为 H.264", any("H.264" in m for m in logs))
        check("自动识别为竖屏 1080x1920", any("竖屏" in m and "1080x1920" in m for m in logs))

        jpg = engine.latest_jpeg
        check("输出帧可用", jpg is not None)
        if jpg is not None:
            img = cv2.imdecode(np.frombuffer(jpg, np.uint8), cv2.IMREAD_COLOR)
            check("输出尺寸 1080x1920", img.shape[:2] == (1920, 1080), str(img.shape[:2]))
        print("  日志：" + " | ".join(logs))
    finally:
        if sock is not None:
            try:
                sock.close()
            except Exception:
                pass
        engine.stop()
        web.stop()
        time.sleep(0.3)


def test_jpeg_still_works():
    print("\n[3] 旧版 JPEG 帧（version=1）仍然兼容")
    logs = []
    cfg = dict(source_mode="browser", url="", camera_index=0, rotation=0,
               mirror=False, fit="cover", out_w=1920, out_h=1080, fps=30,
               use_vcam=False, auto_orientation=True)
    engine = pcb.FrameEngine(lambda m: logs.append(m), cfg)
    web = pcb.WebServer(engine, lambda m: logs.append(m), cfg)
    web.start()
    engine.start()
    sock = None
    try:
        sock = socket.create_connection(("127.0.0.1", HTTP_PORT), timeout=5)
        ws_handshake(sock, HTTP_PORT)
        jpeg = cv2.imencode(".jpg", np.zeros((720, 1280, 3), np.uint8))[1].tobytes()
        # recv_fps 的统计窗口是 1 秒，这里要推满 1.5 秒才看得出速率
        for _ in range(30):
            send_masked(sock, pack(1, 1, jpeg))
            time.sleep(0.05)
        time.sleep(0.6)
        check("JPEG 帧仍被接收", engine.recv_fps > 0, f"recv {engine.recv_fps:.1f} fps")
    finally:
        if sock is not None:
            try:
                sock.close()
            except Exception:
                pass
        engine.stop()
        web.stop()
        time.sleep(0.3)


if __name__ == "__main__":
    test_decoder_standalone()
    test_ws_pipeline()
    test_jpeg_still_works()
    print()
    if FAIL:
        print(f"失败 {len(FAIL)} 项：" + ", ".join(FAIL))
        sys.exit(1)
    print("全部通过：H.264 链路正常，JPEG 兼容保留。")

#!/usr/bin/env python3
# -*- coding: utf-8 -*-
"""吞吐压测：模拟手机以 15fps 推 1080p，量电脑端实际处理帧率。

    python test_throughput.py            # 带虚拟摄像头（需要 OBS Virtual Camera 空闲）
    python test_throughput.py --no-vcam  # 只测引擎，不占用虚拟摄像头

背景：之前这里只有 2fps，原因是 GUI 预览用 cv2.imencode(".png") 每帧编码
1080x1920，单次 143ms，直接把管线压死。改成 PPM 缩略图 + JPEG 回环限 10fps 后
恢复正常。这个脚本就是防止它再退化。
"""
from __future__ import annotations

import base64
import os
import socket
import sys
import threading
import time

import cv2
import numpy as np

import phone_cam_bridge as pcb

HTTP_PORT = 18081
HTTPS_PORT = 18444
pcb.MJPEG_PORT = HTTP_PORT
pcb.HTTPS_PORT = HTTPS_PORT

TARGET_FPS = 15
DURATION = 6.0
MIN_ACCEPTABLE = 12.0   # 低于这个值就算回归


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


def send_masked(sock, payload):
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


def make_frame() -> bytes:
    """造一张 1920x1080 的真实感画面（平滑区域 + 文字，接近真实摄像头）。"""
    rng = np.random.default_rng(1)
    img = rng.integers(0, 255, (1080, 1920, 3), dtype=np.uint8)
    img = cv2.GaussianBlur(img, (15, 15), 0)
    cv2.putText(img, "PhoneCamBridge 1080p", (120, 540),
                cv2.FONT_HERSHEY_SIMPLEX, 3.0, (255, 255, 255), 10, cv2.LINE_AA)
    return cv2.imencode(".jpg", img, [int(cv2.IMWRITE_JPEG_QUALITY), 75])[1].tobytes()


def main() -> int:
    use_vcam = "--no-vcam" not in sys.argv
    logs = []
    cfg = dict(source_mode="browser", url="", camera_index=0, rotation=0,
               mirror=False, fit="cover", out_w=1920, out_h=1080, fps=20,
               use_vcam=use_vcam, auto_orientation=True)
    engine = pcb.FrameEngine(lambda m: logs.append(m), cfg)
    engine.preview_box = (600, 400)   # 模拟 GUI 预览面板
    web = pcb.WebServer(engine, lambda m: logs.append(m), cfg)
    web.start()
    engine.start()

    jpeg = make_frame()
    print(f"单帧 JPEG {len(jpeg) / 1024:.0f} KB，"
          f"{TARGET_FPS}fps 需要 {len(jpeg) * TARGET_FPS * 8 / 1e6:.0f} Mbps")
    print(f"虚拟摄像头：{'开' if use_vcam else '关'}")

    sock = None
    try:
        sock = socket.create_connection(("127.0.0.1", HTTP_PORT), timeout=5)
        ws_handshake(sock, HTTP_PORT)
        frame = bytearray([ord("P"), 1, 3, 0]) + len(jpeg).to_bytes(4, "big") + jpeg

        stop = threading.Event()
        sent = [0]

        def feeder():
            interval = 1.0 / TARGET_FPS
            next_at = time.perf_counter()
            while not stop.is_set():
                send_masked(sock, bytes(frame))
                sent[0] += 1
                next_at += interval
                delay = next_at - time.perf_counter()
                if delay > 0:
                    time.sleep(delay)
                else:
                    next_at = time.perf_counter()

        t = threading.Thread(target=feeder, daemon=True)
        t.start()
        time.sleep(DURATION)
        stop.set()
        t.join(timeout=2)
        time.sleep(1.2)

        print(f"\n手机发送 {sent[0] / DURATION:.1f} fps")
        print(f"电脑收到 {engine.recv_fps:.1f} fps（网络侧）")
        print(f"电脑输出 {engine.current_fps:.1f} fps（处理+虚拟摄像头）")
        print("日志：" + " | ".join(logs))

        if engine.current_fps < MIN_ACCEPTABLE:
            print(f"\n[FAIL] 输出只有 {engine.current_fps:.1f} fps，低于 {MIN_ACCEPTABLE}，管线回归了")
            return 1
        print(f"\n[OK] 输出 {engine.current_fps:.1f} fps，管线正常")
        return 0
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
    sys.exit(main())

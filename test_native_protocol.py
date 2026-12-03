#!/usr/bin/env python3
# -*- coding: utf-8 -*-
"""用原始 WebSocket 客户端模拟原生 App 推流，验证方向元数据与自动横竖屏。"""

import base64
import os
import socket
import time

import cv2
import numpy as np

import phone_cam_bridge as pcb

# 用备用端口，避免和正在运行的 GUI 实例抢 8080/8443
TEST_HTTP_PORT = 18080
TEST_HTTPS_PORT = 18443
pcb.MJPEG_PORT = TEST_HTTP_PORT
pcb.HTTPS_PORT = TEST_HTTPS_PORT
FrameEngine = pcb.FrameEngine
WebServer = pcb.WebServer


def ws_handshake(sock, host="127.0.0.1", port=8080):
    key = base64.b64encode(os.urandom(16)).decode()
    req = (
        f"GET /ws/phone HTTP/1.1\r\nHost: {host}:{port}\r\n"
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
    masked = bytes(b ^ mask[i % 4] for i, b in enumerate(payload))
    sock.sendall(bytes(header) + masked)


def make_big_jpeg(w: int = 1920, h: int = 1080) -> bytes:
    """造一张真实大小的 1920x1080 帧（带噪点，保证 JPEG > 64KB）。

    这条用例专门盯 WsClient 的 8 字节长度分支：长度 >= 65536 时帧头写错，
    服务端会算出天文数字后立刻断开连接，表现为「手机连上就断开、电脑没画面」。
    """
    rng = np.random.default_rng(0)
    img = rng.integers(0, 255, (h, w, 3), dtype=np.uint8)
    img = cv2.GaussianBlur(img, (5, 5), 0)
    cv2.putText(img, "PhoneCamBridge", (60, h // 2), cv2.FONT_HERSHEY_SIMPLEX,
                4.0, (255, 255, 255), 12, cv2.LINE_AA)
    return cv2.imencode(".jpg", img, [int(cv2.IMWRITE_JPEG_QUALITY), 80])[1].tobytes()


def main():
    logs = []
    cfg = dict(source_mode="browser", url="", camera_index=0, rotation=0,
               mirror=False, fit="cover", out_w=1920, out_h=1080, fps=15,
               use_vcam=False, auto_orientation=True)
    engine = FrameEngine(lambda m: logs.append(m), cfg)
    web = WebServer(engine, lambda m: logs.append(m), cfg)
    web.start()
    engine.start()
    try:
        sock = socket.create_connection(("127.0.0.1", TEST_HTTP_PORT), timeout=5)
        ws_handshake(sock, port=TEST_HTTP_PORT)
        jpeg = cv2.imencode(".jpg", np.zeros((480, 640, 3), np.uint8))[1].tobytes()
        frame = bytearray([ord("P"), 1, 3, 0]) + len(jpeg).to_bytes(4, "big") + jpeg
        for _ in range(12):
            send_masked(sock, bytes(frame))
            time.sleep(0.08)
        time.sleep(0.5)

        # ---- 大帧用例：1080p 真帧，走 8 字节长度分支 ----
        big = make_big_jpeg()
        print(f"\n大帧用例：JPEG {len(big)} 字节（> 65536，走 8 字节长度分支）")
        assert len(big) > 65536, f"测试图太小（{len(big)}），没覆盖到出问题的分支"
        big_frame = bytearray([ord("P"), 1, 1, 0]) + len(big).to_bytes(4, "big") + big
        for _ in range(6):
            send_masked(sock, bytes(big_frame))
            time.sleep(0.12)
        time.sleep(0.6)
        assert engine.latest_jpeg is not None, "服务端没收到大帧"
        got = cv2.imdecode(np.frombuffer(engine.latest_jpeg, np.uint8), cv2.IMREAD_COLOR)
        assert got is not None, "大帧解码失败"
        print(f"服务端收到大帧：{got.shape[1]}x{got.shape[0]}，{len(engine.latest_jpeg)} 字节")
        assert got.shape[1] == 1080 and got.shape[0] == 1920, \
            f"旋转后尺寸不对：{got.shape[1]}x{got.shape[0]}，应为 1080x1920"

        sock.close()

        print("\n".join(logs))
        assert any("自动识别：竖屏，旋转 270°" in m for m in logs), "未触发自动竖屏识别"
        print("原生 App 协议 + 自动横竖屏 + 1080p 大帧：通过")
    finally:
        engine.stop()
        web.stop()
        time.sleep(0.3)


if __name__ == "__main__":
    main()

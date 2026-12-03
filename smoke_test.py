#!/usr/bin/env python3
# -*- coding: utf-8 -*-
"""网络服务与虚拟摄像头的冒烟测试（无需手机即可运行）。"""

import ssl
import time
import urllib.request

import cv2
import numpy as np

import phone_cam_bridge as pcb

# 用备用端口，避免和正在运行的 GUI 实例抢 8080/8443
TEST_HTTP_PORT = 18080
TEST_HTTPS_PORT = 18443
pcb.MJPEG_PORT = TEST_HTTP_PORT
pcb.HTTPS_PORT = TEST_HTTPS_PORT
WebServer = pcb.WebServer
ensure_ssl_cert = pcb.ensure_ssl_cert
local_ipv4 = pcb.local_ipv4


class DummyEngine:
    running = False
    current_fps = 0.0
    recv_fps = 0.0
    latest_jpeg = None
    latest_meta = None

    def push_frame(self, frame, meta=None):
        pass


def log(msg):
    print("[log]", msg)


def get(url, insecure=False, limit=None):
    ctx = None
    if insecure:
        ctx = ssl.create_default_context()
        ctx.check_hostname = False
        ctx.verify_mode = ssl.CERT_NONE
    with urllib.request.urlopen(url, timeout=5, context=ctx) as r:
        return r.status, r.read(limit) if limit else r.read()


def main():
    print("局域网 IP:", local_ipv4())
    ensure_ssl_cert()

    engine = DummyEngine()
    engine.latest_jpeg = cv2.imencode(".jpg", np.zeros((480, 640, 3), np.uint8))[1].tobytes()
    web = WebServer(engine, log, {})
    web.start()
    try:
        for _ in range(30):
            if web.loop is not None:
                break
            time.sleep(0.1)

        status, body = get("http://127.0.0.1:18080/status")
        print("HTTP /status:", status, body.decode()[:120])

        status, body = get("http://127.0.0.1:18080/video", limit=100)
        print("HTTP /video:", status, body[:40])

        status, body = get("https://127.0.0.1:18443/", insecure=True)
        print("HTTPS / 页面:", status, len(body), "bytes, 含 WebSocket 路径:",
              b"/ws/phone" in body)

        try:
            import pyvirtualcam
            with pyvirtualcam.Camera(width=640, height=480, fps=15) as cam:
                cam.send(np.zeros((480, 640, 3), np.uint8))
                cam.sleep_until_next_frame()
                print("虚拟摄像头:", cam.device, "640x480 发送成功")
        except Exception as exc:
            print("虚拟摄像头不可用:", exc)
    finally:
        web.stop()
        time.sleep(0.3)
    print("冒烟测试完成")


if __name__ == "__main__":
    main()

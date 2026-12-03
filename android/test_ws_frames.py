#!/usr/bin/env python3
# -*- coding: utf-8 -*-
"""运行 WebSocket 帧头单元测试（纯 javac + java，不需要 Android SDK / 模拟器）。

    python android/test_ws_frames.py

这条用例盯的是一个曾经把推流彻底搞挂的 bug：帧头长度 >= 65536 时用 int 移位，
Java 会把移位量按 32 取模，8 字节长度被写成重复的两段，服务端算出天文数字后
直接按协议错误断开连接（表现为「手机连上就断开、电脑端没画面」）。
"""
from __future__ import annotations

import os
import subprocess
import sys
from pathlib import Path

ANDROID = Path(__file__).resolve().parent
ROOT = ANDROID.parent
OUT = ROOT / ".tools" / "testout"

JAVA_SRC = ANDROID / "app" / "src" / "main" / "java" / "com" / "phonecam" / "bridge" / "WsFrames.java"
TEST_SRC = ANDROID / "test" / "WsFramesTest.java"
MAIN = "com.phonecam.bridge.WsFramesTest"


def find_jdk() -> tuple[str, str]:
    """优先用项目自带的 JDK，其次用 JAVA_HOME，最后用 PATH 里的。"""
    candidates = [
        ROOT / ".tools" / "jdk-17.0.21+9" / "bin",
    ]
    if os.environ.get("JAVA_HOME"):
        candidates.append(Path(os.environ["JAVA_HOME"]) / "bin")
    for d in candidates:
        javac, java = d / "javac.exe", d / "java.exe"
        if not javac.exists():
            javac, java = d / "javac", d / "java"
        if javac.exists() and java.exists():
            return str(javac), str(java)
    return "javac", "java"


def run(cmd: list[str]) -> int:
    print("+", " ".join(cmd))
    return subprocess.call(cmd)


def main() -> int:
    for f in (JAVA_SRC, TEST_SRC):
        if not f.exists():
            print(f"缺少源文件：{f}")
            return 2

    javac, java = find_jdk()
    OUT.mkdir(parents=True, exist_ok=True)

    rc = run([javac, "-encoding", "UTF-8", "-d", str(OUT), str(JAVA_SRC), str(TEST_SRC)])
    if rc != 0:
        print("编译失败")
        return rc

    return run([java, "-Dfile.encoding=UTF-8", "-cp", str(OUT), MAIN])


if __name__ == "__main__":
    sys.exit(main())

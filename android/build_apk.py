#!/usr/bin/env python3
# -*- coding: utf-8 -*-
"""用 Android SDK 命令行工具直接构建并签名 APK（不依赖 Gradle）。"""

import glob
import shutil
import subprocess
import sys
import zipfile
from pathlib import Path

ROOT = Path(__file__).resolve().parent.parent
BASE = ROOT / "android"
TOOLS = ROOT / ".tools"
JDK = TOOLS / "jdk-17.0.21+9"
SDK = TOOLS / "android"
BT = SDK / "build-tools" / "34.0.0"
ANDROID_JAR = SDK / "platforms" / "android-34" / "android.jar"
SRC = BASE / "app" / "src" / "main"
BUILD = BASE / "build"
OUT = ROOT / "PhoneCamBridge.apk"

JAVAC = JDK / "bin" / "javac.exe"
KEYTOOL = JDK / "bin" / "keytool.exe"
JAVA = JDK / "bin" / "java.exe"
AAPT2 = BT / "aapt2.exe"
ZIPALIGN = BT / "zipalign.exe"
D8_CMD = [JAVA, "-cp", BT / "lib" / "d8.jar", "com.android.tools.r8.D8"]
APKSIGNER_CMD = [JAVA, "-jar", BT / "lib" / "apksigner.jar"]
KEYSTORE = BASE / "debug.keystore"


def run(cmd, cwd=None):
    print("+", " ".join(str(c) for c in cmd), flush=True)
    subprocess.run([str(c) for c in cmd], cwd=cwd, check=True)


def main():
    for p in (JAVAC, KEYTOOL, JAVA, AAPT2, ZIPALIGN, ANDROID_JAR,
              BT / "lib" / "d8.jar", BT / "lib" / "apksigner.jar"):
        if not p.exists():
            print("缺少工具：", p)
            return 1

    if BUILD.exists():
        shutil.rmtree(BUILD)
    for d in ("classes", "dex", "gen"):
        (BUILD / d).mkdir(parents=True, exist_ok=True)

    # 1. 调试签名密钥
    if not KEYSTORE.exists():
        run([KEYTOOL, "-genkeypair", "-keystore", KEYSTORE,
             "-storepass", "android", "-keypass", "android",
             "-alias", "androiddebugkey", "-dname",
             "CN=PhoneCamBridge,O=PhoneCamBridge,C=CN",
             "-validity", "10000", "-keyalg", "RSA", "-keysize", "2048"])

    # 2. 编译资源
    run([AAPT2, "compile", "--dir", SRC / "res", "-o", BUILD / "res.zip"])

    # 3. 编译 Java
    sources = glob.glob(str(SRC / "java" / "**" / "*.java"), recursive=True)
    run([JAVAC, "-source", "11", "-target", "11", "-Xlint:-options",
         "-encoding", "UTF-8", "-classpath", ANDROID_JAR,
         "-d", BUILD / "classes"] + sources)

    # 4. 链接成未签名 APK（仅 manifest + 资源）
    run([AAPT2, "link", "-o", BUILD / "unsigned.apk",
         "-I", ANDROID_JAR, "--manifest", SRC / "AndroidManifest.xml",
         "--java", BUILD / "gen", "--min-sdk-version", "24",
         "--target-sdk-version", "34", BUILD / "res.zip"])

    # 5. Java 类 -> dex
    class_files = glob.glob(str(BUILD / "classes" / "**" / "*.class"), recursive=True)
    run(D8_CMD + ["--lib", ANDROID_JAR, "--min-api", "24",
                  "--output", BUILD / "dex"] + class_files)

    # 6. 把 classes.dex 塞进 APK
    dex = BUILD / "dex" / "classes.dex"
    if not dex.exists():
        print("d8 未生成 classes.dex")
        return 1
    with zipfile.ZipFile(BUILD / "unsigned.apk", "a", zipfile.ZIP_DEFLATED) as z:
        z.write(dex, "classes.dex")

    # 7. 对齐
    run([ZIPALIGN, "-f", "-p", "4", BUILD / "unsigned.apk", BUILD / "aligned.apk"])

    # 8. 签名
    if OUT.exists():
        OUT.unlink()
    run(APKSIGNER_CMD + ["sign", "--ks", KEYSTORE,
                         "--ks-key-alias", "androiddebugkey",
                         "--ks-pass", "pass:android", "--key-pass", "pass:android",
                         "--out", OUT, BUILD / "aligned.apk"])
    run(APKSIGNER_CMD + ["verify", "--print-certs", OUT])

    print("\nAPK 已生成：", OUT, f"({OUT.stat().st_size / 1024 / 1024:.2f} MB)")
    return 0


if __name__ == "__main__":
    sys.exit(main())

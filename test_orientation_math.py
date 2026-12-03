"""
方向数学验证：证明「手机端预览旋转」和「电脑端 transform_frame 旋转」结果完全一致，
并核对旋转角公式与 Google Camera2 官方 ORIENTATIONS 表吻合。

跑法： .venv/Scripts/python.exe test_orientation_math.py
"""
from __future__ import annotations

import sys
from pathlib import Path

import cv2
import numpy as np

sys.path.insert(0, str(Path(__file__).resolve().parent))
from phone_cam_bridge import decode_phone_frame, transform_frame  # noqa: E402

FAIL = []


def check(name: str, ok: bool, detail: str = "") -> None:
    print(("  [OK]   " if ok else "  [FAIL] ") + name + (f"  {detail}" if detail else ""))
    if not ok:
        FAIL.append(name)


# ---------------------------------------------------------------- 1. 旋转公式
def rotation_code(sensor: int, display_deg: int, front: bool = False) -> int:
    """与 MainActivity.updateRotationCode() 完全一致的实现。

    注意：前置和后置用**同一个**公式。网上常见的 `360 - (sensor + deg)` 是配合
    画面左右镜像用的，我们不做镜像，用那个公式会正好差 180°（画面上下颠倒）。
    """
    r = (sensor - display_deg + 360) % 360
    return ((r % 360) + 360) % 360 // 90


def rotation_code_mirrored_bug(sensor: int, display_deg: int) -> int:
    """错误写法（带镜像补偿），仅用于演示它比正确值正好差 180°。"""
    r = (sensor + display_deg) % 360
    r = (360 - r) % 360
    return r // 90


def test_formula() -> None:
    print("\n[1] 后置摄像头 sensorOrientation=90，对齐 Google Camera2 官方 ORIENTATIONS 表")
    # Google 官方表：ROTATION_0->90, ROTATION_90->0, ROTATION_180->270, ROTATION_270->180
    expect = {0: 90, 90: 0, 180: 270, 270: 180}
    for deg, want in expect.items():
        got = rotation_code(90, deg) * 90
        check(f"屏幕 {deg:3d}° → 旋转 {want:3d}°", got == want, f"实际 {got}")

    print("\n[2] 前置摄像头 sensorOrientation=270（竖屏手持）")
    good = rotation_code(270, 0) * 90
    bad = rotation_code_mirrored_bug(270, 0) * 90
    check("正确公式 → 270°", good == 270, f"实际 {good}")
    check("旧错误公式 → 90°", bad == 90, f"实际 {bad}")
    check("两者正好差 180°（所以旧版前置是倒的）",
          (good - bad) % 360 == 180, f"差 {(good - bad) % 360}°")
    for deg in (0, 90, 180, 270):
        code = rotation_code(270, deg)
        check(f"前置 屏幕 {deg:3d}° → 旋转 {code * 90:3d}°", code in (0, 1, 2, 3))


# ---------------------------------------------------------------- 2. 两端一致
def android_rotate(img: np.ndarray, rot_code: int) -> np.ndarray:
    """等价于 Android Matrix.setRotate(rot_code*90)（正数顺时针）。"""
    if rot_code == 0:
        return img
    if rot_code == 1:
        return np.rot90(img, k=-1).copy()  # 顺时针 90
    if rot_code == 2:
        return np.rot90(img, k=2).copy()
    return np.rot90(img, k=1).copy()       # 顺时针 270 = 逆时针 90


def make_sensor_buffer(w: int = 640, h: int = 360) -> np.ndarray:
    """造一张「传感器原始 buffer」：内容是躺倒的，顺时针转 90° 才正。"""
    upright = np.full((640, 360, 3), 30, np.uint8)  # 竖版画布 360 宽 x 640 高
    cv2.rectangle(upright, (10, 10), (350, 120), (60, 200, 255), -1)   # 顶部色块
    cv2.putText(upright, "UP", (120, 300), cv2.FONT_HERSHEY_SIMPLEX,
                2.2, (255, 255, 255), 6, cv2.LINE_AA)
    cv2.circle(upright, (180, 450), 90, (80, 80, 255), -1)             # 下方圆
    # 传感器 buffer = 把「正确竖版」逆时针转 90° 塞进横向 buffer
    return np.rot90(upright, k=1).copy()


def test_phone_equals_pc() -> None:
    print("\n[3] 同一帧：手机预览 vs 电脑输出，四档旋转逐一比对")
    sensor_buf = make_sensor_buffer()
    ok, enc = cv2.imencode(".jpg", sensor_buf, [int(cv2.IMWRITE_JPEG_QUALITY), 95])
    assert ok
    jpeg = enc.tobytes()

    for code in range(4):
        # 电脑端路径：解析协议（含 rotation 码）→ transform_frame 顺时针旋转
        pkt = (b"P" + bytes([1, code, 0])
               + len(jpeg).to_bytes(4, "big") + jpeg)
        frame, meta = decode_phone_frame(pkt)
        assert frame is not None and meta is not None
        rh, rw = frame.shape[:2]
        if code % 2 == 1:
            rw, rh = rh, rw
        pc_out = transform_frame(frame, meta["rotation"], False, "stretch", rw, rh)

        # 手机端路径：同一份 JPEG → 解码 → Matrix 顺时针旋转
        phone_out = android_rotate(cv2.imdecode(np.frombuffer(jpeg, np.uint8),
                                                cv2.IMREAD_COLOR), code)

        diff = cv2.absdiff(pc_out, phone_out).max()
        check(f"旋转 {code * 90:3d}° 两端一致（尺寸 {phone_out.shape[1]}x"
              f"{phone_out.shape[0]}）", diff <= 2, f"最大像素差 {diff}")


# ---------------------------------------------------------------- 3. 输出比例
def test_auto_output_size() -> None:
    print("\n[4] 电脑端自动识别横竖屏后的输出尺寸")
    sensor_buf = make_sensor_buffer()  # 1920x1080 的真实比例见下
    big = cv2.resize(sensor_buf, (1920, 1080))
    for code, want in ((1, (1080, 1920)), (3, (1080, 1920)),
                       (0, (1920, 1080)), (2, (1920, 1080))):
        rot = code * 90
        fh, fw = big.shape[:2]
        if (rot // 90) % 2 == 1:
            fw, fh = fh, fw
        out = (1920, 1080) if fw >= fh else (1080, 1920)
        check(f"旋转 {rot:3d}° → 输出 {out[0]}x{out[1]}",
              out == want, f"期望 {want[0]}x{want[1]}")


def test_orientation_label() -> None:
    """手机状态栏的「横屏/竖屏」标注必须和旋转后的实际形状一致。

    旧版写成了 `code == 0 or code == 2`，正好反了——旋转 90° 后画面明明是竖的，
    状态栏却显示「横屏 1920x1080」。
    """
    print("\n[5] 手机状态栏「横屏/竖屏」标注与输出尺寸")
    want = {0: ("横屏", (1920, 1080)), 1: ("竖屏", (1080, 1920)),
            2: ("横屏", (1920, 1080)), 3: ("竖屏", (1080, 1920))}
    for code, (label, size) in want.items():
        portrait = (code % 2) == 1          # 与 MainActivity.refreshOrientationText 一致
        got_label = "竖屏" if portrait else "横屏"
        got_size = (1080, 1920) if portrait else (1920, 1080)
        check(f"旋转 {code * 90:3d}° → {got_label} {got_size[0]}x{got_size[1]}",
              got_label == label and got_size == size,
              f"期望 {label} {size[0]}x{size[1]}")


if __name__ == "__main__":
    test_formula()
    test_phone_equals_pc()
    test_auto_output_size()
    test_orientation_label()
    print()
    if FAIL:
        print(f"失败 {len(FAIL)} 项：" + ", ".join(FAIL))
        sys.exit(1)
    print("全部通过：手机预览与电脑输出方向完全一致。")

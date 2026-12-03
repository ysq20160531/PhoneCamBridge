"""定位「H.264 帧到了但解不出画面、且不报错」的原因。

手机端 MediaCodec 输出的每个 packet **不含 SPS/PPS**（参数集单独放在 csd-0/csd-1），
所以 H264Encoder 会把 config 拼在每个关键帧前面。如果 config 没拿到，
电脑端拿到的就是一串没有参数集的裸 slice，解码器不会抛异常，只会一直吐不出帧——
表现正是「收到 0.0 fps，日志无报错」。

这里用真实码流验证三种情况，确认这个判断。
"""
import io
import sys

import numpy as np

sys.path.insert(0, ".")

try:
    import av
except ImportError:
    print("跳过：没装 av")
    raise SystemExit(0)


def make_stream(w=320, h=180, n=45):
    """用 PyAV 编一段 H.264 Annex-B，返回 [(bytes, is_key)] 逐帧数据。"""
    buf = io.BytesIO()
    out = av.open(buf, mode="w", format="h264")
    st = out.add_stream("libx264", rate=30)
    st.width, st.height, st.pix_fmt = w, h, "yuv420p"
    st.options = {"x264-params": "keyint=15:min-keyint=15:scenecut=0"}
    frames = []
    for i in range(n):
        img = np.full((h, w, 3), i * 5 % 255, dtype=np.uint8)
        img[:, : w // 2] = (i * 9) % 255
        vf = av.VideoFrame.from_ndarray(img, format="rgb24")
        vf.pts = i
        for pkt in st.encode(vf):
            frames.append((bytes(pkt), bool(pkt.is_keyframe)))
    for pkt in st.encode(None):
        frames.append((bytes(pkt), bool(pkt.is_keyframe)))
    out.close()
    raw = buf.getvalue()
    return frames, raw


def split_nals(data: bytes):
    """按 Annex-B 起始码切出 NAL 单元，保留起始码。"""
    out = []
    starts = []
    i = 0
    while i < len(data) - 3:
        if data[i:i + 4] == b"\x00\x00\x00\x01":
            starts.append((i, 4))
            i += 4
        elif data[i:i + 3] == b"\x00\x00\x01":
            starts.append((i, 3))
            i += 3
        else:
            i += 1
    for n, (pos, sc) in enumerate(starts):
        end = starts[n + 1][0] if n + 1 < len(starts) else len(data)
        out.append(data[pos:end])
    return out


def parameter_sets(data: bytes):
    """只把 SPS(7) / PPS(8) 抠出来，拼成 config。"""
    return b"".join(nal for nal in split_nals(data)
                    if len(nal) > 4 and (nal[4] & 0x1F) in (7, 8))


def nal_types(data: bytes):
    """粗略列出 Annex-B 里的 NAL 类型。"""
    return [nal[4] & 0x1F for nal in split_nals(data) if len(nal) > 4]


def run(name, frames):
    ctx = av.CodecContext.create("h264", "r")
    got = 0
    err = None
    for data, key in frames:
        try:
            for pkt in ctx.parse(data):
                for fr in ctx.decode(pkt):
                    got += 1
        except Exception as exc:
            err = f"{type(exc).__name__}: {exc}"
            break
    print(f"  {name}: 解出 {got} 帧，异常={err}")
    return got


def main():
    frames, raw = make_stream()
    print(f"码流共 {len(frames)} 个 packet，关键帧 {sum(1 for _, k in frames if k)} 个")
    print(f"整段 NAL 类型：{nal_types(raw)[:12]}")

    first_types = nal_types(frames[0][0])
    print(f"第一个 packet 的 NAL 类型：{first_types}")

    sps = [f for f in frames if 7 in nal_types(f[0])]
    print(f"含 SPS(7) 的 packet 数：{len(sps)}")

    print("\n[1] 原样喂（参数集在流里）")
    run("原样", frames)

    print("\n[2] 去掉所有 SPS/PPS —— 模拟 config 没拿到")
    stripped = [(d, k) for d, k in frames if not ({7, 8} & set(nal_types(d)))]
    run("裸 slice", stripped)

    print("\n[3] 只给关键帧拼 SPS/PPS —— 模拟 H264Encoder.emit 的做法")
    sps_pps = b""
    for d, k in frames:
        sps_pps = parameter_sets(d)
        if sps_pps:
            break
    print(f"  抠出的 config NAL 类型：{nal_types(sps_pps)}，长度 {len(sps_pps)}")
    merged = [((sps_pps + d) if k else d, k) for d, k in stripped]
    run("关键帧拼 config", merged)

    print("\n[4] 只给第一帧拼 SPS/PPS —— 验证「首帧必带」够不够")
    first_with_cfg = [(sps_pps + stripped[0][0], True)] + stripped[1:]
    run("首帧拼 config", first_with_cfg)

    print("\n[5] 每帧都拼 SPS/PPS —— 不依赖关键帧标志和接入时机")
    every = [(sps_pps + d, k) for d, k in stripped]
    run("每帧拼 config", every)

    print("\n[6] 完整模拟 MediaCodec：每帧剥掉参数集，关键帧再拼回去")
    clean = []
    for d, k in frames:
        sliced = b"".join(nal for nal in split_nals(d)
                          if len(nal) <= 4 or (nal[4] & 0x1F) not in (7, 8))
        clean.append(((sps_pps + sliced) if k else sliced, k))
    run("仿真手机端", clean)

    print("\n[7] 先单独发一份纯 SPS/PPS，再发裸 slice —— 拟采用的加固方案")
    ctx = av.CodecContext.create("h264", "r")
    got = 0
    err = None
    try:
        for pkt in ctx.parse(sps_pps):
            got += len(list(ctx.decode(pkt)))
    except Exception as exc:
        err = f"{type(exc).__name__}: {exc}"
    print(f"  纯参数集阶段：出帧 {got}，异常={err}")
    got2, err2 = 0, None
    try:
        for d, k in clean:
            for pkt in ctx.parse(d):
                for fr in ctx.decode(pkt):
                    got2 += 1
    except Exception as exc:
        err2 = f"{type(exc).__name__}: {exc}"
    print(f"  后续视频阶段：出帧 {got2}，异常={err2}")


main()

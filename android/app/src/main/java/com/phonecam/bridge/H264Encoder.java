package com.phonecam.bridge;

import android.media.MediaCodec;
import android.media.MediaCodecInfo;
import android.media.MediaFormat;
import android.os.Build;
import android.os.Bundle;
import android.util.Log;
import android.view.Surface;

import java.io.ByteArrayOutputStream;
import java.io.IOException;
import java.nio.ByteBuffer;

/**
 * 硬件 H.264 编码器（MediaCodec + Surface 输入）。
 *
 * <p>为什么要换 H.264：之前用 ImageReader 逐帧出 JPEG，码率是 H.264 的 14 倍，
 * 而且安卓的 JPEG 编码器是为「拍照」设计的，连续编码能力很差——
 * 实测 720p 只有 9-10fps、1080p 只有 3-4fps。换成为「视频」设计的硬件编码器后，
 * 1080p30 只要 2-3 Mbps，解码也快得多。
 *
 * <p>摄像头直接把画面写进 {@link #getSurface()}，编码结果从 {@link Sink} 回调出来。
 * 输出是 Annex-B 格式（带 00 00 00 01 起始码），电脑端可以直接喂给 ffmpeg/PyAV。
 */
final class H264Encoder {

    private static final String TAG = "PhoneCamBridge";

    /** 编码结果回调。data 已经带上 SPS/PPS（每个关键帧都自带，中途接入也能解）。 */
    interface Sink {
        void onEncodedFrame(byte[] data, boolean keyframe);
    }

    private final int width;
    private final int height;
    private final int fps;
    private int bitrate;
    private final boolean highQuality;

    private MediaCodec codec;
    private Surface surface;
    private Thread drainThread;
    private volatile boolean running = false;
    /** SPS/PPS，每个关键帧前都拼一份，保证任何时刻接入都能独立解码 */
    private volatile byte[] config;
    private volatile Sink sink;

    H264Encoder(int width, int height, int fps, int bitrate) {
        this(width, height, fps, bitrate, false);
    }

    H264Encoder(int width, int height, int fps, int bitrate, boolean highQuality) {
        this.width = width;
        this.height = height;
        this.fps = fps;
        this.bitrate = bitrate;
        this.highQuality = highQuality;
    }

    Surface getSurface() {
        return surface;
    }

    /** 配置并启动编码器；设备不支持时抛 IOException，由调用方回退到 JPEG。 */
    void start(Sink sink) throws IOException {
        this.sink = sink;
        MediaFormat fmt = MediaFormat.createVideoFormat(MediaFormat.MIMETYPE_VIDEO_AVC, width, height);
        fmt.setInteger(MediaFormat.KEY_COLOR_FORMAT,
                MediaCodecInfo.CodecCapabilities.COLOR_FormatSurface);
        fmt.setInteger(MediaFormat.KEY_BIT_RATE, bitrate);
        fmt.setInteger(MediaFormat.KEY_FRAME_RATE, fps);
        fmt.setInteger(MediaFormat.KEY_I_FRAME_INTERVAL, 1); // 每秒一个关键帧，断流恢复快
        if (Build.VERSION.SDK_INT >= 29) {
            // 禁止 B 帧重排延迟，保证实时推流最低延迟
            fmt.setInteger(MediaFormat.KEY_MAX_B_FRAMES, 0);
        }
        if (Build.VERSION.SDK_INT >= 30) {
            try {
                fmt.setInteger(MediaFormat.KEY_LATENCY, 0);
            } catch (Exception ignored) {
            }
        }

        codec = MediaCodec.createEncoderByType(MediaFormat.MIMETYPE_VIDEO_AVC);
        // 优先用 VBR，画质更稳；USB 高画质模式尝试开启 High Profile
        boolean profileSet = false;
        try {
            MediaCodecInfo.CodecCapabilities caps =
                    codec.getCodecInfo().getCapabilitiesForType(MediaFormat.MIMETYPE_VIDEO_AVC);
            if (caps.getEncoderCapabilities()
                    .isBitrateModeSupported(MediaCodecInfo.EncoderCapabilities.BITRATE_MODE_VBR)) {
                fmt.setInteger(MediaFormat.KEY_BITRATE_MODE,
                        MediaCodecInfo.EncoderCapabilities.BITRATE_MODE_VBR);
            }
            if (highQuality && caps.profileLevels != null) {
                int bestLevel = 0;
                for (MediaCodecInfo.CodecProfileLevel pl : caps.profileLevels) {
                    if (pl.profile == MediaCodecInfo.CodecProfileLevel.AVCProfileHigh
                            && pl.level > bestLevel) {
                        bestLevel = pl.level;
                    }
                }
                if (bestLevel > 0) {
                    fmt.setInteger(MediaFormat.KEY_PROFILE,
                            MediaCodecInfo.CodecProfileLevel.AVCProfileHigh);
                    fmt.setInteger(MediaFormat.KEY_LEVEL, bestLevel);
                    profileSet = true;
                }
            }
        } catch (Exception ignored) {
        }

        try {
            codec.configure(fmt, null, null, MediaCodec.CONFIGURE_FLAG_ENCODE);
        } catch (Exception e) {
            if (!profileSet) throw e;
            // 部分机型声明了 High Profile 但拒绝特定配置，回退默认 Profile 重试
            codec.release();
            codec = MediaCodec.createEncoderByType(MediaFormat.MIMETYPE_VIDEO_AVC);
            MediaFormat fallbackFmt = MediaFormat.createVideoFormat(
                    MediaFormat.MIMETYPE_VIDEO_AVC, width, height);
            fallbackFmt.setInteger(MediaFormat.KEY_COLOR_FORMAT,
                    MediaCodecInfo.CodecCapabilities.COLOR_FormatSurface);
            fallbackFmt.setInteger(MediaFormat.KEY_BIT_RATE, bitrate);
            fallbackFmt.setInteger(MediaFormat.KEY_FRAME_RATE, fps);
            fallbackFmt.setInteger(MediaFormat.KEY_I_FRAME_INTERVAL, 1);
            if (Build.VERSION.SDK_INT >= 29) {
                fallbackFmt.setInteger(MediaFormat.KEY_MAX_B_FRAMES, 0);
            }
            codec.configure(fallbackFmt, null, null, MediaCodec.CONFIGURE_FLAG_ENCODE);
        }
        surface = codec.createInputSurface();
        codec.start();

        running = true;
        drainThread = new Thread(this::drainLoop, "h264-drain");
        drainThread.setDaemon(true);
        drainThread.start();
        Log.d(TAG, "H264 encoder started " + width + "x" + height + "@" + fps
                + " " + bitrate / 1000 + "kbps");
    }

    private void drainLoop() {
        MediaCodec.BufferInfo info = new MediaCodec.BufferInfo();
        while (running) {
            int idx;
            try {
                idx = codec.dequeueOutputBuffer(info, 10_000);
            } catch (IllegalStateException e) {
                break;
            }
            if (idx == MediaCodec.INFO_OUTPUT_FORMAT_CHANGED) {
                captureConfig(codec.getOutputFormat());
                continue;
            }
            if (idx == MediaCodec.INFO_TRY_AGAIN_LATER
                    || idx == MediaCodec.INFO_OUTPUT_BUFFERS_CHANGED) {
                continue;
            }
            if (idx < 0) continue;

            try {
                ByteBuffer buf = codec.getOutputBuffer(idx);
                if (buf != null && info.size > 0) {
                    buf.position(info.offset);
                    buf.limit(info.offset + info.size);
                    byte[] data = new byte[info.size];
                    buf.get(data);

                    if ((info.flags & MediaCodec.BUFFER_FLAG_CODEC_CONFIG) != 0) {
                        if (isAnnexBParameterSet(data)) config = data;
                    } else {
                        // 兜底：csd 没给对时，从 IDR 里直接抠参数集
                        captureInBand(data);
                        boolean key = (info.flags & MediaCodec.BUFFER_FLAG_KEY_FRAME) != 0;
                        emit(data, key);
                    }
                }
            } catch (Exception e) {
                Log.d(TAG, "drain: " + e.getMessage());
            } finally {
                try {
                    codec.releaseOutputBuffer(idx, false);
                } catch (Exception ignored) {
                }
            }
        }
    }

    private void captureConfig(MediaFormat outFmt) {
        try {
            ByteArrayOutputStream bos = new ByteArrayOutputStream();
            for (String key : new String[]{"csd-0", "csd-1"}) {
                ByteBuffer b = outFmt.getByteBuffer(key);
                if (b != null) {
                    byte[] tmp = new byte[b.remaining()];
                    b.get(tmp);
                    bos.write(tmp, 0, tmp.length);
                }
            }
            if (bos.size() > 0) {
                byte[] cand = bos.toByteArray();
                // 有些机型的 csd-0 给的是 AVCDecoderConfigurationRecord（以 0x01 开头），
                // 不是 Annex-B。拼到关键帧前面只会让解码器直接报 InvalidData。
                // 只接受真正带起始码、且含 SPS(7)/PPS(8) 的参数集。
                if (isAnnexBParameterSet(cand)) config = cand;
                else Log.d(TAG, "csd 不是 Annex-B 参数集，忽略 " + cand.length + " 字节");
            }
        } catch (Exception e) {
            Log.d(TAG, "csd: " + e.getMessage());
        }
    }

    /**
     * 兜底：从输出码流里直接抠 SPS/PPS。
     * 个别机型既不填 csd，也不给 CODEC_CONFIG 标志，但会在 IDR 前面带上参数集。
     */
    private void captureInBand(byte[] data) {
        if (config != null) return;
        ByteArrayOutputStream bos = new ByteArrayOutputStream();
        int i = 0;
        while (i + 4 <= data.length) {
            int sc;
            if (data[i] == 0 && data[i + 1] == 0 && data[i + 2] == 0 && data[i + 3] == 1) {
                sc = 4;
            } else if (i + 3 <= data.length && data[i] == 0 && data[i + 1] == 0
                    && data[i + 2] == 1) {
                sc = 3;
            } else {
                i++;
                continue;
            }
            int nal = i + sc;
            if (nal < data.length) {
                int type = data[nal] & 0x1F;
                if (type == 7 || type == 8) {
                    // 找到下一个起始码，或者一直走到缓冲区末尾。
                    // 不能写成 end + 3 <= data.length：那样会把末尾 NAL 的最后 2 字节丢掉。
                    int end = i + 1;
                    while (end < data.length) {
                        boolean nextSc = false;
                        if (data[end] == 0 && end + 1 < data.length
                                && data[end + 1] == 0) {
                            if (end + 2 < data.length && data[end + 2] == 1) nextSc = true;
                            else if (end + 3 < data.length && data[end + 2] == 0
                                    && data[end + 3] == 1) nextSc = true;
                        }
                        if (nextSc) break;
                        end++;
                    }
                    bos.write(data, i, end - i);
                }
            }
            i += sc;
        }
        if (bos.size() > 0) {
            config = bos.toByteArray();
            Log.d(TAG, "从码流中提取到参数集 " + config.length + " 字节");
        }
    }

    /** config 必须是 Annex-B 起始码开头、且含 SPS(7) 或 PPS(8)。 */
    private static boolean isAnnexBParameterSet(byte[] b) {
        if (b.length < 5) return false;
        for (int i = 0; i + 4 < b.length; i++) {
            int sc = 0;
            if (b[i] == 0 && b[i + 1] == 0 && b[i + 2] == 0 && b[i + 3] == 1) sc = 4;
            else if (b[i] == 0 && b[i + 1] == 0 && b[i + 2] == 1) sc = 3;
            if (sc > 0 && i + sc < b.length) {
                int type = b[i + sc] & 0x1F;
                if (type == 7 || type == 8) return true;
            }
        }
        return false;
    }

    /** 开始推流时先单独发一份纯参数集，确保解码器在收 slice 之前已初始化。 */
    byte[] getConfig() {
        byte[] cfg = config;
        return cfg == null ? null : cfg.clone();
    }

    private void emit(byte[] data, boolean key) {
        byte[] cfg = config;
        // 关键帧前面拼上 SPS/PPS：这样电脑端任何时刻连上来都能独立解码
        if (key && cfg != null && cfg.length > 0) {
            byte[] merged = new byte[cfg.length + data.length];
            System.arraycopy(cfg, 0, merged, 0, cfg.length);
            System.arraycopy(data, 0, merged, cfg.length, data.length);
            data = merged;
        }
        Sink s = sink;
        if (s != null) s.onEncodedFrame(data, key);
    }

    /** 让编码器立刻产出一个关键帧（开始推流时用，电脑端能马上出画面）。 */
    void requestKeyFrame() {
        MediaCodec c = codec;
        if (c == null) return;
        try {
            Bundle b = new Bundle();
            b.putInt(MediaCodec.PARAMETER_KEY_REQUEST_SYNC_FRAME, 0);
            c.setParameters(b);
        } catch (Exception e) {
            Log.d(TAG, "sync frame: " + e.getMessage());
        }
    }

    /** 运行时调整码率（自适应带宽用）。 */
    void setBitrate(int bps) {
        if (bps == bitrate) return;
        bitrate = bps;
        MediaCodec c = codec;
        if (c == null) return;
        try {
            Bundle b = new Bundle();
            b.putInt(MediaCodec.PARAMETER_KEY_VIDEO_BITRATE, bps);
            c.setParameters(b);
        } catch (Exception e) {
            Log.d(TAG, "bitrate: " + e.getMessage());
        }
    }

    int getBitrate() {
        return bitrate;
    }

    void stop() {
        running = false;
        Thread t = drainThread;
        drainThread = null;
        if (t != null) {
            try {
                t.join(400);
            } catch (InterruptedException ignored) {
            }
        }
        if (codec != null) {
            try {
                codec.stop();
            } catch (Exception ignored) {
            }
            try {
                codec.release();
            } catch (Exception ignored) {
            }
            codec = null;
        }
        if (surface != null) {
            try {
                surface.release();
            } catch (Exception ignored) {
            }
            surface = null;
        }
        config = null;
    }
}

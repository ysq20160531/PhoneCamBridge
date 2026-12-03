package com.phonecam.bridge;

import java.io.IOException;
import java.io.OutputStream;

/**
 * RFC6455 帧头编码。
 *
 * <p>单独抽出来是为了能脱离 Android 跑单元测试——之前这里踩过一个很隐蔽的坑：
 * 长度 >= 65536 时用 {@code int} 做 {@code len >>> (8 * i)}，而 Java 会把 int 的
 * 移位量按 32 取模，于是 {@code len >>> 56} 实际等于 {@code len >>> 24}，
 * 8 字节长度被写成重复的两段，服务端算出的长度是真实值的几十亿倍，
 * 直接按协议错误断开连接。表现就是「手机一连上就断开、电脑端没画面」。
 *
 * <p>所以这里必须先把长度提升成 {@code long} 再移位。
 */
final class WsFrames {

    private WsFrames() {
    }

    /**
     * 写一个 FIN 帧头（含掩码位与长度字段），不含掩码 key 和负载。
     *
     * @param opcode 0x2 = 二进制，0xA = pong，0x8 = close
     * @param len    负载字节数
     */
    static void writeHeader(OutputStream out, int opcode, int len) throws IOException {
        out.write(0x80 | (opcode & 0x0F)); // FIN + opcode
        if (len < 126) {
            out.write(0x80 | len);         // 掩码位 + 7 位长度
        } else if (len < 65536) {
            out.write(0x80 | 126);
            out.write((len >>> 8) & 0xFF);
            out.write(len & 0xFF);
        } else {
            out.write(0x80 | 127);
            long n = len & 0xFFFFFFFFL;    // 必须先转 long，见类注释
            for (int i = 7; i >= 0; i--) {
                out.write((int) ((n >>> (8 * i)) & 0xFF));
            }
        }
    }
}

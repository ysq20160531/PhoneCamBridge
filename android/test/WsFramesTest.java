package com.phonecam.bridge;

import java.io.ByteArrayOutputStream;

/**
 * WsFrames 单元测试：把写出的帧头再解析回来，验证长度字段正确。
 *
 * <p>不依赖 Android SDK，可以直接用 javac + java 跑：
 * <pre>
 *   javac -d build/test android/app/src/main/java/com/phonecam/bridge/WsFrames.java \
 *                    android/test/WsFramesTest.java
 *   java -cp build/test com.phonecam.bridge.WsFramesTest
 * </pre>
 */
public final class WsFramesTest {

    private static int failed = 0;

    public static void main(String[] args) throws Exception {
        // 覆盖三个长度分支的边界：<126、126..65535、>=65536
        int[] lengths = {
                0, 1, 125, 126, 127, 300,
                65534, 65535, 65536, 65537,
                200_000, 1_000_000, 2_500_000, 8_000_000
        };
        for (int len : lengths) {
            check(len);
        }
        // 专门盯住曾经出错的那几个值
        for (int len : new int[]{65_536, 1_000_000, 2_097_152}) {
            checkNoDuplicatePattern(len);
        }

        System.out.println();
        if (failed > 0) {
            System.out.println("失败 " + failed + " 项");
            System.exit(1);
        }
        System.out.println("全部通过：帧头长度字段正确。");
    }

    /** 写出帧头，再按 RFC6455 的规则解析回来，长度必须一致。 */
    private static void check(int len) throws Exception {
        ByteArrayOutputStream out = new ByteArrayOutputStream();
        WsFrames.writeHeader(out, 0x2, len);
        byte[] h = out.toByteArray();

        int b0 = h[0] & 0xFF;
        int b1 = h[1] & 0xFF;
        boolean fin = (b0 & 0x80) != 0;
        int opcode = b0 & 0x0F;
        boolean masked = (b1 & 0x80) != 0;
        int len7 = b1 & 0x7F;

        long parsed;
        int headerLen;
        if (len7 < 126) {
            parsed = len7;
            headerLen = 2;
        } else if (len7 == 126) {
            parsed = ((long) (h[2] & 0xFF) << 8) | (h[3] & 0xFF);
            headerLen = 4;
        } else {
            parsed = 0;
            for (int i = 0; i < 8; i++) {
                parsed = (parsed << 8) | (h[2 + i] & 0xFF);
            }
            headerLen = 10;
        }

        boolean ok = fin && opcode == 0x2 && masked && parsed == len && h.length == headerLen;
        System.out.printf("  [%s] len=%-8d 头长=%d 解析=%d%n",
                ok ? "OK" : "FAIL", len, headerLen, parsed);
        if (!ok) failed++;
    }

    /** 出 bug 时 8 字节长度会写成「高 4 字节 == 低 4 字节」的重复形态。 */
    private static void checkNoDuplicatePattern(int len) throws Exception {
        ByteArrayOutputStream out = new ByteArrayOutputStream();
        WsFrames.writeHeader(out, 0x2, len);
        byte[] h = out.toByteArray();
        boolean hiZero = true;
        for (int i = 2; i < 6; i++) {
            if (h[i] != 0) hiZero = false;
        }
        boolean ok = h.length == 10 && hiZero;
        System.out.printf("  [%s] len=%-8d 8 字节长度 = %s（高 4 字节必须全 0）%n",
                ok ? "OK" : "FAIL", len, toHex(h, 2, 10));
        if (!ok) failed++;
    }

    private static String toHex(byte[] a, int from, int to) {
        StringBuilder sb = new StringBuilder();
        for (int i = from; i < to; i++) {
            if (sb.length() > 0) sb.append(' ');
            sb.append(String.format("%02x", a[i] & 0xFF));
        }
        return sb.toString();
    }
}

package com.phonecam.bridge;

import android.util.Base64;
import android.os.Handler;

import java.io.ByteArrayOutputStream;
import java.io.IOException;
import java.io.InputStream;
import java.io.OutputStream;
import java.net.InetSocketAddress;
import java.net.Socket;
import java.nio.charset.StandardCharsets;
import java.security.SecureRandom;

/**
 * 极简 RFC6455 WebSocket 客户端（仅客户端 -> 服务端二进制帧 + 回应 ping）。
 * 不依赖任何第三方库，方便纯命令行构建 APK。
 */
public class WsClient {
    private final SecureRandom random = new SecureRandom();
    private Socket socket;
    private OutputStream out;
    private InputStream in;
    private Thread reader;
    private volatile boolean closed = true;
    /** 掩码运算复用缓冲区（只在 synchronized 方法里用，无需加锁） */
    private byte[] maskBuf = new byte[0];

    public boolean isConnected() {
        return !closed && socket != null && socket.isConnected();
    }

    public void connect(String host, int port, int timeoutMs) throws IOException {
        close();
        Socket s = new Socket();
        s.connect(new InetSocketAddress(host, port), timeoutMs);
        s.setSoTimeout(0);
        s.setTcpNoDelay(true);
        this.socket = s;
        this.out = s.getOutputStream();
        this.in = s.getInputStream();

        byte[] nonce = new byte[16];
        random.nextBytes(nonce);
        String key = Base64.encodeToString(nonce, Base64.NO_WRAP);
        String req = "GET /ws/phone HTTP/1.1\r\n"
                + "Host: " + host + ":" + port + "\r\n"
                + "Upgrade: websocket\r\n"
                + "Connection: Upgrade\r\n"
                + "Sec-WebSocket-Key: " + key + "\r\n"
                + "Sec-WebSocket-Version: 13\r\n"
                + "\r\n";
        out.write(req.getBytes(StandardCharsets.UTF_8));
        out.flush();

        // 读取并校验握手响应头
        ByteArrayOutputStream header = new ByteArrayOutputStream();
        int b;
        while ((b = in.read()) != -1) {
            header.write(b);
            if (header.size() >= 4) {
                byte[] arr = header.toByteArray();
                if (arr[arr.length - 4] == '\r' && arr[arr.length - 3] == '\n'
                        && arr[arr.length - 2] == '\r' && arr[arr.length - 1] == '\n') {
                    break;
                }
            }
            if (header.size() > 65536) throw new IOException("握手响应过大");
        }
        String response = new String(header.toByteArray(), StandardCharsets.ISO_8859_1);
        if (!response.startsWith("HTTP/1.1 101") && !response.startsWith("HTTP/1.0 101")) {
            throw new IOException("WebSocket 握手失败: " + response.split("\r\n")[0]);
        }
        closed = false;
        reader = new Thread(this::readLoop, "ws-reader");
        reader.setDaemon(true);
        reader.start();
    }

    /** 发送一帧二进制数据（客户端必须加掩码）。 */
    public synchronized void sendBinary(byte[] payload) throws IOException {
        if (closed || out == null) throw new IOException("未连接");
        int len = payload.length;
        WsFrames.writeHeader(out, 0x2, len);
        byte[] mask = new byte[4];
        random.nextBytes(mask);
        out.write(mask);
        out.write(maskedCopy(payload, mask), 0, len);
        out.flush();
    }

    /** 复用缓冲区做掩码运算，避免每帧都新建一个和图像同样大的数组。 */
    private byte[] maskedCopy(byte[] payload, byte[] mask) {
        int len = payload.length;
        if (maskBuf.length < len) maskBuf = new byte[len];
        for (int i = 0; i < len; i++) maskBuf[i] = (byte) (payload[i] ^ mask[i & 3]);
        return maskBuf;
    }

    private synchronized void sendPong(byte[] payload) throws IOException {
        if (closed || out == null) return;
        int len = payload.length;
        WsFrames.writeHeader(out, 0xA, len);
        byte[] mask = new byte[4];
        random.nextBytes(mask);
        out.write(mask);
        out.write(maskedCopy(payload, mask), 0, len);
        out.flush();
    }

    private void readLoop() {
        try {
            while (!closed && in != null) {
                int a = in.read();
                if (a < 0) break;
                int b = in.read();
                if (b < 0) break;
                int opcode = a & 0x0F;
                long len = b & 0x7F;
                boolean masked = (b & 0x80) != 0;
                if (len == 126) {
                    len = ((long) in.read() << 8) | in.read();
                } else if (len == 127) {
                    len = 0;
                    for (int i = 0; i < 8; i++) len = (len << 8) | in.read();
                }
                byte[] mask = masked ? new byte[4] : null;
                if (masked) {
                    for (int i = 0; i < 4; i++) mask[i] = (byte) in.read();
                }
                if (len < 0 || len > 8 * 1024 * 1024) break;
                byte[] payload = new byte[(int) len];
                int off = 0;
                while (off < payload.length) {
                    int n = in.read(payload, off, payload.length - off);
                    if (n < 0) throw new IOException("连接关闭");
                    off += n;
                }
                if (masked) {
                    for (int i = 0; i < payload.length; i++) payload[i] ^= mask[i & 3];
                }
                if (opcode == 0x9) {
                    sendPong(payload);
                } else if (opcode == 0x8) {
                    break;
                }
            }
        } catch (Exception ignored) {
        } finally {
            closed = true;
        }
    }

    public void close() {
        closed = true;
        try {
            if (socket != null) socket.close();
        } catch (Exception ignored) {
        }
        socket = null;
        out = null;
        in = null;
        reader = null;
    }
}

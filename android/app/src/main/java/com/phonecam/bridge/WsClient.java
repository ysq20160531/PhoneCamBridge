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
import java.util.concurrent.ThreadLocalRandom;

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
    /** 发送缓冲区复用（仅在 synchronized 方法中使用），避免每帧拆分多次 socket write */
    private byte[] sendBuf = new byte[0];

    public boolean isConnected() {
        return !closed && socket != null && socket.isConnected();
    }

    public void connect(String host, int port, int timeoutMs) throws IOException {
        connect(host, port, "/ws/phone", timeoutMs);
    }

    public void connect(String host, int port, String path, int timeoutMs) throws IOException {
        close();
        Socket s = new Socket();
        s.setSendBufferSize("127.0.0.1".equals(host) ? 1024 * 1024 : 512 * 1024);
        s.connect(new InetSocketAddress(host, port), timeoutMs);
        s.setSoTimeout(0);
        s.setTcpNoDelay(true);
        this.socket = s;
        this.out = s.getOutputStream();
        this.in = s.getInputStream();

        String wsPath = (path == null || path.isEmpty()) ? "/ws/phone" : path;
        byte[] nonce = new byte[16];
        random.nextBytes(nonce);
        String key = Base64.encodeToString(nonce, Base64.NO_WRAP);
        String req = "GET " + wsPath + " HTTP/1.1\r\n"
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

    /** 发送一帧二进制数据（客户端必须加掩码，单次 write 发出）。 */
    public synchronized void sendBinary(byte[] payload) throws IOException {
        writeFrame(0x2, payload);
    }

    private synchronized void sendPong(byte[] payload) throws IOException {
        if (closed || out == null) return;
        writeFrame(0xA, payload);
    }

    private void writeFrame(int opcode, byte[] payload) throws IOException {
        if (closed || out == null) throw new IOException("未连接");
        int len = payload.length;
        int hdrLen = len <= 125 ? 2 : (len <= 65535 ? 4 : 10);
        int total = hdrLen + 4 + len;
        if (sendBuf.length < total) sendBuf = new byte[total];

        sendBuf[0] = (byte) (0x80 | (opcode & 0x0F));
        if (len <= 125) {
            sendBuf[1] = (byte) (0x80 | len);
        } else if (len <= 65535) {
            sendBuf[1] = (byte) (0x80 | 126);
            sendBuf[2] = (byte) ((len >>> 8) & 0xFF);
            sendBuf[3] = (byte) (len & 0xFF);
        } else {
            sendBuf[1] = (byte) (0x80 | 127);
            long l = len & 0xFFFFFFFFL;
            for (int i = 0; i < 8; i++) {
                sendBuf[2 + i] = (byte) ((l >>> (8 * (7 - i))) & 0xFF);
            }
        }

        byte[] mask = new byte[4];
        ThreadLocalRandom.current().nextBytes(mask);
        System.arraycopy(mask, 0, sendBuf, hdrLen, 4);
        int off = hdrLen + 4;
        for (int i = 0; i < len; i++) {
            sendBuf[off + i] = (byte) (payload[i] ^ mask[i & 3]);
        }
        out.write(sendBuf, 0, total);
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

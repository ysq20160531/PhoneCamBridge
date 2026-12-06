package com.phonecam.bridge;

import android.Manifest;
import android.app.Activity;
import android.content.Context;
import android.content.pm.PackageManager;
import android.content.res.Configuration;
import android.graphics.Bitmap;
import android.graphics.BitmapFactory;
import android.graphics.ImageFormat;
import android.graphics.Matrix;
import android.hardware.camera2.CameraAccessException;
import android.hardware.camera2.CameraCaptureSession;
import android.hardware.camera2.CameraCharacteristics;
import android.hardware.camera2.CameraDevice;
import android.hardware.camera2.CameraManager;
import android.hardware.camera2.CaptureRequest;
import android.hardware.camera2.params.StreamConfigurationMap;
import android.media.Image;
import android.media.ImageReader;
import android.media.MediaCodec;
import android.graphics.SurfaceTexture;
import android.graphics.drawable.GradientDrawable;
import android.os.Build;
import android.os.Bundle;
import android.os.Handler;
import android.os.HandlerThread;
import android.text.InputType;
import android.text.TextUtils;
import android.text.method.DigitsKeyListener;
import android.util.Log;
import android.util.Range;
import android.util.Size;
import android.util.TypedValue;
import android.view.Gravity;
import android.view.Surface;
import android.view.TextureView;
import android.view.View;
import android.view.ViewGroup;
import android.widget.AdapterView;
import android.widget.ArrayAdapter;
import android.widget.Button;
import android.widget.EditText;
import android.widget.FrameLayout;
import android.widget.ImageView;
import android.widget.LinearLayout;
import android.widget.Spinner;
import android.widget.TextView;
import android.widget.Toast;

import java.io.InputStream;
import java.io.OutputStream;
import java.net.DatagramPacket;
import java.net.DatagramSocket;
import java.net.InetSocketAddress;
import java.net.Socket;
import java.nio.ByteBuffer;
import java.nio.charset.StandardCharsets;
import java.util.Collections;
import java.util.Locale;
import java.util.concurrent.ArrayBlockingQueue;
import java.util.concurrent.ExecutorService;
import java.util.concurrent.Executors;
import java.util.concurrent.TimeUnit;

/**
 * 原生安卓端：Camera2 采集 → 硬件 H.264 编码 → WebSocket 推流。
 *
 * <p>关键设计（这几轮踩坑后的结论）：
 * <ul>
 *   <li><b>推流走 MediaCodec 硬件 H.264</b>：摄像头直接写进编码器 Surface，
 *       码率只有逐帧 JPEG 的 1/14，而且用的是为视频设计的编码器。
 *       之前用 ImageReader 逐帧出 JPEG，720p 只有 9-10fps、1080p 只有 3-4fps——
 *       安卓的 JPEG 编码器是为拍照设计的，连续编码能力很差。</li>
 *   <li>本机预览另开一路小尺寸 JPEG（约 640 宽），只用来显示，不影响推流。</li>
 *   <li>不用 TextureView + 矩阵变换：TextureView 会用自己的 view 尺寸覆盖
 *       {@code setDefaultBufferSize}，矩阵基准和真实 buffer 尺寸对不上，
 *       结果就是画面偏小、偏右、方向乱。</li>
 *   <li>方向不用加速度计（手持晃动/平放时读数会在 90°/180° 之间乱跳），
 *       改用「屏幕旋转角」，稳定且与用户看到的 UI 一致。</li>
 * </ul>
 */
public class MainActivity extends Activity
        implements AdapterView.OnItemSelectedListener, View.OnClickListener {

    private static final String TAG = "PhoneCamBridge";
    private static final int[] SIZES = {1920, 1920, 1280, 960, 640};
    /** 每档清晰度对应的目标帧率 */
    private static final int[] FPS = {60, 30, 30, 30, 30};
    /** Wi-Fi 无线模式目标码率（bps） */
    private static final int[] WIFI_BITRATES = {6_000_000, 4_500_000, 2_500_000, 1_500_000, 900_000};
    /** USB 有线无损模式目标码率（bps，走 127.0.0.1 隧道几乎无带宽限制） */
    private static final int[] USB_BITRATES = {28_000_000, 20_000_000, 12_000_000, 8_000_000, 5_000_000};
    /** 默认 720p（Wi-Fi 求稳；检测到 USB 时若未手动选档会自动升至 1080p） */
    private static final int DEFAULT_QUALITY_POS = 2;
    /**
     * 预览尺寸（H.264 模式下走 TextureView SurfaceTexture 零拷贝 GPU 预览，
     * 属于 PRIV+PRIV 标准组合，100% 兼容各类机型且零 CPU 开销）。
     */
    private static final int PREVIEW_TARGET_W = 640;
    private static final String[] QUALITY_LABELS = {
            "极清 1080p60",
            "超清 1080p",
            "高清 720p",
            "流畅 540p",
            "省电 480p"
    };
    private static final String[] CONN_LABELS = {
            "自动(USB优先)",
            "USB 无损",
            "Wi-Fi 无线"
    };

    // ---- 界面配色（深色，尽量让预览吸走全部注意力） ----
    private static final int COL_BG = 0xFF0E1014;
    private static final int COL_SURFACE = 0xFF16191F;
    private static final int COL_INPUT = 0xFF242932;
    private static final int COL_TEXT = 0xFFE8EAED;
    private static final int COL_MUTED = 0xFF8A9099;
    private static final int COL_ACCENT = 0xFF2DD4A7;
    private static final int COL_STATS = 0xFF6FBF8B;

    private TextureView textureView;
    private Surface previewTextureSurface;
    private ImageView previewView;
    private TextView statusView;
    /** 右上角的实时指标：分辨率 · 帧率 · 码率 */
    private TextView statsView;
    private EditText ipEdit;
    private Spinner cameraSpinner;
    private Spinner qualitySpinner;
    private Spinner connSpinner;
    private Button connectBtn;
    private Button rotateBtn;

    private CameraManager camManager;
    private volatile CameraDevice cameraDevice;
    private volatile CameraCaptureSession session;
    private ImageReader imageReader;
    private String cameraId;
    private boolean isFront;
    private volatile int sensorOrientation = 90;
    /** 每次关闭摄像头就递增，异步回调里发现代次不匹配就丢弃，防止用已关闭的 device 建会话 */
    private volatile int cameraGeneration = 0;
    private int previewW = 1280, previewH = 720, targetFps = 30;
    private volatile int effectiveFps = 30;
    private int requestedWidth = 1280;

    private Handler bgHandler;
    private HandlerThread bgThread;
    private final ExecutorService executor = Executors.newCachedThreadPool();

    private static final class FrameItem {
        final byte[] data;
        final boolean key;

        FrameItem(byte[] data, boolean key) {
            this.data = data;
            this.key = key;
        }
    }

    private final ArrayBlockingQueue<FrameItem> sendQueue = new ArrayBlockingQueue<>(8);
    private volatile Thread senderThread;

    private WsClient ws;
    private volatile boolean streaming = false;
    /** 0=自动(USB优先), 1=USB 无损, 2=Wi-Fi 无线 */
    private volatile int connMode = 0;
    private int lastConnPos = 0;
    private volatile boolean usbAvailable = false;
    private volatile boolean activeTransportIsUsb = false;
    private volatile boolean userSelectedQuality = false;
    private boolean programmaticQualityChange = false;
    /** 屏幕相对自然方向的旋转角：0 / 90 / 180 / 270 */
    private volatile int displayDegrees = 0;
    /** 需要顺时针旋转的角度码：0/1/2/3 → 0°/90°/180°/270° */
    private volatile int rotationCode = 0;
    /** -1=跟随屏幕自动；0/1/2/3 = 手动强制 0/90/180/270 度 */
    private volatile int manualRotation = -1;
    private int lastCameraPos = 0, lastQualityPos = 0;
    private volatile int selectedCameraPos = 0;
    private volatile boolean pendingReopen = false;
    private volatile boolean cameraOpening = false;
    private volatile boolean previewDisabledForCompat = false;
    private volatile boolean activityStopped = false;
    private volatile boolean sessionHasPreview = false;
    private volatile boolean discoveryStop = false;
    private String lastAutoIp = "";
    private volatile String crashMessage = null;

    /** 预览解码节流（仅 JPEG 回退模式使用）：上一帧还没贴上屏就丢帧 */
    private volatile boolean previewBusy = false;
    private Bitmap lastPreview;
    /** 最近一次收到 JPEG 的时间，用来检测「会话配好了但就是没画面」 */
    private volatile long lastFrameAt = 0;
    private volatile int currentFps = 0;
    private long fpsWindowStart = 0;
    private int fpsFrames = 0;
    /** 真正发出去的帧率（网络侧），和采集帧率分开统计，便于判断瓶颈 */
    private volatile int sendFps = 0;
    private int sendFrames = 0;
    private long sendWindowStart = 0;
    private long sendBytesWindow = 0;
    /** 实测上行带宽（Mbps） */
    private volatile double sendMbps = 0;
    /** 自适应码率：网络吃不住就降，富裕就升回来 */
    private volatile int videoBitrate = 2_500_000;
    private int bitrateCap = 2_500_000;
    private long adaptAt = 0;
    /** 硬件 H.264 编码器；为 null 表示走 JPEG 回退路径 */
    private volatile H264Encoder h264;
    /** 设备不支持 H.264 时自动置 false，回退到逐帧 JPEG */
    private volatile boolean useH264 = true;
    /** 预览小图尺寸（H.264 模式下摄像头额外输出一路小 JPEG 给本机显示） */
    private int previewReaderW = 640, previewReaderH = 360;
    private volatile CaptureRequest.Builder reqBuilder;

    @Override
    protected void onCreate(Bundle savedInstanceState) {
        super.onCreate(savedInstanceState);
        Thread.setDefaultUncaughtExceptionHandler((t, e) -> {
            Log.e(TAG, "crash", e);
            crashMessage = e.toString();
            runOnUiThread(() -> {
                if (statusView != null) {
                    statusView.setText("崩溃：" + crashMessage);
                }
                Toast.makeText(MainActivity.this, "崩溃：" + crashMessage, Toast.LENGTH_LONG).show();
            });
        });
        bgThread = new HandlerThread("camera-bg");
        bgThread.start();
        bgHandler = new Handler(bgThread.getLooper());

        // 布局：顶部一条极简状态栏 + 占满屏幕的预览 + 底部紧凑控制区
        LinearLayout root = new LinearLayout(this);
        root.setOrientation(LinearLayout.VERTICAL);
        root.setBackgroundColor(COL_BG);

        // ---- 顶部状态条（一行，左状态右指标） ----
        LinearLayout topBar = new LinearLayout(this);
        topBar.setOrientation(LinearLayout.HORIZONTAL);
        topBar.setGravity(Gravity.CENTER_VERTICAL);
        topBar.setPadding(dp(12), dp(8), dp(12), dp(6));

        statusView = new TextView(this);
        statusView.setText("等待摄像头…");
        statusView.setTextSize(12);
        statusView.setTextColor(COL_MUTED);
        statusView.setSingleLine(true);
        statusView.setEllipsize(TextUtils.TruncateAt.END);
        topBar.addView(statusView, new LinearLayout.LayoutParams(
                0, ViewGroup.LayoutParams.WRAP_CONTENT, 1f));

        statsView = new TextView(this);
        statsView.setTextSize(12);
        statsView.setTextColor(COL_STATS);
        statsView.setSingleLine(true);
        statsView.setGravity(Gravity.END);
        topBar.addView(statsView);
        root.addView(topBar);

        // ---- 预览：占满剩余空间（H.264 用 TextureView 零拷贝 GPU 预览；JPEG 回退用 ImageView） ----
        FrameLayout previewContainer = new FrameLayout(this);
        previewContainer.setBackgroundColor(0xFF000000);
        previewContainer.setLayoutParams(new LinearLayout.LayoutParams(
                ViewGroup.LayoutParams.MATCH_PARENT, 0, 1f));

        textureView = new TextureView(this);
        textureView.setSurfaceTextureListener(new TextureView.SurfaceTextureListener() {
            @Override
            public void onSurfaceTextureAvailable(SurfaceTexture surface, int width, int height) {
                updateTextureTransform();
                bgHandler.post(() -> {
                    if (cameraDevice != null && useH264 && !previewDisabledForCompat
                            && !activityStopped && (session == null || !sessionHasPreview)) {
                        createSession();
                    }
                });
            }

            @Override
            public void onSurfaceTextureSizeChanged(SurfaceTexture surface, int width, int height) {
                updateTextureTransform();
            }

            @Override
            public boolean onSurfaceTextureDestroyed(SurfaceTexture surface) {
                if (previewTextureSurface != null) {
                    previewTextureSurface.release();
                    previewTextureSurface = null;
                }
                if (streaming && sessionHasPreview) {
                    bgHandler.post(MainActivity.this::createSession);
                }
                return true;
            }

            @Override
            public void onSurfaceTextureUpdated(SurfaceTexture surface) {
            }
        });
        previewContainer.addView(textureView, new FrameLayout.LayoutParams(
                ViewGroup.LayoutParams.MATCH_PARENT, ViewGroup.LayoutParams.MATCH_PARENT));

        previewView = new ImageView(this);
        previewView.setScaleType(ImageView.ScaleType.FIT_CENTER);
        previewView.setBackgroundColor(0xFF000000);
        previewView.setVisibility(View.GONE);
        previewContainer.addView(previewView, new FrameLayout.LayoutParams(
                ViewGroup.LayoutParams.MATCH_PARENT, ViewGroup.LayoutParams.MATCH_PARENT));
        root.addView(previewContainer);

        // ---- 底部控制区：三行，紧凑到底 ----
        LinearLayout ctrl = new LinearLayout(this);
        ctrl.setOrientation(LinearLayout.VERTICAL);
        ctrl.setPadding(dp(10), dp(8), dp(10), dp(10));
        ctrl.setBackgroundColor(COL_SURFACE);

        // 第一行：摄像头 / 清晰度 / 连接方式
        LinearLayout row1 = new LinearLayout(this);
        row1.setOrientation(LinearLayout.HORIZONTAL);
        row1.setGravity(Gravity.CENTER_VERTICAL);

        cameraSpinner = new Spinner(this);
        cameraSpinner.setAdapter(new ArrayAdapter<>(this,
                android.R.layout.simple_spinner_item, new String[]{"后置", "前置"}));
        cameraSpinner.setOnItemSelectedListener(this);
        row1.addView(spinnerBox(cameraSpinner), new LinearLayout.LayoutParams(0, dp(40), 0.85f));

        qualitySpinner = new Spinner(this);
        qualitySpinner.setAdapter(new ArrayAdapter<>(this,
                android.R.layout.simple_spinner_item, QUALITY_LABELS));
        qualitySpinner.setOnItemSelectedListener(this);
        // 先把状态对齐到默认档，再 setSelection，避免回调里误触发一次重开摄像头
        lastQualityPos = DEFAULT_QUALITY_POS;
        requestedWidth = SIZES[DEFAULT_QUALITY_POS];
        targetFps = FPS[DEFAULT_QUALITY_POS];
        videoBitrate = WIFI_BITRATES[DEFAULT_QUALITY_POS];
        bitrateCap = WIFI_BITRATES[DEFAULT_QUALITY_POS];
        qualitySpinner.setSelection(DEFAULT_QUALITY_POS);
        LinearLayout.LayoutParams qLp = new LinearLayout.LayoutParams(0, dp(40), 1.15f);
        qLp.setMarginStart(dp(6));
        row1.addView(spinnerBox(qualitySpinner), qLp);

        connSpinner = new Spinner(this);
        connSpinner.setAdapter(new ArrayAdapter<>(this,
                android.R.layout.simple_spinner_item, CONN_LABELS));
        connSpinner.setOnItemSelectedListener(this);
        lastConnPos = 0;
        connSpinner.setSelection(0);
        LinearLayout.LayoutParams connLp = new LinearLayout.LayoutParams(0, dp(40), 1.2f);
        connLp.setMarginStart(dp(6));
        row1.addView(spinnerBox(connSpinner), connLp);
        ctrl.addView(row1);

        // 第二行：电脑 IP + 推流主按钮
        LinearLayout row2 = new LinearLayout(this);
        row2.setOrientation(LinearLayout.HORIZONTAL);
        row2.setGravity(Gravity.CENTER_VERTICAL);
        LinearLayout.LayoutParams r2Lp = new LinearLayout.LayoutParams(
                ViewGroup.LayoutParams.MATCH_PARENT, ViewGroup.LayoutParams.WRAP_CONTENT);
        r2Lp.topMargin = dp(8);
        row2.setLayoutParams(r2Lp);

        ipEdit = new EditText(this);
        ipEdit.setHint("电脑 IP");
        ipEdit.setTextSize(TypedValue.COMPLEX_UNIT_SP, 15);
        ipEdit.setSingleLine(true);
        ipEdit.setInputType(InputType.TYPE_CLASS_NUMBER | InputType.TYPE_NUMBER_FLAG_DECIMAL);
        ipEdit.setKeyListener(DigitsKeyListener.getInstance("0123456789."));
        ipEdit.setTextColor(COL_TEXT);
        ipEdit.setHintTextColor(COL_MUTED);
        ipEdit.setPadding(dp(12), 0, dp(12), 0);
        ipEdit.setBackground(rounded(COL_INPUT, 0, 10));
        row2.addView(ipEdit, new LinearLayout.LayoutParams(0, dp(46), 1f));

        connectBtn = new Button(this);
        connectBtn.setText("开始推流");
        connectBtn.setOnClickListener(this);
        styleButton(connectBtn, COL_ACCENT, 0xFF06231B, 15);
        LinearLayout.LayoutParams cLp = new LinearLayout.LayoutParams(dp(112), dp(46));
        cLp.setMarginStart(dp(8));
        row2.addView(connectBtn, cLp);
        ctrl.addView(row2);

        // 第三行：旋转 / 重开，次要按钮
        LinearLayout row3 = new LinearLayout(this);
        row3.setOrientation(LinearLayout.HORIZONTAL);
        LinearLayout.LayoutParams r3Lp = new LinearLayout.LayoutParams(
                ViewGroup.LayoutParams.MATCH_PARENT, ViewGroup.LayoutParams.WRAP_CONTENT);
        r3Lp.topMargin = dp(8);
        row3.setLayoutParams(r3Lp);

        rotateBtn = new Button(this);
        rotateBtn.setText("旋转：自动");
        rotateBtn.setOnClickListener(v -> {
            manualRotation++;
            if (manualRotation > 3) manualRotation = -1;
            updateRotationCode();
            refreshOrientationText();
            updateTextureTransform();
            rotateBtn.setText(manualRotation < 0
                    ? "旋转：自动" : "旋转：" + (manualRotation * 90) + "°");
            status("旋转 " + (rotationCode * 90) + "° 已生效");
        });
        styleButton(rotateBtn, COL_INPUT, COL_MUTED, 13);
        row3.addView(rotateBtn, new LinearLayout.LayoutParams(0, dp(38), 1f));

        Button retryBtn = new Button(this);
        retryBtn.setText("重开摄像头");
        retryBtn.setOnClickListener(v -> {
            status("正在重开摄像头…");
            restartCamera();
        });
        styleButton(retryBtn, COL_INPUT, COL_MUTED, 13);
        LinearLayout.LayoutParams retryLp = new LinearLayout.LayoutParams(0, dp(38), 1f);
        retryLp.setMarginStart(dp(8));
        row3.addView(retryBtn, retryLp);
        ctrl.addView(row3);

        root.addView(ctrl);

        setContentView(root);

        updateDisplayRotation();
        startDiscovery();
        startUsbProbe();
        ensureCameraPermission();
    }

    private int dp(int v) {
        return Math.round(v * getResources().getDisplayMetrics().density);
    }

    /** 圆角纯色背景。用代码画，省掉一套 drawable 资源。 */
    private GradientDrawable rounded(int fill, int strokeColor, int radiusDp) {
        GradientDrawable d = new GradientDrawable();
        d.setShape(GradientDrawable.RECTANGLE);
        d.setColor(fill);
        d.setCornerRadius(dp(radiusDp));
        if (strokeColor != 0) d.setStroke(dp(1), strokeColor);
        return d;
    }

    /** 扁平化按钮：去掉系统默认的阴影和全大写，换成圆角纯色。 */
    private void styleButton(Button b, int fill, int textColor, int textSp) {
        b.setAllCaps(false);
        b.setTextColor(textColor);
        b.setTextSize(TypedValue.COMPLEX_UNIT_SP, textSp);
        b.setBackground(rounded(fill, 0, 10));
        b.setPadding(0, 0, 0, 0);
        b.setMinWidth(0);
        b.setMinHeight(0);
        b.setElevation(0);
        b.setStateListAnimator(null);
    }

    /**
     * 给 Spinner 套一个圆角盒子。
     *
     * <p>不能直接 {@code spinner.setBackground(...)}：系统 Spinner 的背景九宫格里
     * 带着下拉箭头，一换就把箭头抹掉了，用户根本看不出这东西能点。所以背景交给外层
     * 容器，箭头自己画一个 ▾，并且让容器和箭头都能触发下拉。
     */
    private LinearLayout spinnerBox(Spinner sp) {
        LinearLayout box = new LinearLayout(this);
        box.setOrientation(LinearLayout.HORIZONTAL);
        box.setGravity(Gravity.CENTER_VERTICAL);
        box.setBackground(rounded(COL_INPUT, 0, 10));

        sp.setBackground(null);
        sp.setPadding(dp(12), 0, 0, 0);
        box.addView(sp, new LinearLayout.LayoutParams(
                0, ViewGroup.LayoutParams.MATCH_PARENT, 1f));

        TextView arrow = new TextView(this);
        arrow.setText("\u25BE");
        arrow.setTextColor(COL_MUTED);
        arrow.setTextSize(TypedValue.COMPLEX_UNIT_SP, 11);
        arrow.setPadding(dp(4), 0, dp(10), 0);
        arrow.setOnClickListener(v -> sp.performClick());
        box.addView(arrow);

        box.setOnClickListener(v -> sp.performClick());
        return box;
    }

    /**
     * 状态栏只有一行，多行文本会直接被截掉。所以：第一行进状态栏，
     * 后面的详细排查步骤改用 Toast 显示，信息不丢，界面也不乱。
     */
    private void status(String s) {
        final String[] lines = s.split("\n", 2);
        runOnUiThread(() -> {
            if (statusView != null) statusView.setText(lines[0]);
            if (lines.length > 1) {
                Toast.makeText(this, lines[1], Toast.LENGTH_LONG).show();
            }
        });
    }

    /** 读取当前屏幕旋转角（0/90/180/270），这是最稳的方向来源。 */
    @SuppressWarnings("deprecation")
    private void updateDisplayRotation() {
        int r = 0;
        try {
            r = getWindowManager().getDefaultDisplay().getRotation();
        } catch (Throwable t) {
            Log.d(TAG, "display rotation: " + t.getMessage());
        }
        displayDegrees = (r & 3) * 90;
    }

    /** Activity 声明了 configChanges，旋转屏幕不会重建，只会回调这里。 */
    @Override
    public void onConfigurationChanged(Configuration newConfig) {
        super.onConfigurationChanged(newConfig);
        updateDisplayRotation();
        updateRotationCode();
        refreshOrientationText();
        updateTextureTransform();
        status("屏幕旋转 " + displayDegrees + "°，画面旋转 " + (rotationCode * 90) + "°");
    }

    /** 按屏幕方向与手动旋转，把 TextureView 默认拉伸画面还原为 FIT_CENTER 居中显示。 */
    private void updateTextureTransform() {
        if (textureView == null || !textureView.isAvailable()) return;
        int vw = textureView.getWidth();
        int vh = textureView.getHeight();
        if (vw <= 0 || vh <= 0 || previewReaderW <= 0 || previewReaderH <= 0) return;

        boolean sensorSwapped = (sensorOrientation == 90 || sensorOrientation == 270);
        float natW = sensorSwapped ? previewReaderH : previewReaderW;
        float natH = sensorSwapped ? previewReaderW : previewReaderH;

        int autoRot = ((sensorOrientation - displayDegrees + 360) % 360) / 90;
        int manualDeltaDeg = manualRotation >= 0
                ? ((manualRotation - autoRot + 4) % 4) * 90
                : 0;
        int viewRotDeg = ((-displayDegrees + manualDeltaDeg) % 360 + 360) % 360;

        boolean rotated = (viewRotDeg % 180) != 0;
        float dispW = rotated ? natH : natW;
        float dispH = rotated ? natW : natH;
        float fitScale = Math.min(vw / dispW, vh / dispH);

        float cx = vw / 2f;
        float cy = vh / 2f;
        Matrix m = new Matrix();
        m.setScale(natW / vw, natH / vh, cx, cy);
        if (viewRotDeg != 0) m.postRotate(viewRotDeg, cx, cy);
        m.postScale(fitScale, fitScale, cx, cy);
        textureView.setTransform(m);
    }

    /**
     * 右上角只放一行紧凑指标，不放「方向：竖屏 · 旋转 270°」这种冗余文字——
     * 预览已经占满屏幕，横竖一眼就看出来了，写出来反而碍眼。
     */
    private void refreshOrientationText() {
        final boolean portrait = (rotationCode % 2) == 1;
        final int ow = portrait ? previewH : previewW;
        final int oh = portrait ? previewW : previewH;
        final int snd = sendFps;
        final double mbps = sendMbps;
        final boolean live = streaming;
        final String text = live
                ? String.format(Locale.US, "%d×%d · %d fps · %.1f Mbps", ow, oh, snd, mbps)
                : String.format(Locale.US, "%d×%d", ow, oh);
        runOnUiThread(() -> {
            if (statsView != null) statsView.setText(text);
        });
    }

    private boolean isUsbTarget() {
        if (streaming) return activeTransportIsUsb;
        return connMode == 1 || (connMode == 0 && usbAvailable);
    }

    private int currentQualityBitrateCap() {
        return (isUsbTarget() ? USB_BITRATES : WIFI_BITRATES)[lastQualityPos];
    }

    private void updateIpHint() {
        runOnUiThread(() -> {
            if (ipEdit == null) return;
            if (connMode == 1 || (connMode == 0 && usbAvailable)) {
                ipEdit.setHint("USB 有线直连 (127.0.0.1)");
            } else {
                ipEdit.setHint("电脑 IP");
            }
        });
    }

    private static boolean probeLocalUsbTunnel() {
        Socket s = null;
        try {
            s = new Socket();
            s.connect(new InetSocketAddress("127.0.0.1", 8080), 300);
            s.setSoTimeout(350);
            OutputStream os = s.getOutputStream();
            os.write(("GET /status HTTP/1.0\r\nHost: 127.0.0.1\r\n\r\n")
                    .getBytes(StandardCharsets.US_ASCII));
            os.flush();
            InputStream is = s.getInputStream();
            byte[] buf = new byte[512];
            int n = is.read(buf);
            if (n > 0) {
                String resp = new String(buf, 0, n, StandardCharsets.UTF_8);
                return resp.contains("\"running\"");
            }
        } catch (Exception ignored) {
        } finally {
            if (s != null) {
                try {
                    s.close();
                } catch (Exception ignored) {
                }
            }
        }
        return false;
    }

    private void startUsbProbe() {
        executor.execute(() -> {
            while (!discoveryStop) {
                if (!streaming) {
                    boolean found = probeLocalUsbTunnel();
                    if (found != usbAvailable) {
                        usbAvailable = found;
                        updateIpHint();
                        runOnUiThread(() -> {
                            if (found) {
                                if (!userSelectedQuality && lastQualityPos == DEFAULT_QUALITY_POS
                                        && connMode != 2 && qualitySpinner != null) {
                                    programmaticQualityChange = true;
                                    qualitySpinner.setSelection(1); // 自动切到 1080p 超清
                                } else {
                                    bitrateCap = currentQualityBitrateCap();
                                    videoBitrate = bitrateCap;
                                }
                                status("USB 无损通道已就绪（点击开始推流即可直连）");
                            } else if (connMode == 0) {
                                bitrateCap = currentQualityBitrateCap();
                                videoBitrate = bitrateCap;
                            }
                        });
                    }
                }
                try {
                    Thread.sleep(2000);
                } catch (InterruptedException ignored) {
                    break;
                }
            }
        });
    }

    private void startDiscovery() {
        executor.execute(() -> {
            DatagramSocket sock = null;
            try {
                sock = new DatagramSocket(9999);
                sock.setBroadcast(true);
                byte[] buf = new byte[256];
                while (!discoveryStop) {
                    DatagramPacket pkt = new DatagramPacket(buf, buf.length);
                    sock.receive(pkt);
                    String msg = new String(pkt.getData(), 0, pkt.getLength());
                    if (msg.startsWith("PHONECAM:")) {
                        String[] parts = msg.split(":");
                        if (parts.length >= 3) {
                            final String ip = parts[1];
                            runOnUiThread(() -> {
                                String cur = ipEdit.getText().toString().trim();
                                // 空或仍是上次自动填的值时才更新，避免覆盖用户手输的 IP
                                if (cur.isEmpty() || cur.equals(lastAutoIp)) {
                                    ipEdit.setText(ip);
                                    lastAutoIp = ip;
                                }
                            });
                        }
                    }
                }
            } catch (Exception e) {
                Log.d(TAG, "discovery: " + e.getMessage());
            } finally {
                if (sock != null) sock.close();
            }
        });
    }

    private void ensureCameraPermission() {
        boolean hasCam = checkSelfPermission(Manifest.permission.CAMERA)
                == PackageManager.PERMISSION_GRANTED;
        if (!hasCam) {
            if (Build.VERSION.SDK_INT >= 33
                    && checkSelfPermission("android.permission.POST_NOTIFICATIONS")
                    != PackageManager.PERMISSION_GRANTED) {
                requestPermissions(new String[]{
                        Manifest.permission.CAMERA, "android.permission.POST_NOTIFICATIONS"
                }, 1);
            } else {
                requestPermissions(new String[]{Manifest.permission.CAMERA}, 1);
            }
        } else {
            if (Build.VERSION.SDK_INT >= 33
                    && checkSelfPermission("android.permission.POST_NOTIFICATIONS")
                    != PackageManager.PERMISSION_GRANTED) {
                requestPermissions(new String[]{"android.permission.POST_NOTIFICATIONS"}, 2);
            }
            openCamera();
        }
    }

    @Override
    protected void onStart() {
        super.onStart();
        activityStopped = false;
        if (cameraDevice != null) {
            if (useH264 && !previewDisabledForCompat && !sessionHasPreview
                    && textureView != null && textureView.isAvailable()) {
                bgHandler.post(this::createSession);
            }
        } else if (checkSelfPermission(Manifest.permission.CAMERA)
                == PackageManager.PERMISSION_GRANTED) {
            openCamera();
        }
    }

    @Override
    protected void onStop() {
        super.onStop();
        activityStopped = true;
        if (streaming) {
            if (sessionHasPreview) {
                bgHandler.post(this::createSession);
            }
        } else {
            closeCamera();
        }
    }

    @Override
    public void onRequestPermissionsResult(int req, String[] perms, int[] grant) {
        super.onRequestPermissionsResult(req, perms, grant);
        if (req == 2) return;
        if (req == 1 && grant.length > 0 && grant[0] == PackageManager.PERMISSION_GRANTED) {
            openCamera();
        } else {
            status("需要摄像头权限才能推流");
        }
    }

    @Override
    public void onItemSelected(AdapterView<?> parent, View view, int pos, long id) {
        // 初始布局时 Spinner 会回调一次，忽略掉，避免和 onCreate 里那次 openCamera 抢
        if (parent == cameraSpinner) {
            if (pos == lastCameraPos) return;
            lastCameraPos = pos;
            selectedCameraPos = pos;
            previewDisabledForCompat = false;
        } else if (parent == connSpinner) {
            if (pos == lastConnPos) return;
            lastConnPos = pos;
            connMode = pos;
            bitrateCap = currentQualityBitrateCap();
            videoBitrate = bitrateCap;
            updateIpHint();
            if (!streaming) {
                H264Encoder enc = h264;
                if (enc != null) enc.setBitrate(bitrateCap);
                status(pos == 1 ? "已选 USB 无损模式（" + (bitrateCap / 1_000_000) + " Mbps）"
                        : pos == 2 ? "已选 Wi-Fi 无线模式"
                        : "已选自动识别（USB 优先）");
            }
            return;
        } else {
            if (pos == lastQualityPos) {
                programmaticQualityChange = false;
                return;
            }
            if (!programmaticQualityChange) {
                userSelectedQuality = true;
            }
            programmaticQualityChange = false;
            lastQualityPos = pos;
            requestedWidth = SIZES[pos];
            targetFps = FPS[pos];
            bitrateCap = currentQualityBitrateCap();
            videoBitrate = bitrateCap;
            previewDisabledForCompat = false;
        }
        restartCamera();
    }

    private void restartCamera() {
        pendingReopen = true;
        // 换摄像头/换档位后重新开始自适应，避免带着上一档的低码率
        videoBitrate = bitrateCap;
        adaptAt = 0;
        reqBuilder = null;
        closeCamera();
        // 给系统一点时间彻底释放摄像头，再重开
        bgHandler.postDelayed(this::maybeReopen, 350);
    }

    private void maybeReopen() {
        if (!pendingReopen) return;
        if (cameraDevice != null) return; // 还在关闭过程中
        pendingReopen = false;
        openCamera();
    }

    @Override
    public void onNothingSelected(AdapterView<?> parent) {
    }

    private void openCamera() {
        if (cameraDevice != null || cameraOpening) return; // 已打开或正在打开就不再重复
        final int myGen = cameraGeneration; // 记录本次打开请求的代次
        try {
            camManager = (CameraManager) getSystemService(Context.CAMERA_SERVICE);
            String[] ids = camManager.getCameraIdList();
            if (ids == null || ids.length == 0) {
                status("未检测到可用摄像头（请检查相机权限或系统隐私开关）");
                return;
            }
            int wanted = selectedCameraPos == 0
                    ? CameraCharacteristics.LENS_FACING_BACK
                    : CameraCharacteristics.LENS_FACING_FRONT;
            String chosenId = null;
            String fallbackFacingId = null;
            for (String id : ids) {
                CameraCharacteristics c = camManager.getCameraCharacteristics(id);
                Integer facing = c.get(CameraCharacteristics.LENS_FACING);
                if (facing != null && facing == wanted) {
                    if (fallbackFacingId == null) fallbackFacingId = id;
                    if (isBackwardCompatible(c)) {
                        chosenId = id;
                        break;
                    }
                }
            }
            if (chosenId == null) chosenId = fallbackFacingId;
            if (chosenId == null) {
                chosenId = ids[0];
                CameraCharacteristics c = camManager.getCameraCharacteristics(chosenId);
                Integer facing = c.get(CameraCharacteristics.LENS_FACING);
                isFront = facing != null && facing == CameraCharacteristics.LENS_FACING_FRONT;
            } else {
                isFront = wanted == CameraCharacteristics.LENS_FACING_FRONT;
            }
            cameraId = chosenId;
            applyCaptureSize();
            updateRotationCode();
            refreshOrientationText();
            cameraOpening = true;
            camManager.openCamera(cameraId, new CameraDevice.StateCallback() {
                @Override
                public void onOpened(CameraDevice device) {
                    cameraOpening = false;
                    // 代次变了说明期间被关闭/重开过，直接关掉这个过期 device
                    if (myGen != cameraGeneration || cameraDevice != null) {
                        device.close();
                        return;
                    }
                    cameraDevice = device;
                    createSession();
                }

                @Override
                public void onDisconnected(CameraDevice device) {
                    cameraOpening = false;
                    device.close();
                    if (cameraDevice == device) cameraDevice = null;
                }

                @Override
                public void onClosed(CameraDevice device) {
                    cameraOpening = false;
                    // 设备真正关闭后再执行挂起的重开，避免 CAMERA_IN_USE
                    if (cameraDevice == device) cameraDevice = null;
                    bgHandler.postDelayed(MainActivity.this::maybeReopen, 120);
                }

                @Override
                public void onError(CameraDevice device, int error) {
                    cameraOpening = false;
                    device.close();
                    if (cameraDevice == device) cameraDevice = null;
                    if (myGen == cameraGeneration) {
                        status("摄像头打开失败：" + error + "，可尝试换低一档清晰度");
                    }
                }
            }, bgHandler);
        } catch (CameraAccessException | SecurityException e) {
            cameraOpening = false;
            status("摄像头异常：" + e.getMessage());
        }
    }

    private static boolean isBackwardCompatible(CameraCharacteristics c) {
        int[] caps = c.get(CameraCharacteristics.REQUEST_AVAILABLE_CAPABILITIES);
        if (caps == null) return true;
        for (int cap : caps) {
            if (cap == CameraCharacteristics.REQUEST_AVAILABLE_CAPABILITIES_BACKWARD_COMPATIBLE) {
                return true;
            }
        }
        return false;
    }

    /** 选择摄像头支持的采集尺寸（H.264 模式优先从 MediaCodec 输出表选，避免与编码器不匹配）。 */
    private void applyCaptureSize() {
        int target = requestedWidth;
        previewW = target;
        previewH = Math.round(target * 9f / 16f);
        try {
            CameraCharacteristics c = camManager.getCameraCharacteristics(cameraId);
            StreamConfigurationMap map = c.get(CameraCharacteristics.SCALER_STREAM_CONFIGURATION_MAP);
            if (map == null) return;

            Size[] mainSizes = useH264 ? map.getOutputSizes(MediaCodec.class) : null;
            if (mainSizes == null || mainSizes.length == 0) {
                mainSizes = useH264 ? map.getOutputSizes(SurfaceTexture.class) : null;
            }
            if (mainSizes == null || mainSizes.length == 0) {
                mainSizes = map.getOutputSizes(ImageFormat.JPEG);
            }

            Size best = pickSize(mainSizes, target, 16f / 9f);
            if (best != null) {
                previewW = best.getWidth();
                previewH = best.getHeight();
            }

            // 预览尺寸：H.264 模式下从 SurfaceTexture 尺寸表选（PRIV+PRIV 硬件零拷贝）
            float aspect = (float) previewW / previewH;
            Size[] pvSizes = useH264
                    ? map.getOutputSizes(SurfaceTexture.class)
                    : map.getOutputSizes(ImageFormat.JPEG);
            Size pv = pickSize(pvSizes, Math.min(PREVIEW_TARGET_W, previewW), aspect);
            if (pv != null) {
                previewReaderW = pv.getWidth();
                previewReaderH = pv.getHeight();
            } else {
                previewReaderW = Math.min(640, previewW);
                previewReaderH = Math.round(previewReaderW / aspect);
            }
            status("采集 " + previewW + "x" + previewH
                    + (previewDisabledForCompat ? " · 无预览兼容" : " · 预览 " + previewReaderW + "x" + previewReaderH));
        } catch (Exception e) {
            Log.d(TAG, "size: " + e.getMessage());
            previewW = 1280;
            previewH = 720;
            previewReaderW = 480;
            previewReaderH = 270;
        }
    }

    /** 从支持的尺寸表里挑一个最接近 targetW、且比例最接近 aspect 的尺寸。 */
    private static Size pickSize(Size[] sizes, int targetW, float aspect) {
        if (sizes == null || sizes.length == 0) return null;
        Size best = null;
        int bestScore = Integer.MAX_VALUE;
        for (Size s : sizes) {
            if (s.getWidth() > targetW * 6 / 5) continue;
            float ratio = (float) s.getWidth() / s.getHeight();
            int score = Math.abs(s.getWidth() - targetW)
                    + (int) (Math.abs(ratio - aspect) * 3000);
            if (score < bestScore) {
                bestScore = score;
                best = s;
            }
        }
        if (best == null) {
            // 支持的尺寸都比目标大，取最小的那个
            for (Size s : sizes) {
                if (best == null || s.getWidth() < best.getWidth()) best = s;
            }
        }
        return best;
    }

    /**
     * 计算需要顺时针旋转的角度码。
     *
     * <p>前置摄像头<b>不要</b>用网上常见的 {@code 360 - (sensor + deg)} 公式——那个公式是
     * 配合「画面左右镜像」一起用的（镜像会额外引入一次翻转，所以要用反角抵消）。
     * 我们的预览和推流都不做镜像（要镜像请在电脑端勾选），所以前置和后置一样，
     * 直接用 {@code sensorOrientation - 屏幕旋转角}。用错公式的结果就是画面上下颠倒 180°。
     */
    private void updateRotationCode() {
        if (camManager != null && cameraId != null) {
            try {
                CameraCharacteristics c = camManager.getCameraCharacteristics(cameraId);
                Integer sensorObj = c.get(CameraCharacteristics.SENSOR_ORIENTATION);
                if (sensorObj != null) sensorOrientation = sensorObj;
            } catch (Exception e) {
                Log.d(TAG, "rotation: " + e.getMessage());
            }
        }
        if (manualRotation >= 0) {
            rotationCode = manualRotation; // 手动覆盖优先
            return;
        }
        int r = (sensorOrientation - displayDegrees + 360) % 360;
        rotationCode = ((r % 360) + 360) % 360 / 90;
    }

    private Range<Integer> pickBestFpsRange(String camId, int desiredFps) {
        try {
            CameraCharacteristics cc = camManager.getCameraCharacteristics(camId);
            Range<Integer>[] ranges = cc.get(
                    CameraCharacteristics.CONTROL_AE_AVAILABLE_TARGET_FPS_RANGES);
            if (ranges == null) return null;
            Range<Integer> bestRange = null;
            int best = Integer.MAX_VALUE;
            for (Range<Integer> r : ranges) {
                int score = Math.abs(r.getUpper() - desiredFps) * 1000 - r.getLower();
                if (score < best) {
                    best = score;
                    bestRange = r;
                }
            }
            return bestRange;
        } catch (Exception ignored) {
            return null;
        }
    }

    private void createSession() {
        final int myGen = cameraGeneration;
        final CameraDevice device = cameraDevice;
        if (device == null) return;
        if (useH264 && !previewDisabledForCompat && !activityStopped
                && (textureView == null || !textureView.isAvailable())) {
            return; // 等 onSurfaceTextureAvailable 就绪后自动触发
        }

        final Range<Integer> chosenFpsRange = pickBestFpsRange(cameraId, targetFps);
        effectiveFps = chosenFpsRange != null
                ? Math.min(targetFps, chosenFpsRange.getUpper())
                : Math.min(targetFps, 30);

        // 1) 先尝试起硬件 H.264 编码器；高分辨率不支持时先降档，仍不支持再回退 JPEG
        Surface encoderSurface = null;
        if (useH264) {
            try {
                H264Encoder old = h264;
                if (old != null) old.stop();
                H264Encoder enc = new H264Encoder(
                        previewW, previewH, effectiveFps, videoBitrate, isUsbTarget());
                enc.start(this::onEncodedFrame);
                h264 = enc;
                encoderSurface = enc.getSurface();
            } catch (Throwable t) {
                Log.e(TAG, "H.264 启动失败 (" + previewW + "x" + previewH + ")", t);
                H264Encoder old = h264;
                if (old != null) old.stop();
                h264 = null;
                if (requestedWidth > 1280) {
                    requestedWidth = 1280;
                    status("当前分辨率不支持 H.264，自动降到 720p 重试");
                    restartCamera();
                    return;
                } else if (requestedWidth > 640) {
                    requestedWidth = 640;
                    status("720p 不支持 H.264，自动降到 480p 重试");
                    restartCamera();
                    return;
                }
                useH264 = false;
                status("本机不支持 H.264 硬编，已回退 JPEG（帧率会低很多）");
            }
        }
        final Surface encSurface = encoderSurface;
        final boolean h264Mode = encSurface != null;
        final boolean attachPreview = !h264Mode || (!previewDisabledForCompat && !activityStopped);

        try {
            if (session != null) {
                try {
                    session.close();
                } catch (Exception ignored) {
                }
                session = null;
            }
            if (imageReader != null) {
                imageReader.close();
                imageReader = null;
            }
            if (previewTextureSurface != null) {
                previewTextureSurface.release();
                previewTextureSurface = null;
            }
            Surface pvSurface = null;
            if (h264Mode) {
                if (attachPreview && textureView != null && textureView.isAvailable()) {
                    SurfaceTexture st = textureView.getSurfaceTexture();
                    st.setDefaultBufferSize(previewReaderW, previewReaderH);
                    previewTextureSurface = new Surface(st);
                    pvSurface = previewTextureSurface;
                    runOnUiThread(() -> {
                        previewView.setVisibility(View.GONE);
                        textureView.setVisibility(View.VISIBLE);
                        updateTextureTransform();
                    });
                }
            } else {
                // JPEG 回退模式用全尺寸 JPEG ImageReader 既推流又预览
                final ImageReader reader = ImageReader.newInstance(
                        previewW, previewH, ImageFormat.JPEG, 2);
                imageReader = reader;
                reader.setOnImageAvailableListener(r -> {
                    Image img = r.acquireLatestImage();
                    if (img == null) return;
                    if (myGen != cameraGeneration) {
                        img.close();
                        return;
                    }
                    final int rot = manualRotation >= 0 ? manualRotation : rotationCode;
                    byte[] jpeg;
                    try {
                        ByteBuffer buf = img.getPlanes()[0].getBuffer();
                        jpeg = new byte[buf.remaining()];
                        buf.get(jpeg);
                    } catch (Exception e) {
                        Log.d(TAG, "read jpeg: " + e.getMessage());
                        img.close();
                        return;
                    }
                    img.close();

                    updatePreview(jpeg, rot);
                    markFrameArrived();
                    if (streaming && ws != null && ws.isConnected()) {
                        sendJpeg(jpeg, rot);
                    }
                }, bgHandler);
                pvSurface = reader.getSurface();
                runOnUiThread(() -> {
                    textureView.setVisibility(View.GONE);
                    previewView.setVisibility(View.VISIBLE);
                });
            }

            final Surface previewSurface = pvSurface;
            sessionHasPreview = (previewSurface != null);
            java.util.List<Surface> targets = new java.util.ArrayList<>(2);
            if (h264Mode) targets.add(encSurface);
            if (previewSurface != null) targets.add(previewSurface);

            device.createCaptureSession(targets,
                    new CameraCaptureSession.StateCallback() {
                        @Override
                        public void onConfigured(CameraCaptureSession s) {
                            if (myGen != cameraGeneration) {
                                s.close();
                                return;
                            }
                            session = s;
                            try {
                                CaptureRequest.Builder b = device.createCaptureRequest(
                                        h264Mode ? CameraDevice.TEMPLATE_RECORD
                                                 : CameraDevice.TEMPLATE_PREVIEW);
                                if (h264Mode) b.addTarget(encSurface);
                                if (previewSurface != null) b.addTarget(previewSurface);
                                b.set(CaptureRequest.CONTROL_AF_MODE,
                                        CaptureRequest.CONTROL_AF_MODE_CONTINUOUS_PICTURE);
                                if (!h264Mode) {
                                    b.set(CaptureRequest.JPEG_QUALITY, (byte) 75);
                                }
                                reqBuilder = b;
                                // 优先选 upper 最接近 targetFps 且 lower 最高的帧率档（如 [30,30] / [60,60]）
                                if (chosenFpsRange != null) {
                                    b.set(CaptureRequest.CONTROL_AE_TARGET_FPS_RANGE, chosenFpsRange);
                                }
                                if (myGen != cameraGeneration) {
                                    s.close();
                                    return;
                                }
                                lastFrameAt = System.currentTimeMillis();
                                fpsWindowStart = 0;
                                fpsFrames = 0;
                                session.setRepeatingRequest(b.build(), null, bgHandler);
                                if (streaming && h264Mode) {
                                    H264Encoder curEnc = h264;
                                    if (curEnc != null) curEnc.requestKeyFrame();
                                }
                                status(h264Mode
                                        ? "就绪（H.264 " + previewW + "x" + previewH
                                          + "@" + effectiveFps + "），等待推流"
                                        : "就绪（JPEG 回退），等待推流");
                                // 看门狗：3 秒内一帧都没来，自动降档或切无预览兼容模式
                                bgHandler.postDelayed(() -> {
                                    if (myGen != cameraGeneration) return;
                                    if (System.currentTimeMillis() - lastFrameAt < 2500) return;
                                    fallbackSession(h264Mode, "3 秒无画面");
                                }, 3000);
                            } catch (Exception e) {
                                status("预览失败：" + e.getMessage());
                            }
                        }

                        @Override
                        public void onConfigureFailed(CameraCaptureSession s) {
                            s.close();
                            if (myGen != cameraGeneration) return;
                            fallbackSession(h264Mode, "会话配置失败");
                        }
                    }, bgHandler);
        } catch (CameraAccessException e) {
            status("会话异常：" + e.getMessage());
        }
    }

    private void fallbackSession(boolean h264Mode, String reason) {
        if (requestedWidth > 1280) {
            requestedWidth = 1280;
            status(reason + "，自动降到 720p 重试");
            restartCamera();
        } else if (h264Mode && !previewDisabledForCompat) {
            previewDisabledForCompat = true;
            status(reason + "，切换无本地预览兼容模式重试");
            restartCamera();
        } else if (requestedWidth > 960) {
            requestedWidth = 960;
            status(reason + "，自动降到 540p 重试");
            restartCamera();
        } else if (requestedWidth > 640) {
            requestedWidth = 640;
            status(reason + "，自动降到 480p 重试");
            restartCamera();
        } else {
            status("摄像头输出异常（" + reason + "），请点「重开摄像头」或换前置/后置");
        }
    }

    /** 统计采集/编码帧率。 */
    private void markFrameArrived() {
        lastFrameAt = System.currentTimeMillis();
        fpsFrames++;
        if (fpsWindowStart == 0) fpsWindowStart = lastFrameAt;
        if (lastFrameAt - fpsWindowStart >= 1000) {
            currentFps = (int) (fpsFrames * 1000L / (lastFrameAt - fpsWindowStart));
            fpsFrames = 0;
            fpsWindowStart = lastFrameAt;
            refreshOrientationText();
        }
    }

    /** H.264 编码器回调（drain 线程）。 */
    private void onEncodedFrame(byte[] data, boolean keyframe) {
        markFrameArrived();
        if (!streaming) return;
        sendEncoded(data, keyframe);
    }

    /** 解码 JPEG → 顺时针旋转 → 贴到 ImageView。跑在 bgHandler 线程上（仅 JPEG 回退模式使用）。 */
    private void updatePreview(byte[] jpeg, int rot) {
        if (previewBusy) return; // 上一帧还没上屏，直接丢帧
        previewBusy = true;
        Bitmap decoded = null;
        try {
            BitmapFactory.Options o = new BitmapFactory.Options();
            o.inPreferredConfig = Bitmap.Config.RGB_565;
            // 预览不需要全分辨率，降采样解码快很多
            int readerW = useH264 ? previewReaderW : previewW;
            o.inSampleSize = readerW >= 1600 ? 2 : 1;
            decoded = BitmapFactory.decodeByteArray(jpeg, 0, jpeg.length, o);
            if (decoded == null) {
                previewBusy = false;
                return;
            }
            Bitmap shown;
            if (rot == 0) {
                shown = decoded;
            } else {
                Matrix m = new Matrix();
                m.setRotate(rot * 90f); // 正数 = 顺时针，和电脑端 cv2.ROTATE_90_CLOCKWISE 一致
                shown = Bitmap.createBitmap(decoded, 0, 0,
                        decoded.getWidth(), decoded.getHeight(), m, true);
            }
            final Bitmap toShow = shown;
            runOnUiThread(() -> {
                // 不主动 recycle 旧图：硬件加速下 RenderThread 可能还在用，
                // recycle 会偶发 "trying to use a recycled bitmap" 崩溃，交给 GC 更安全
                previewView.setImageBitmap(toShow);
                lastPreview = toShow;
                previewBusy = false;
            });
        } catch (Throwable t) {
            previewBusy = false;
            Log.d(TAG, "preview: " + t.getMessage());
        }
    }

    /** 组帧：'P' + version + rot + facing + uint32 长度 + 负载。version 1=JPEG，2=H.264。 */
    private byte[] buildFrame(int version, int rot, byte[] payload) {
        final byte[] frame = new byte[8 + payload.length];
        frame[0] = 'P';
        frame[1] = (byte) version;
        frame[2] = (byte) (rot & 3);
        frame[3] = (byte) (isFront ? 1 : 0);
        frame[4] = (byte) (payload.length >>> 24);
        frame[5] = (byte) (payload.length >>> 16);
        frame[6] = (byte) (payload.length >>> 8);
        frame[7] = (byte) payload.length;
        System.arraycopy(payload, 0, frame, 8, payload.length);
        return frame;
    }

    /** H.264 码流（Annex-B），version=2 */
    private void sendEncoded(byte[] data, boolean keyframe) {
        final int rot = manualRotation >= 0 ? manualRotation : rotationCode;
        final byte[] frame = buildFrame(2, rot, data);
        if (!sendQueue.offer(new FrameItem(frame, keyframe))) {
            // 队列满说明链路拥塞：丢弃滞后帧；若当前不是关键帧则请求关键帧防花屏
            sendQueue.clear();
            if (keyframe) {
                sendQueue.offer(new FrameItem(frame, true));
            } else {
                H264Encoder enc = h264;
                if (enc != null) enc.requestKeyFrame();
            }
        }
    }

    /** 推流前的参数集握手帧，放入同一发送队列保证严格先于首帧到达。 */
    private void sendConfig(byte[] cfg) {
        final int rot = manualRotation >= 0 ? manualRotation : rotationCode;
        final byte[] frame = buildFrame(2, rot, cfg);
        sendQueue.offer(new FrameItem(frame, true));
    }

    /** JPEG 帧，version=1（回退路径 / 网页版兼容） */
    private void sendJpeg(byte[] jpeg, int rot) {
        final byte[] frame = buildFrame(1, rot, jpeg);
        if (!sendQueue.offer(new FrameItem(frame, true))) {
            sendQueue.poll();
            sendQueue.offer(new FrameItem(frame, true));
        }
    }

    private void startSenderLoop() {
        Thread prev = senderThread;
        if (prev != null) prev.interrupt();
        Thread t = new Thread(() -> {
            while (streaming) {
                FrameItem item;
                try {
                    item = sendQueue.poll(200, TimeUnit.MILLISECONDS);
                } catch (InterruptedException e) {
                    break;
                }
                if (item == null) continue;
                try {
                    WsClient client = ws;
                    if (client != null && client.isConnected()) {
                        client.sendBinary(item.data);
                    }
                    sendFrames++;
                    sendBytesWindow += item.data.length;
                    long now = System.currentTimeMillis();
                    if (sendWindowStart == 0) sendWindowStart = now;
                    if (now - sendWindowStart >= 1000) {
                        long dt = now - sendWindowStart;
                        sendFps = (int) (sendFrames * 1000L / dt);
                        sendMbps = sendBytesWindow * 8000.0 / dt / 1e6;
                        sendFrames = 0;
                        sendBytesWindow = 0;
                        sendWindowStart = now;
                        adaptBitrate();
                        refreshOrientationText();
                    }
                } catch (Exception e) {
                    Log.d(TAG, "send: " + e.getMessage());
                }
            }
        }, "ws-sender");
        t.setDaemon(true);
        senderThread = t;
        t.start();
    }

    /**
     * 自适应码率。USB 模式下保底不低于 8 Mbps，Wi-Fi 模式下按带宽自动降档保流畅。
     */
    private void adaptBitrate() {
        H264Encoder enc = h264;
        if (!streaming || enc == null) return;
        long now = System.currentTimeMillis();
        if (adaptAt == 0) {
            adaptAt = now;
            return;
        }
        if (now - adaptAt < 2500) return; // 至少观察 2.5 秒，避免抖动
        adaptAt = now;

        int cap = currentFps;
        int snd = sendFps;
        if (cap < 5) return; // 采集本身就不稳，别乱调

        int minBr = activeTransportIsUsb
                ? Math.max(8_000_000, bitrateCap / 2)
                : Math.max(400_000, bitrateCap / 8);
        int br = enc.getBitrate();
        if (snd * 5 < cap * 4 && br > minBr) {
            br = Math.max(minBr, br * 3 / 4);      // 发送不到采集的 80%，降 25%
        } else if (snd * 10 >= cap * 9 && br < bitrateCap) {
            br = Math.min(bitrateCap, br * 11 / 10); // 跟得上，慢慢升回来
        }
        if (br != enc.getBitrate()) {
            enc.setBitrate(br);
            videoBitrate = br;
        }
    }

    @Override
    public void onClick(View v) {
        if (streaming) {
            stopStream();
        } else {
            final int mode = connMode;
            final boolean useUsb = (mode == 1) || (mode == 0 && usbAvailable);
            final String ip = ipEdit.getText().toString().trim();
            if (!useUsb && ip.isEmpty()) {
                Toast.makeText(this, "请填写电脑 IP，或用 USB 数据线连接", Toast.LENGTH_SHORT).show();
                return;
            }
            final String targetHost = useUsb ? "127.0.0.1" : ip;
            final String wsPath = "/ws/phone?transport="
                    + (useUsb ? "usb&profile=lossless" : "wifi&profile=standard")
                    + "&fps=" + effectiveFps;
            final int desiredBr = (useUsb ? USB_BITRATES : WIFI_BITRATES)[lastQualityPos];

            connectBtn.setEnabled(false);
            status(useUsb ? "正在建立 USB 无损直连…" : "正在连接 " + targetHost + " …");
            executor.execute(() -> {
                try {
                    WsClient client = new WsClient();
                    client.connect(targetHost, 8080, wsPath, 4000);
                    ws = client;
                    activeTransportIsUsb = useUsb;
                    bitrateCap = desiredBr;
                    videoBitrate = desiredBr;
                    sendQueue.clear();
                    H264Encoder enc = h264;
                    if (enc != null) {
                        enc.setBitrate(desiredBr);
                        byte[] cfg = enc.getConfig();
                        if (cfg != null && cfg.length > 0) {
                            Log.d(TAG, "推流前先发送 SPS/PPS " + cfg.length + " 字节");
                            sendConfig(cfg);
                        } else {
                            Log.w(TAG, "没有拿到 SPS/PPS，电脑端可能无法解码");
                        }
                    }
                    streaming = true;
                    StreamService.start(MainActivity.this);
                    if (enc != null) enc.requestKeyFrame();
                    startSenderLoop();
                    runOnUiThread(() -> {
                        connectBtn.setText("停止推流");
                        connectBtn.setEnabled(true);
                    });
                    refreshOrientationText();
                    status((useUsb ? "USB 无损推流中" : "Wi-Fi 推流中") + " → " + targetHost + ":8080");
                } catch (Exception e) {
                    final String raw = e.getMessage() == null ? "" : e.getMessage();
                    final boolean unreachable = raw.contains("failed to connect")
                            || raw.contains("ECONNREFUSED") || raw.contains("ETIMEDOUT")
                            || raw.contains("Connection refused");
                    runOnUiThread(() -> {
                        connectBtn.setEnabled(true);
                        if (useUsb) {
                            Toast.makeText(MainActivity.this,
                                    "未检测到 USB 隧道，请确认开启 USB 调试且电脑端已启动",
                                    Toast.LENGTH_LONG).show();
                            status("USB 连接失败：请插好数据线、开启「USB 调试」并运行电脑端\n原始错误：" + raw);
                        } else if (unreachable) {
                            Toast.makeText(MainActivity.this,
                                    "连不上电脑，请检查电脑端程序是否在运行", Toast.LENGTH_LONG).show();
                            status("连接失败：连不上 " + targetHost + ":8080\n"
                                    + "① 电脑上运行 start.bat（新版启动后服务自动就绪）\n"
                                    + "② 电脑防火墙允许 Python 访问网络\n"
                                    + "③ 手机和电脑在同一 Wi-Fi，且没开 VPN/访客网络隔离\n"
                                    + "原始错误：" + raw);
                        } else {
                            Toast.makeText(MainActivity.this, "连接失败：" + raw, Toast.LENGTH_LONG).show();
                            status("连接失败：" + raw);
                        }
                    });
                }
            });
        }
    }

    private void stopStream() {
        streaming = false;
        activeTransportIsUsb = false;
        StreamService.stop(this);
        Thread st = senderThread;
        senderThread = null;
        if (st != null) st.interrupt();
        sendQueue.clear();
        sendFps = 0;
        sendFrames = 0;
        sendBytesWindow = 0;
        sendWindowStart = 0;
        sendMbps = 0;
        adaptAt = 0;
        bitrateCap = currentQualityBitrateCap();
        videoBitrate = bitrateCap;
        H264Encoder enc = h264;
        if (enc != null) enc.setBitrate(bitrateCap);
        if (ws != null) ws.close();
        ws = null;
        connectBtn.setText("开始推流");
        refreshOrientationText();
        status("已停止推流");
    }

    private void closeCamera() {
        cameraGeneration++; // 让所有进行中的异步回调失效
        cameraOpening = false;
        sessionHasPreview = false;
        boolean hadDevice = cameraDevice != null;
        // 先停编码器再关 session，否则 drain 线程可能拿到已释放的 Surface
        H264Encoder enc = h264;
        h264 = null;
        if (enc != null) enc.stop();
        try {
            if (session != null) {
                session.close();
                session = null;
            }
            if (imageReader != null) {
                imageReader.close();
                imageReader = null;
            }
            if (previewTextureSurface != null) {
                previewTextureSurface.release();
                previewTextureSurface = null;
            }
            if (cameraDevice != null) {
                cameraDevice.close();
                cameraDevice = null;
            }
        } catch (Exception ignored) {
        }
        if (!hadDevice) {
            // 本来就没开，不会有 onClosed 回调，直接安排重开
            bgHandler.postDelayed(this::maybeReopen, 120);
        }
    }

    @Override
    protected void onDestroy() {
        discoveryStop = true;
        stopStream();
        closeCamera();
        bgThread.quitSafely();
        executor.shutdownNow();
        super.onDestroy();
    }
}

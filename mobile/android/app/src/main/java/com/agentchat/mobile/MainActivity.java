package com.agentchat.mobile;

import android.Manifest;
import android.annotation.SuppressLint;
import android.content.ContentResolver;
import android.content.ContentValues;
import android.content.Context;
import android.content.Intent;
import android.content.pm.PackageManager;
import android.content.res.Configuration;
import android.database.Cursor;
import android.graphics.Color;
import android.net.Uri;
import android.os.Build;
import android.os.Bundle;
import android.os.Environment;
import android.os.PowerManager;
import android.provider.MediaStore;
import android.provider.OpenableColumns;
import android.provider.Settings;
import android.view.View;
import android.webkit.WebSettings;
import android.webkit.WebView;
import android.widget.Toast;

import androidx.activity.OnBackPressedCallback;
import androidx.activity.result.ActivityResultLauncher;
import androidx.activity.result.contract.ActivityResultContracts;
import androidx.core.app.ActivityCompat;
import androidx.core.content.ContextCompat;
import androidx.core.graphics.Insets;
import androidx.core.view.ViewCompat;
import androidx.core.view.WindowCompat;
import androidx.core.view.WindowInsetsCompat;
import androidx.core.view.WindowInsetsControllerCompat;

import com.getcapacitor.BridgeActivity;
import com.journeyapps.barcodescanner.ScanContract;
import com.journeyapps.barcodescanner.ScanOptions;

import org.json.JSONArray;
import org.json.JSONObject;

import java.io.File;
import java.io.FileOutputStream;
import java.io.InputStream;
import java.io.OutputStream;
import java.util.ArrayList;
import java.util.Collections;
import java.util.List;
import java.util.Map;
import java.util.UUID;
import java.util.concurrent.ConcurrentHashMap;
import java.util.concurrent.ExecutorService;
import java.util.concurrent.Executors;
import java.util.concurrent.TimeUnit;

import okhttp3.OkHttpClient;
import okhttp3.Request;
import okhttp3.Response;
import okhttp3.ResponseBody;

public class MainActivity extends BridgeActivity {
    private static final int REQ_MEDIA_PERMS = 101;
    private static final int REQ_NOTIF_PERM = 102;
    private static final int REQ_QR_CAMERA = 103;
    private static final long MAX_SHARED_FILE_BYTES = 50L * 1024L * 1024L;

    private final ExecutorService ioExecutor = Executors.newSingleThreadExecutor();
    private final ExecutorService downloadExecutor = Executors.newFixedThreadPool(2);
    private final Map<String, File> sharedFilesMap = new ConcurrentHashMap<>();
    private final List<JSONObject> pendingShares = Collections.synchronizedList(new ArrayList<>());

    private boolean webAppReady = false;
    private String pendingRoomId = null;
    private String pendingPairingUri = null;
    private OkHttpClient downloadClient;

    private ActivityResultLauncher<ScanOptions> qrLauncher;

    @SuppressLint("SetJavaScriptEnabled")
    @Override
    protected void onCreate(Bundle savedInstanceState) {
        qrLauncher = registerForActivityResult(new ScanContract(), result -> {
            if (result != null && result.getContents() != null) {
                dispatchJs("onQrResult", result.getContents());
            } else {
                dispatchJs("onQrError", "cancelled");
            }
        });

        super.onCreate(savedInstanceState);
        // Handle Android 15 (targetSdk 35) forced edge-to-edge with explicit system bar + IME insets.
        WindowCompat.setDecorFitsSystemWindows(getWindow(), false);
        View contentView = findViewById(android.R.id.content);
        if (contentView != null) {
            ViewCompat.setOnApplyWindowInsetsListener(contentView, (v, insets) -> {
                Insets bars = insets.getInsets(
                    WindowInsetsCompat.Type.systemBars() | WindowInsetsCompat.Type.displayCutout()
                );
                Insets ime = insets.getInsets(WindowInsetsCompat.Type.ime());
                int bottom = Math.max(bars.bottom, ime.bottom);
                v.setPadding(bars.left, bars.top, bars.right, bottom);
                return insets;
            });
            ViewCompat.requestApplyInsets(contentView);
        }
        applySystemBarAppearance();

        downloadClient = new OkHttpClient.Builder()
            .connectTimeout(15, TimeUnit.SECONDS)
            .readTimeout(120, TimeUnit.SECONDS)
            .build();

        WebView webView = getBridge() != null ? getBridge().getWebView() : null;
        if (webView != null) {
            WebSettings settings = webView.getSettings();
            settings.setMixedContentMode(WebSettings.MIXED_CONTENT_ALWAYS_ALLOW);
            settings.setMediaPlaybackRequiresUserGesture(false);
            settings.setDomStorageEnabled(true);
            webView.addJavascriptInterface(new AgentChatBridge(this), "_AgentChatBridge");
            // Keep Capacitor's built-in BridgeWebChromeClient so onPermissionRequest
            // (RECORD_AUDIO/CAMERA), onShowFileChooser, and window.confirm/alert all work.
        }

        requestAudioAndCameraPermissionsIfNeeded();
        requestNotificationPermissionIfNeeded();

        if (SessionStore.hasCredentials(this)) {
            WsForegroundService.startService(this);
        }

        // Intercept Android 3-button / gesture Back so modals, drawers, devices, and chat
        // pop cleanly back to the previous view instead of killing/exiting the app.
        getOnBackPressedDispatcher().addCallback(this, new OnBackPressedCallback(true) {
            @Override
            public void handleOnBackPressed() {
                WebView wv = getBridge() != null ? getBridge().getWebView() : null;
                if (wv == null) {
                    moveTaskToBack(true);
                    return;
                }
                wv.evaluateJavascript(
                    "(function(){try{return Boolean(window.AgentChatClient&&window.AgentChatClient.handleBackButton&&window.AgentChatClient.handleBackButton());}catch(e){return false;}})()",
                    value -> {
                        if (!"true".equals(value)) {
                            moveTaskToBack(true);
                        }
                    }
                );
            }
        });

        handleIncomingIntent(getIntent());
    }

    @Override
    protected void onNewIntent(Intent intent) {
        super.onNewIntent(intent);
        setIntent(intent);
        handleIncomingIntent(intent);
    }

    @Override
    public void onConfigurationChanged(Configuration newConfig) {
        super.onConfigurationChanged(newConfig);
        applySystemBarAppearance();
    }

    private static final String UI_PREFS_NAME = "agentchat_ui_prefs";
    private static final String KEY_BAR_COLOR = "bar_color";
    private static final String KEY_BAR_DARK = "bar_dark";

    private void applySystemBarAppearance() {
        android.content.SharedPreferences prefs = getSharedPreferences(UI_PREFS_NAME, Context.MODE_PRIVATE);
        String customColor = prefs.getString(KEY_BAR_COLOR, null);
        int barColor;
        boolean isDark;
        if (customColor != null && customColor.matches("^#[0-9a-fA-F]{6}$")) {
            barColor = Color.parseColor(customColor);
            isDark = prefs.getBoolean(KEY_BAR_DARK, false);
        } else {
            int nightMode = getResources().getConfiguration().uiMode & Configuration.UI_MODE_NIGHT_MASK;
            isDark = nightMode == Configuration.UI_MODE_NIGHT_YES;
            barColor = isDark ? Color.parseColor("#161B23") : Color.parseColor("#FFFFFF");
        }
        applySystemBarColorsImmediate(barColor, isDark);
    }

    private void applySystemBarColorsImmediate(int barColor, boolean isDark) {
        View decor = getWindow().getDecorView();
        decor.setBackgroundColor(barColor);
        View contentView = findViewById(android.R.id.content);
        if (contentView != null) {
            contentView.setBackgroundColor(barColor);
        }
        WindowInsetsControllerCompat controller = WindowCompat.getInsetsController(getWindow(), decor);
        if (controller != null) {
            controller.setAppearanceLightStatusBars(!isDark);
            controller.setAppearanceLightNavigationBars(!isDark);
        }
    }

    public void setSystemBarAppearance(String hexColor, boolean isDark) {
        if (hexColor == null || !hexColor.matches("^#[0-9a-fA-F]{6}$")) {
            getSharedPreferences(UI_PREFS_NAME, Context.MODE_PRIVATE)
                .edit()
                .remove(KEY_BAR_COLOR)
                .remove(KEY_BAR_DARK)
                .apply();
            applySystemBarAppearance();
            return;
        }
        int parsed = Color.parseColor(hexColor);
        getSharedPreferences(UI_PREFS_NAME, Context.MODE_PRIVATE)
            .edit()
            .putString(KEY_BAR_COLOR, hexColor)
            .putBoolean(KEY_BAR_DARK, isDark)
            .apply();
        applySystemBarColorsImmediate(parsed, isDark);
    }

    @Override
    public void onResume() {
        super.onResume();
        applySystemBarAppearance();
        SessionStore.isAppInForeground = true;
        // Do NOT blindly cancel unread notifications on resume; only clear the
        // specific room notification when the user actually opens that room.
        WsForegroundService.probeHealthIfRunning(this);
    }

    @Override
    public void onPause() {
        super.onPause();
        SessionStore.isAppInForeground = false;
    }

    @Override
    public void onDestroy() {
        SessionStore.isAppInForeground = false;
        ioExecutor.shutdownNow();
        downloadExecutor.shutdownNow();
        super.onDestroy();
    }

    public void onWebAppReady() {
        webAppReady = true;
        if (pendingPairingUri != null) {
            String uri = pendingPairingUri;
            pendingPairingUri = null;
            dispatchJs("onPairingUri", uri);
        }
        if (pendingRoomId != null) {
            String rid = pendingRoomId;
            pendingRoomId = null;
            dispatchJs("onOpenRoom", rid);
        }
        if (!pendingShares.isEmpty()) {
            dispatchJs("onSharesAvailable", "");
        }
    }

    private void handleIncomingIntent(Intent intent) {
        if (intent == null) return;

        // 1. Notification tap straight into room_id
        String roomId = intent.getStringExtra(WsForegroundService.EXTRA_ROOM_ID);
        if (roomId != null && !roomId.isEmpty()) {
            intent.removeExtra(WsForegroundService.EXTRA_ROOM_ID);
            if (webAppReady) {
                dispatchJs("onOpenRoom", roomId);
            } else {
                pendingRoomId = roomId;
            }
            return;
        }

        // 2. Deep link agentchat://pair?server=...&code=...
        String action = intent.getAction();
        Uri data = intent.getData();
        if (Intent.ACTION_VIEW.equals(action) && data != null && "agentchat".equalsIgnoreCase(data.getScheme())) {
            String rawUri = data.toString();
            if (webAppReady) {
                dispatchJs("onPairingUri", rawUri);
            } else {
                pendingPairingUri = rawUri;
            }
            return;
        }

        // 3. System Share Intent (ACTION_SEND / ACTION_SEND_MULTIPLE)
        if (Intent.ACTION_SEND.equals(action)) {
            Uri stream = getStreamExtra(intent);
            if (stream != null) {
                stageSharedUrisAsync(Collections.singletonList(stream));
            }
        } else if (Intent.ACTION_SEND_MULTIPLE.equals(action)) {
            List<Uri> uris = getStreamListExtra(intent);
            if (!uris.isEmpty()) {
                stageSharedUrisAsync(uris);
            }
        }
    }

    @SuppressWarnings("deprecation")
    private Uri getStreamExtra(Intent intent) {
        if (Build.VERSION.SDK_INT >= Build.VERSION_CODES.TIRAMISU) {
            return intent.getParcelableExtra(Intent.EXTRA_STREAM, Uri.class);
        }
        return intent.getParcelableExtra(Intent.EXTRA_STREAM);
    }

    @SuppressWarnings("deprecation")
    private List<Uri> getStreamListExtra(Intent intent) {
        ArrayList<Uri> list;
        if (Build.VERSION.SDK_INT >= Build.VERSION_CODES.TIRAMISU) {
            list = intent.getParcelableArrayListExtra(Intent.EXTRA_STREAM, Uri.class);
        } else {
            list = intent.getParcelableArrayListExtra(Intent.EXTRA_STREAM);
        }
        return list != null ? list : Collections.emptyList();
    }

    private void stageSharedUrisAsync(List<Uri> uris) {
        final ContentResolver resolver = getContentResolver();
        final File inboxDir = new File(getCacheDir(), "shared_inbox");
        if (!inboxDir.exists()) {
            inboxDir.mkdirs();
        }
        ioExecutor.execute(() -> {
            int stagedCount = 0;
            for (Uri uri : uris) {
                if (uri == null) continue;
                try {
                    String displayName = queryDisplayName(resolver, uri);
                    String mimeType = resolver.getType(uri);
                    if (mimeType == null || mimeType.trim().isEmpty()) {
                        mimeType = "application/octet-stream";
                    }
                    String id = UUID.randomUUID().toString();
                    File target = new File(inboxDir, id + ".bin");
                    long total = 0;
                    try (InputStream in = resolver.openInputStream(uri);
                         FileOutputStream out = new FileOutputStream(target)) {
                        if (in == null) continue;
                        byte[] buf = new byte[16 * 1024];
                        int n;
                        while ((n = in.read(buf)) != -1) {
                            total += n;
                            if (total > MAX_SHARED_FILE_BYTES) {
                                throw new IllegalStateException("file_too_large");
                            }
                            out.write(buf, 0, n);
                        }
                    }
                    JSONObject meta = new JSONObject();
                    meta.put("id", id);
                    meta.put("name", displayName != null && !displayName.isEmpty() ? displayName : ("shared_" + System.currentTimeMillis()));
                    meta.put("mimeType", mimeType);
                    meta.put("size", total);
                    sharedFilesMap.put(id, target);
                    pendingShares.add(meta);
                    stagedCount++;
                } catch (Exception e) {
                    runOnUiThread(() -> Toast.makeText(this, "导入分享文件失败", Toast.LENGTH_SHORT).show());
                }
            }
            if (stagedCount > 0 && webAppReady) {
                dispatchJs("onSharesAvailable", "");
            }
        });
    }

    private String queryDisplayName(ContentResolver resolver, Uri uri) {
        try (Cursor cursor = resolver.query(uri, new String[]{OpenableColumns.DISPLAY_NAME}, null, null, null)) {
            if (cursor != null && cursor.moveToFirst()) {
                int idx = cursor.getColumnIndex(OpenableColumns.DISPLAY_NAME);
                if (idx >= 0) return cursor.getString(idx);
            }
        } catch (Exception ignored) {
        }
        String last = uri.getLastPathSegment();
        return last != null ? last : "shared_file";
    }

    public String consumePendingSharesJson() {
        JSONArray arr = new JSONArray();
        synchronized (pendingShares) {
            for (JSONObject item : pendingShares) {
                arr.put(item);
            }
            pendingShares.clear();
        }
        return arr.toString();
    }

    public File getSharedFileById(String id) {
        if (id == null) return null;
        return sharedFilesMap.get(id);
    }

    public void releaseSharedFile(String id) {
        if (id == null) return;
        File f = sharedFilesMap.remove(id);
        if (f != null && f.exists()) {
            f.delete();
        }
    }

    public void launchQrScanner() {
        if (ContextCompat.checkSelfPermission(this, Manifest.permission.CAMERA) != PackageManager.PERMISSION_GRANTED) {
            ActivityCompat.requestPermissions(this, new String[]{Manifest.permission.CAMERA}, REQ_QR_CAMERA);
            return;
        }
        ScanOptions options = new ScanOptions();
        options.setPrompt("对准电脑终端的 AgentChat 配对二维码");
        options.setBeepEnabled(false);
        options.setOrientationLocked(true);
        options.setDesiredBarcodeFormats(ScanOptions.QR_CODE);
        qrLauncher.launch(options);
    }

    public boolean isIgnoringBatteryOptimizations() {
        if (Build.VERSION.SDK_INT < Build.VERSION_CODES.M) return true;
        PowerManager pm = (PowerManager) getSystemService(Context.POWER_SERVICE);
        return pm != null && pm.isIgnoringBatteryOptimizations(getPackageName());
    }

    public void openBatteryOptimizationSettings() {
        if (Build.VERSION.SDK_INT < Build.VERSION_CODES.M) return;
        try {
            Intent intent = new Intent(Settings.ACTION_REQUEST_IGNORE_BATTERY_OPTIMIZATIONS);
            intent.setData(Uri.parse("package:" + getPackageName()));
            startActivity(intent);
        } catch (Exception e) {
            try {
                startActivity(new Intent(Settings.ACTION_IGNORE_BATTERY_OPTIMIZATION_SETTINGS));
            } catch (Exception ignored) {
            }
        }
    }

    public void openMessageChannelSettings() {
        try {
            Intent intent;
            if (Build.VERSION.SDK_INT >= Build.VERSION_CODES.O) {
                intent = new Intent(Settings.ACTION_CHANNEL_NOTIFICATION_SETTINGS);
                intent.putExtra(Settings.EXTRA_APP_PACKAGE, getPackageName());
                intent.putExtra(Settings.EXTRA_CHANNEL_ID, WsForegroundService.CHANNEL_MESSAGES);
            } else {
                intent = new Intent(Settings.ACTION_APP_NOTIFICATION_SETTINGS);
                intent.putExtra(Settings.EXTRA_APP_PACKAGE, getPackageName());
            }
            startActivity(intent);
        } catch (Exception e) {
            try {
                Intent fallback = new Intent(Settings.ACTION_APP_NOTIFICATION_SETTINGS);
                fallback.putExtra(Settings.EXTRA_APP_PACKAGE, getPackageName());
                startActivity(fallback);
            } catch (Exception ignored) {
            }
        }
    }

    public void requestNotificationPermissionIfNeeded() {
        if (Build.VERSION.SDK_INT >= Build.VERSION_CODES.TIRAMISU) {
            if (ContextCompat.checkSelfPermission(this, Manifest.permission.POST_NOTIFICATIONS)
                != PackageManager.PERMISSION_GRANTED) {
                ActivityCompat.requestPermissions(
                    this,
                    new String[]{Manifest.permission.POST_NOTIFICATIONS},
                    REQ_NOTIF_PERM
                );
            }
        }
    }

    private void requestAudioAndCameraPermissionsIfNeeded() {
        List<String> missing = new ArrayList<>();
        if (ContextCompat.checkSelfPermission(this, Manifest.permission.RECORD_AUDIO) != PackageManager.PERMISSION_GRANTED) {
            missing.add(Manifest.permission.RECORD_AUDIO);
        }
        if (ContextCompat.checkSelfPermission(this, Manifest.permission.CAMERA) != PackageManager.PERMISSION_GRANTED) {
            missing.add(Manifest.permission.CAMERA);
        }
        if (!missing.isEmpty()) {
            ActivityCompat.requestPermissions(this, missing.toArray(new String[0]), REQ_MEDIA_PERMS);
        }
    }

    @Override
    public void onRequestPermissionsResult(int requestCode, String[] permissions, int[] grantResults) {
        super.onRequestPermissionsResult(requestCode, permissions, grantResults);
        if (requestCode == REQ_QR_CAMERA) {
            if (grantResults.length > 0 && grantResults[0] == PackageManager.PERMISSION_GRANTED) {
                launchQrScanner();
            } else {
                dispatchJs("onQrError", "camera_permission_denied");
            }
        }
    }

    public boolean downloadFileWithBearer(String url, String filename, String token) {
        return downloadFileWithBearer("", url, filename, token);
    }

    public boolean downloadFileWithBearer(String downloadId, String url, String filename, String token) {
        final String id = downloadId != null ? downloadId.trim() : "";
        if (url == null || url.isEmpty()) {
            if (!id.isEmpty()) {
                emitDownloadEvent(id, "error", 0L, -1L, null, "", "invalid_url");
            }
            return false;
        }
        final String safeName = (filename == null || filename.trim().isEmpty())
            ? "download_" + System.currentTimeMillis()
            : filename.replaceAll("[\\\\/:*?\"<>|]", "_");

        downloadExecutor.execute(() -> {
            Uri pendingUri = null;
            File pendingFile = null;
            long loaded = 0L;
            long total = -1L;
            if (!id.isEmpty()) {
                emitDownloadEvent(id, "started", 0L, -1L, null, safeName, "");
            }
            Request.Builder rb = new Request.Builder().url(url);
            if (token != null && !token.isEmpty()) {
                rb.addHeader("Authorization", "Bearer " + token);
            }
            try (Response response = downloadClient.newCall(rb.build()).execute()) {
                if (!response.isSuccessful()) {
                    throw new IllegalStateException("HTTP " + response.code());
                }
                ResponseBody body = response.body();
                if (body == null) throw new IllegalStateException("empty_body");
                String contentType = response.header("Content-Type", "application/octet-stream");
                long cl = body.contentLength();
                total = cl > 0 ? cl : -1L;
                long lastEmitMs = 0L;
                int lastEmitPct = -1;

                if (Build.VERSION.SDK_INT >= Build.VERSION_CODES.Q) {
                    ContentValues values = new ContentValues();
                    values.put(MediaStore.Downloads.DISPLAY_NAME, safeName);
                    values.put(MediaStore.Downloads.MIME_TYPE, contentType);
                    values.put(MediaStore.Downloads.RELATIVE_PATH, Environment.DIRECTORY_DOWNLOADS + "/AgentChat");
                    values.put(MediaStore.Downloads.IS_PENDING, 1);
                    Uri uri = getContentResolver().insert(MediaStore.Downloads.EXTERNAL_CONTENT_URI, values);
                    if (uri == null) throw new IllegalStateException("mediastore_insert_failed");
                    pendingUri = uri;
                    try (InputStream in = body.byteStream();
                         OutputStream out = getContentResolver().openOutputStream(uri)) {
                        if (out == null) throw new IllegalStateException("open_output_failed");
                        byte[] buf = new byte[16 * 1024];
                        int n;
                        while ((n = in.read(buf)) != -1) {
                            out.write(buf, 0, n);
                            loaded += n;
                            if (!id.isEmpty()) {
                                long now = System.currentTimeMillis();
                                int pct = total > 0 ? (int) Math.min(99L, (loaded * 100L) / total) : -1;
                                boolean pctJump = pct >= 0 && (lastEmitPct < 0 || pct - lastEmitPct >= 2);
                                if (now - lastEmitMs >= 150L || pctJump) {
                                    lastEmitMs = now;
                                    lastEmitPct = pct;
                                    emitDownloadEvent(id, "progress", loaded, total, pct >= 0 ? pct : null, safeName, "");
                                }
                            }
                        }
                    }
                    ContentValues doneValues = new ContentValues();
                    doneValues.put(MediaStore.Downloads.IS_PENDING, 0);
                    getContentResolver().update(uri, doneValues, null, null);
                    pendingUri = null;
                } else {
                    File dir = new File(Environment.getExternalStoragePublicDirectory(Environment.DIRECTORY_DOWNLOADS), "AgentChat");
                    if (!dir.exists()) dir.mkdirs();
                    File outFile = new File(dir, safeName);
                    pendingFile = outFile;
                    try (InputStream in = body.byteStream();
                         OutputStream out = new FileOutputStream(outFile)) {
                        byte[] buf = new byte[16 * 1024];
                        int n;
                        while ((n = in.read(buf)) != -1) {
                            out.write(buf, 0, n);
                            loaded += n;
                            if (!id.isEmpty()) {
                                long now = System.currentTimeMillis();
                                int pct = total > 0 ? (int) Math.min(99L, (loaded * 100L) / total) : -1;
                                boolean pctJump = pct >= 0 && (lastEmitPct < 0 || pct - lastEmitPct >= 2);
                                if (now - lastEmitMs >= 150L || pctJump) {
                                    lastEmitMs = now;
                                    lastEmitPct = pct;
                                    emitDownloadEvent(id, "progress", loaded, total, pct >= 0 ? pct : null, safeName, "");
                                }
                            }
                        }
                    }
                    pendingFile = null;
                }
                if (!id.isEmpty()) {
                    emitDownloadEvent(id, "done", loaded, total, total > 0 ? 100 : null, safeName, "");
                }
                if (id.isEmpty() || !SessionStore.isAppInForeground) {
                    runOnUiThread(() -> Toast.makeText(this, "已保存到 下载/AgentChat/" + safeName, Toast.LENGTH_SHORT).show());
                }
            } catch (Exception e) {
                if (pendingUri != null) {
                    try {
                        getContentResolver().delete(pendingUri, null, null);
                    } catch (Exception ignored) {
                    }
                }
                if (pendingFile != null && pendingFile.exists()) {
                    try {
                        pendingFile.delete();
                    } catch (Exception ignored) {
                    }
                }
                String errMsg = e.getMessage() != null && !e.getMessage().isEmpty() ? e.getMessage() : e.getClass().getSimpleName();
                if (!id.isEmpty()) {
                    emitDownloadEvent(id, "error", loaded, total, null, safeName, errMsg);
                }
                if (id.isEmpty() || !SessionStore.isAppInForeground) {
                    runOnUiThread(() -> Toast.makeText(this, "下载失败：" + errMsg, Toast.LENGTH_SHORT).show());
                }
            }
        });
        return true;
    }

    private void emitDownloadEvent(
        String id,
        String state,
        long loaded,
        long total,
        Integer percent,
        String savedName,
        String error
    ) {
        try {
            JSONObject obj = new JSONObject();
            obj.put("id", id);
            obj.put("state", state);
            obj.put("loaded", loaded);
            obj.put("total", total);
            if (percent != null) {
                obj.put("percent", percent);
            } else {
                obj.put("percent", JSONObject.NULL);
            }
            obj.put("savedName", savedName != null ? savedName : "");
            obj.put("error", error != null ? error : "");
            dispatchJsonEvent("onDownloadEvent", obj);
        } catch (Exception ignored) {
            // Best-effort progress callback
        }
    }

    private void dispatchJsonEvent(String method, JSONObject payload) {
        String raw = payload != null ? payload.toString() : "{}";
        String js = "window._AgentChatNativeDispatch && window._AgentChatNativeDispatch." + method + "(" + raw + ");";
        runOnUiThread(() -> {
            WebView webView = getBridge() != null ? getBridge().getWebView() : null;
            if (webView != null) {
                webView.evaluateJavascript(js, null);
            }
        });
    }

    private void dispatchJs(String method, String arg) {
        String quoted = JSONObject.quote(arg != null ? arg : "");
        String js = "window._AgentChatNativeDispatch && window._AgentChatNativeDispatch." + method + "(" + quoted + ");";
        runOnUiThread(() -> {
            WebView webView = getBridge() != null ? getBridge().getWebView() : null;
            if (webView != null) {
                webView.evaluateJavascript(js, null);
            }
        });
    }
}

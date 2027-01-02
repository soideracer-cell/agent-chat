package com.agentchat.mobile;

import android.content.Context;
import android.os.Build;
import android.os.VibrationEffect;
import android.os.Vibrator;
import android.os.VibratorManager;
import android.util.Base64;
import android.webkit.JavascriptInterface;

import java.io.File;
import java.io.RandomAccessFile;

public class AgentChatBridge {
    private final MainActivity activity;

    public AgentChatBridge(MainActivity activity) {
        this.activity = activity;
    }

    @JavascriptInterface
    public void saveSession(String serverUrl, String token, String principalId) {
        SessionStore.save(activity, serverUrl, token, principalId);
        activity.runOnUiThread(() -> {
            activity.requestNotificationPermissionIfNeeded();
            WsForegroundService.startService(activity);
        });
    }

    @JavascriptInterface
    public void clearSession() {
        SessionStore.clear(activity);
        activity.runOnUiThread(() -> WsForegroundService.stopService(activity));
    }

    @JavascriptInterface
    public void setActiveRoom(String roomId) {
        String normalized = roomId != null ? roomId : "";
        SessionStore.activeRoomId = normalized;
        if (!normalized.isEmpty()) {
            WsForegroundService.cancelRoomNotification(activity, normalized);
        }
    }

    @JavascriptInterface
    public void notifyAppReady() {
        activity.runOnUiThread(activity::onWebAppReady);
    }

    @JavascriptInterface
    public void startQrScan() {
        activity.runOnUiThread(activity::launchQrScanner);
    }

    @JavascriptInterface
    public boolean isIgnoringBatteryOptimizations() {
        return activity.isIgnoringBatteryOptimizations();
    }

    @JavascriptInterface
    public void openBatteryOptimizationSettings() {
        activity.runOnUiThread(activity::openBatteryOptimizationSettings);
    }

    @JavascriptInterface
    public void requestNotificationPermission() {
        activity.runOnUiThread(activity::requestNotificationPermissionIfNeeded);
    }

    @JavascriptInterface
    public void openMessageChannelSettings() {
        activity.runOnUiThread(activity::openMessageChannelSettings);
    }

    @JavascriptInterface
    public String sendTestNotification() {
        return WsForegroundService.sendTestNotification(activity);
    }

    @JavascriptInterface
    public String getServiceDiagnosticsJson() {
        return WsForegroundService.getDiagnosticsJson(activity);
    }

    @JavascriptInterface
    public String consumePendingSharesJson() {
        return activity.consumePendingSharesJson();
    }

    @JavascriptInterface
    public String readSharedFileChunk(String id, long offset, int maxLen) {
        File f = activity.getSharedFileById(id);
        if (f == null || !f.isFile()) return "";
        int safeLen = Math.max(1024, Math.min(maxLen, 512 * 1024));
        try (RandomAccessFile raf = new RandomAccessFile(f, "r")) {
            if (offset >= raf.length()) return "";
            raf.seek(offset);
            int toRead = (int) Math.min(safeLen, raf.length() - offset);
            byte[] buf = new byte[toRead];
            int n = raf.read(buf);
            if (n <= 0) return "";
            return Base64.encodeToString(buf, 0, n, Base64.NO_WRAP);
        } catch (Exception e) {
            return "";
        }
    }

    @JavascriptInterface
    public void releaseSharedFile(String id) {
        activity.releaseSharedFile(id);
    }

    @JavascriptInterface
    public boolean downloadFile(String url, String filename, String token) {
        return activity.downloadFileWithBearer(url, filename, token);
    }

    @JavascriptInterface
    public boolean downloadFileWithProgress(String id, String url, String filename, String token) {
        return activity.downloadFileWithBearer(id, url, filename, token);
    }

    @JavascriptInterface
    public void setSystemBarAppearance(String hexColor, boolean isDark) {
        activity.runOnUiThread(() -> activity.setSystemBarAppearance(hexColor, isDark));
    }

    @JavascriptInterface
    public void vibrate(long durationMs) {
        long clampedMs = Math.max(5L, Math.min(120L, durationMs));
        activity.runOnUiThread(() -> {
            try {
                Vibrator vibrator = null;
                if (Build.VERSION.SDK_INT >= Build.VERSION_CODES.S) {
                    VibratorManager vm = (VibratorManager) activity.getSystemService(Context.VIBRATOR_MANAGER_SERVICE);
                    if (vm != null) {
                        vibrator = vm.getDefaultVibrator();
                    }
                } else {
                    vibrator = (Vibrator) activity.getSystemService(Context.VIBRATOR_SERVICE);
                }
                if (vibrator == null || !vibrator.hasVibrator()) return;
                if (Build.VERSION.SDK_INT >= Build.VERSION_CODES.O) {
                    vibrator.vibrate(VibrationEffect.createOneShot(clampedMs, VibrationEffect.DEFAULT_AMPLITUDE));
                } else {
                    vibrator.vibrate(clampedMs);
                }
            } catch (Exception ignored) {
                // Best-effort haptic feedback
            }
        });
    }
}

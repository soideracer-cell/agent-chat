package com.agentchat.mobile;

import android.app.AlarmManager;
import android.app.Notification;
import android.app.NotificationChannel;
import android.app.NotificationManager;
import android.app.PendingIntent;
import android.app.Service;
import android.content.BroadcastReceiver;
import android.content.Context;
import android.content.Intent;
import android.content.IntentFilter;
import android.content.SharedPreferences;
import android.content.pm.ServiceInfo;
import android.graphics.Bitmap;
import android.graphics.BitmapFactory;
import android.net.ConnectivityManager;
import android.net.Network;
import android.net.NetworkRequest;
import android.net.wifi.WifiManager;
import android.os.Build;
import android.os.Handler;
import android.os.IBinder;
import android.os.Looper;
import android.os.PowerManager;
import android.os.SystemClock;
import android.util.Log;

import androidx.annotation.NonNull;
import androidx.annotation.Nullable;
import androidx.core.app.NotificationCompat;
import androidx.core.app.NotificationManagerCompat;

import org.json.JSONArray;
import org.json.JSONObject;

import java.net.URI;
import java.text.SimpleDateFormat;
import java.util.Date;
import java.util.Locale;
import java.util.concurrent.TimeUnit;

import okhttp3.OkHttpClient;
import okhttp3.Request;
import okhttp3.Response;
import okhttp3.WebSocket;
import okhttp3.WebSocketListener;

public class WsForegroundService extends Service {
    private static final String TAG = "AgentChatFGS";

    public static final String ACTION_START = "com.agentchat.mobile.action.FGS_START";
    public static final String ACTION_STOP = "com.agentchat.mobile.action.FGS_STOP";
    private static final String ACTION_WATCHDOG = "com.agentchat.mobile.action.FGS_WATCHDOG";
    public static final String EXTRA_ROOM_ID = "extra_room_id";

    public static final String CHANNEL_SERVICE = "agentchat_service";
    public static final String CHANNEL_MESSAGES = "agentchat_messages";
    private static final int NOTIFICATION_ID_SERVICE = 1001;
    private static final int NOTIFICATION_ID_TEST = 2999;
    private static final int REQ_WATCHDOG = 3001;
    private static final int NOTIFICATION_ACCENT_COLOR = 0xFF8B5CF6;
    private static volatile Bitmap cachedLargeIcon = null;

    private static final long MIN_BACKOFF_MS = 1500L;
    private static final long MAX_BACKOFF_MS = 30000L;
    private static final long PING_INTERVAL_MS = 25000L;
    private static final long STALE_PROBE_MS = 28000L;
    private static final long STALE_RECONNECT_MS = 55000L;
    private static final long WATCHDOG_INTERVAL_MS = 55000L;
    private static final long PROBE_VERIFY_MS = 10000L;

    private static final String DIAG_PREF = "agentchat_fgs_diag";
    private static final int MAX_DIAG_EVENTS = 20;

    private static volatile WsForegroundService instance = null;

    private final Handler handler = new Handler(Looper.getMainLooper());
    private OkHttpClient httpClient;
    private WebSocket webSocket;
    private ConnectivityManager connectivityManager;
    private ConnectivityManager.NetworkCallback networkCallback;
    private WifiManager.WifiLock wifiLock;
    private BroadcastReceiver systemReceiver;
    private PendingIntent watchdogPendingIntent;

    private boolean destroyed = false;
    private boolean authRejected = false;
    private long backoffMs = MIN_BACKOFF_MS;
    private long lastInboundAt = 0L;
    private long probeSentInboundSnapshot = 0L;
    private String currentServerUrl = "";
    private String currentToken = "";

    private final Runnable probeVerifyRunnable = () -> {
        if (destroyed || authRejected || webSocket == null) return;
        if (lastInboundAt == probeSentInboundSnapshot) {
            recordDiagEvent(this, "probe_timeout_drop", "age_s=" + ((System.currentTimeMillis() - lastInboundAt) / 1000L));
            forceDropSocket("probe_no_pong");
            backoffMs = MIN_BACKOFF_MS;
            connectIfNeeded();
        }
    };

    private final Runnable reconnectRunnable = this::connectIfNeeded;
    private final Runnable appPingRunnable = new Runnable() {
        @Override
        public void run() {
            if (destroyed || webSocket == null) return;
            long now = System.currentTimeMillis();
            if (lastInboundAt > 0L && (now - lastInboundAt) > STALE_RECONNECT_MS) {
                recordDiagEvent(WsForegroundService.this, "stale_ws_cancel",
                    "no_inbound_ms=" + (now - lastInboundAt));
                setDiagField(WsForegroundService.this, "ws_state", "stale_reconnecting");
                forceDropSocket("stale_timeout");
                scheduleReconnect();
                return;
            }
            try {
                JSONObject ping = new JSONObject();
                ping.put("type", "ping");
                ping.put("ts", now);
                boolean queued = webSocket.send(ping.toString());
                if (!queued) {
                    recordDiagEvent(WsForegroundService.this, "ping_send_false", "dropping_ws");
                    forceDropSocket("ping_send_false");
                    scheduleReconnect();
                    return;
                }
            } catch (Exception e) {
                recordDiagEvent(WsForegroundService.this, "ping_err", safeMsg(e));
            }
            handler.postDelayed(this, PING_INTERVAL_MS);
        }
    };

    public static void startService(Context ctx) {
        Intent intent = new Intent(ctx, WsForegroundService.class);
        intent.setAction(ACTION_START);
        if (Build.VERSION.SDK_INT >= Build.VERSION_CODES.O) {
            ctx.startForegroundService(intent);
        } else {
            ctx.startService(intent);
        }
    }

    public static void stopService(Context ctx) {
        Intent intent = new Intent(ctx, WsForegroundService.class);
        intent.setAction(ACTION_STOP);
        try {
            ctx.stopService(intent);
        } catch (Exception ignored) {
        }
    }

    public static void probeHealthIfRunning(Context ctx) {
        WsForegroundService svc = instance;
        if (svc == null || svc.destroyed) return;
        svc.handler.post(svc::probeHealthOnResume);
    }

    public static int computeRoomNotificationId(@Nullable String roomId) {
        return (roomId != null && !roomId.isEmpty())
            ? (2000 + Math.abs(roomId.hashCode() % 10000))
            : 2001;
    }

    public static void cancelRoomNotification(Context ctx, @Nullable String roomId) {
        if (roomId == null || roomId.isEmpty()) return;
        NotificationManager nm = (NotificationManager) ctx.getSystemService(Context.NOTIFICATION_SERVICE);
        if (nm == null) return;
        try {
            nm.cancel(computeRoomNotificationId(roomId));
        } catch (Exception ignored) {
        }
    }

    public static void cancelMessageNotifications(Context ctx) {
        NotificationManager nm = (NotificationManager) ctx.getSystemService(Context.NOTIFICATION_SERVICE);
        if (nm == null) return;
        if (Build.VERSION.SDK_INT >= Build.VERSION_CODES.M) {
            try {
                for (android.service.notification.StatusBarNotification sbn : nm.getActiveNotifications()) {
                    if (sbn.getId() != NOTIFICATION_ID_SERVICE) {
                        nm.cancel(sbn.getId());
                    }
                }
            } catch (Exception ignored) {
            }
        }
    }

    @Nullable
    private static Bitmap getNotificationLargeIcon(Context ctx) {
        Bitmap icon = cachedLargeIcon;
        if (icon != null && !icon.isRecycled()) {
            return icon;
        }
        try {
            icon = BitmapFactory.decodeResource(ctx.getResources(), R.mipmap.ic_launcher_round);
            cachedLargeIcon = icon;
            return icon;
        } catch (Throwable ignored) {
            return null;
        }
    }

    public static String sendTestNotification(Context ctx) {
        JSONObject result = new JSONObject();
        try {
            ensureChannels(ctx);
            NotificationManager nm = (NotificationManager) ctx.getSystemService(Context.NOTIFICATION_SERVICE);
            boolean enabled = NotificationManagerCompat.from(ctx).areNotificationsEnabled();
            int channelImportance = -1;
            if (nm != null && Build.VERSION.SDK_INT >= Build.VERSION_CODES.O) {
                NotificationChannel ch = nm.getNotificationChannel(CHANNEL_MESSAGES);
                if (ch != null) channelImportance = ch.getImportance();
            }
            result.put("notifications_enabled", enabled);
            result.put("channel_importance", channelImportance);
            if (nm == null) {
                result.put("ok", false);
                result.put("error", "notification_manager_null");
                return result.toString();
            }

            acquireWakeLock(ctx, "agentchat:test_msg");
            pulseScreenWakeIfOff(ctx);
            String stamp = new SimpleDateFormat("HH:mm:ss", Locale.getDefault()).format(new Date());
            String body = "测试通知已发送（" + stamp + "）。若你看到此横幅/锁屏提醒，说明系统通知通道正常喵！";

            Intent tapIntent = new Intent(ctx, MainActivity.class);
            tapIntent.addFlags(Intent.FLAG_ACTIVITY_SINGLE_TOP | Intent.FLAG_ACTIVITY_CLEAR_TOP);
            PendingIntent pi = PendingIntent.getActivity(
                ctx,
                NOTIFICATION_ID_TEST,
                tapIntent,
                PendingIntent.FLAG_UPDATE_CURRENT | PendingIntent.FLAG_IMMUTABLE
            );

            NotificationCompat.Builder builder = new NotificationCompat.Builder(ctx, CHANNEL_MESSAGES)
                .setSmallIcon(R.drawable.ic_stat_agentchat)
                .setColor(NOTIFICATION_ACCENT_COLOR)
                .setContentTitle("AgentChat 测试通知")
                .setContentText(body)
                .setTicker("AgentChat: " + body)
                .setStyle(new NotificationCompat.BigTextStyle().bigText(body))
                .setPriority(NotificationCompat.PRIORITY_HIGH)
                .setCategory(NotificationCompat.CATEGORY_MESSAGE)
                .setDefaults(NotificationCompat.DEFAULT_ALL)
                .setVisibility(Notification.VISIBILITY_PUBLIC)
                .setWhen(System.currentTimeMillis())
                .setShowWhen(true)
                .setOnlyAlertOnce(false)
                .setAutoCancel(true)
                .setContentIntent(pi);
            Bitmap largeIcon = getNotificationLargeIcon(ctx);
            if (largeIcon != null) {
                builder.setLargeIcon(largeIcon);
            }
            Notification notification = builder.build();

            nm.notify(NOTIFICATION_ID_TEST, notification);
            long now = System.currentTimeMillis();
            SharedPreferences sp = diagPrefs(ctx);
            sp.edit()
                .putLong("test_notify_at", now)
                .putLong("last_notify_at", now)
                .putInt("last_notify_id", NOTIFICATION_ID_TEST)
                .putString("last_notify_error", "")
                .apply();
            recordDiagEvent(ctx, "test_notify", "enabled=" + enabled + " imp=" + channelImportance);
            result.put("ok", true);
        } catch (Exception e) {
            String msg = safeMsg(e);
            diagPrefs(ctx).edit().putString("last_notify_error", msg).apply();
            recordDiagEvent(ctx, "test_notify_err", msg);
            try {
                result.put("ok", false);
                result.put("error", msg);
            } catch (Exception ignored) {
            }
        }
        return result.toString();
    }

    public static String getDiagnosticsJson(Context ctx) {
        JSONObject out = new JSONObject();
        try {
            SharedPreferences sp = diagPrefs(ctx);
            NotificationManager nm = (NotificationManager) ctx.getSystemService(Context.NOTIFICATION_SERVICE);
            int channelImp = -1;
            if (nm != null && Build.VERSION.SDK_INT >= Build.VERSION_CODES.O) {
                NotificationChannel ch = nm.getNotificationChannel(CHANNEL_MESSAGES);
                if (ch != null) channelImp = ch.getImportance();
            }
            out.put("service_running", instance != null && !instance.destroyed);
            out.put("app_in_foreground", SessionStore.isAppInForeground);
            out.put("active_room_id", SessionStore.activeRoomId);
            out.put("notifications_enabled", NotificationManagerCompat.from(ctx).areNotificationsEnabled());
            out.put("channel_importance", channelImp);
            out.put("ws_state", sp.getString("ws_state", "unknown"));
            out.put("last_open_at", sp.getLong("last_open_at", 0L));
            out.put("last_frame_at", sp.getLong("last_frame_at", 0L));
            out.put("last_frame_type", sp.getString("last_frame_type", ""));
            out.put("last_msg_at", sp.getLong("last_msg_at", 0L));
            out.put("last_msg_room", sp.getString("last_msg_room", ""));
            out.put("last_msg_fg", sp.getBoolean("last_msg_fg", false));
            out.put("last_msg_action", sp.getString("last_msg_action", ""));
            out.put("last_notify_at", sp.getLong("last_notify_at", 0L));
            out.put("last_notify_id", sp.getInt("last_notify_id", 0));
            out.put("last_notify_error", sp.getString("last_notify_error", ""));
            out.put("last_error_at", sp.getLong("last_error_at", 0L));
            out.put("last_error_msg", sp.getString("last_error_msg", ""));
            out.put("last_close_code", sp.getInt("last_close_code", 0));
            out.put("last_close_reason", sp.getString("last_close_reason", ""));
            out.put("reconnect_count", sp.getInt("reconnect_count", 0));
            out.put("test_notify_at", sp.getLong("test_notify_at", 0L));
            String eventsRaw = sp.getString("events", "[]");
            out.put("events", new JSONArray(eventsRaw));
        } catch (Exception ignored) {
        }
        return out.toString();
    }

    private static SharedPreferences diagPrefs(Context ctx) {
        return ctx.getApplicationContext().getSharedPreferences(DIAG_PREF, Context.MODE_PRIVATE);
    }

    private static void setDiagField(Context ctx, String key, String value) {
        diagPrefs(ctx).edit().putString(key, value != null ? value : "").apply();
    }

    private static void recordDiagEvent(Context ctx, String kind, String detail) {
        try {
            SharedPreferences sp = diagPrefs(ctx);
            JSONArray arr = new JSONArray(sp.getString("events", "[]"));
            JSONObject ev = new JSONObject();
            ev.put("ts", System.currentTimeMillis());
            ev.put("k", kind);
            if (detail != null && !detail.isEmpty()) {
                ev.put("d", detail.length() > 120 ? detail.substring(0, 120) : detail);
            }
            JSONArray next = new JSONArray();
            next.put(ev);
            for (int i = 0; i < arr.length() && next.length() < MAX_DIAG_EVENTS; i++) {
                next.put(arr.get(i));
            }
            sp.edit().putString("events", next.toString()).apply();
        } catch (Exception ignored) {
        }
    }

    private static String safeMsg(@Nullable Throwable t) {
        if (t == null) return "";
        String m = t.getMessage();
        return (m != null && !m.isEmpty()) ? (t.getClass().getSimpleName() + ": " + m) : t.getClass().getSimpleName();
    }

    private static void acquireWakeLock(Context ctx, String tag) {
        try {
            PowerManager pm = (PowerManager) ctx.getSystemService(Context.POWER_SERVICE);
            if (pm != null) {
                PowerManager.WakeLock wl = pm.newWakeLock(PowerManager.PARTIAL_WAKE_LOCK, tag);
                wl.setReferenceCounted(false);
                wl.acquire(2000L);
            }
        } catch (Exception e) {
            recordDiagEvent(ctx, "wakelock_err", safeMsg(e));
        }
    }

    @SuppressWarnings("deprecation")
    private static void pulseScreenWakeIfOff(Context ctx) {
        try {
            PowerManager pm = (PowerManager) ctx.getSystemService(Context.POWER_SERVICE);
            if (pm != null && !pm.isInteractive()) {
                PowerManager.WakeLock screenWl = pm.newWakeLock(
                    PowerManager.SCREEN_BRIGHT_WAKE_LOCK
                        | PowerManager.ACQUIRE_CAUSES_WAKEUP
                        | PowerManager.ON_AFTER_RELEASE,
                    "agentchat:screen_wake"
                );
                screenWl.setReferenceCounted(false);
                screenWl.acquire(3000L);
                recordDiagEvent(ctx, "screen_wake", "ok");
            }
        } catch (Exception e) {
            recordDiagEvent(ctx, "screen_wake_err", safeMsg(e));
        }
    }

    @Override
    public void onCreate() {
        super.onCreate();
        instance = this;
        ensureChannels(this);
        httpClient = new OkHttpClient.Builder()
            .connectTimeout(10, TimeUnit.SECONDS)
            .readTimeout(0, TimeUnit.MILLISECONDS)
            .pingInterval(25, TimeUnit.SECONDS)
            .retryOnConnectionFailure(true)
            .build();
        acquireWifiLock();
        registerNetworkCallback();
        registerSystemReceiver();
        scheduleWatchdog();
        recordDiagEvent(this, "fgs_create", "watchdog=on");
    }

    @Override
    public int onStartCommand(Intent intent, int flags, int startId) {
        String action = intent != null ? intent.getAction() : ACTION_START;
        if (ACTION_STOP.equals(action)) {
            recordDiagEvent(this, "fgs_stop", "");
            setDiagField(this, "ws_state", "stopped");
            cancelWatchdog();
            disconnect();
            releaseWifiLock();
            stopForeground(STOP_FOREGROUND_REMOVE);
            stopSelf();
            return START_NOT_STICKY;
        }

        if (!SessionStore.hasCredentials(this)) {
            promoteToForeground("等待设备配对");
            setDiagField(this, "ws_state", "no_credentials");
            cancelWatchdog();
            disconnect();
            releaseWifiLock();
            stopForeground(STOP_FOREGROUND_REMOVE);
            stopSelf();
            return START_NOT_STICKY;
        }

        promoteToForeground("正在连接消息服务…");
        String serverUrl = SessionStore.getServerUrl(this);
        String token = SessionStore.getToken(this);
        boolean changed = !serverUrl.equals(currentServerUrl) || !token.equals(currentToken);
        currentServerUrl = serverUrl;
        currentToken = token;
        authRejected = false;

        if (changed) {
            backoffMs = MIN_BACKOFF_MS;
            recordDiagEvent(this, "session_changed", serverUrl);
            disconnect();
        }
        connectIfNeeded();
        scheduleWatchdog();
        return START_STICKY;
    }

    @Override
    public void onDestroy() {
        destroyed = true;
        if (instance == this) instance = null;
        cancelWatchdog();
        unregisterSystemReceiver();
        unregisterNetworkCallback();
        handler.removeCallbacksAndMessages(null);
        disconnect();
        releaseWifiLock();
        if (httpClient != null) {
            httpClient.dispatcher().executorService().shutdown();
        }
        recordDiagEvent(this, "fgs_destroy", "");
        super.onDestroy();
    }

    @Nullable
    @Override
    public IBinder onBind(Intent intent) {
        return null;
    }

    private void probeHealthOnResume() {
        probeHealthNow("resume");
    }

    private void probeHealthNow(String reason) {
        if (destroyed || authRejected) return;
        if (webSocket == null) {
            recordDiagEvent(this, "watchdog", "r=" + reason + " ws=null");
            backoffMs = MIN_BACKOFF_MS;
            connectIfNeeded();
            return;
        }
        long age = lastInboundAt > 0L ? (System.currentTimeMillis() - lastInboundAt) : 0L;
        recordDiagEvent(this, "watchdog", "r=" + reason + " age_s=" + (age / 1000L));
        if (age > STALE_RECONNECT_MS) {
            recordDiagEvent(this, "stale_ws_drop", "r=" + reason + " age_ms=" + age);
            forceDropSocket(reason + "_stale");
            backoffMs = MIN_BACKOFF_MS;
            connectIfNeeded();
        } else if (age > STALE_PROBE_MS) {
            sendProbePing();
        }
    }

    private void sendProbePing() {
        WebSocket ws = webSocket;
        if (ws == null) return;
        try {
            probeSentInboundSnapshot = lastInboundAt;
            JSONObject ping = new JSONObject();
            ping.put("type", "ping");
            ping.put("ts", System.currentTimeMillis());
            boolean queued = ws.send(ping.toString());
            if (!queued) {
                forceDropSocket("probe_send_false");
                backoffMs = MIN_BACKOFF_MS;
                connectIfNeeded();
                return;
            }
            handler.removeCallbacks(probeVerifyRunnable);
            handler.postDelayed(probeVerifyRunnable, PROBE_VERIFY_MS);
        } catch (Exception e) {
            recordDiagEvent(this, "probe_err", safeMsg(e));
        }
    }

    @SuppressWarnings("deprecation")
    private void acquireWifiLock() {
        try {
            WifiManager wm = (WifiManager) getApplicationContext().getSystemService(Context.WIFI_SERVICE);
            if (wm == null) return;
            if (wifiLock == null) {
                int mode = Build.VERSION.SDK_INT >= Build.VERSION_CODES.Q
                    ? WifiManager.WIFI_MODE_FULL_LOW_LATENCY
                    : WifiManager.WIFI_MODE_FULL_HIGH_PERF;
                wifiLock = wm.createWifiLock(mode, "agentchat:ws_wifi");
                wifiLock.setReferenceCounted(false);
            }
            if (!wifiLock.isHeld()) {
                wifiLock.acquire();
            }
        } catch (Exception e) {
            recordDiagEvent(this, "wifilock_err", safeMsg(e));
        }
    }

    private void releaseWifiLock() {
        try {
            if (wifiLock != null && wifiLock.isHeld()) {
                wifiLock.release();
            }
        } catch (Exception ignored) {
        }
    }

    private void registerSystemReceiver() {
        if (systemReceiver != null) return;
        systemReceiver = new BroadcastReceiver() {
            @Override
            public void onReceive(Context context, Intent intent) {
                if (destroyed || intent == null) return;
                String act = intent.getAction();
                if (ACTION_WATCHDOG.equals(act)) {
                    acquireWakeLock(WsForegroundService.this, "agentchat:watchdog");
                    handler.post(() -> {
                        probeHealthNow("alarm");
                        scheduleWatchdog();
                    });
                } else if (Intent.ACTION_SCREEN_ON.equals(act) || Intent.ACTION_USER_PRESENT.equals(act)) {
                    acquireWakeLock(WsForegroundService.this, "agentchat:screen_on");
                    handler.post(() -> probeHealthNow("screen_on"));
                } else if (Intent.ACTION_SCREEN_OFF.equals(act)) {
                    recordDiagEvent(WsForegroundService.this, "screen_off", "age_s=" +
                        (lastInboundAt > 0L ? (System.currentTimeMillis() - lastInboundAt) / 1000L : -1L));
                    handler.post(() -> scheduleWatchdog());
                }
            }
        };
        IntentFilter filter = new IntentFilter();
        filter.addAction(ACTION_WATCHDOG);
        filter.addAction(Intent.ACTION_SCREEN_ON);
        filter.addAction(Intent.ACTION_SCREEN_OFF);
        filter.addAction(Intent.ACTION_USER_PRESENT);
        try {
            if (Build.VERSION.SDK_INT >= Build.VERSION_CODES.TIRAMISU) {
                registerReceiver(systemReceiver, filter, Context.RECEIVER_NOT_EXPORTED);
            } else {
                registerReceiver(systemReceiver, filter);
            }
        } catch (Exception e) {
            recordDiagEvent(this, "receiver_err", safeMsg(e));
        }
    }

    private void unregisterSystemReceiver() {
        if (systemReceiver != null) {
            try {
                unregisterReceiver(systemReceiver);
            } catch (Exception ignored) {
            }
            systemReceiver = null;
        }
    }

    private void scheduleWatchdog() {
        if (destroyed || authRejected) return;
        try {
            AlarmManager am = (AlarmManager) getSystemService(Context.ALARM_SERVICE);
            if (am == null) return;
            if (watchdogPendingIntent == null) {
                Intent i = new Intent(ACTION_WATCHDOG);
                i.setPackage(getPackageName());
                watchdogPendingIntent = PendingIntent.getBroadcast(
                    this,
                    REQ_WATCHDOG,
                    i,
                    PendingIntent.FLAG_UPDATE_CURRENT | PendingIntent.FLAG_IMMUTABLE
                );
            }
            am.cancel(watchdogPendingIntent);
            long triggerAt = SystemClock.elapsedRealtime() + WATCHDOG_INTERVAL_MS;
            if (Build.VERSION.SDK_INT >= Build.VERSION_CODES.M) {
                am.setAndAllowWhileIdle(AlarmManager.ELAPSED_REALTIME_WAKEUP, triggerAt, watchdogPendingIntent);
            } else {
                am.set(AlarmManager.ELAPSED_REALTIME_WAKEUP, triggerAt, watchdogPendingIntent);
            }
        } catch (Exception e) {
            recordDiagEvent(this, "watchdog_sched_err", safeMsg(e));
        }
    }

    private void cancelWatchdog() {
        try {
            if (watchdogPendingIntent != null) {
                AlarmManager am = (AlarmManager) getSystemService(Context.ALARM_SERVICE);
                if (am != null) am.cancel(watchdogPendingIntent);
            }
        } catch (Exception ignored) {
        }
    }

    private void promoteToForeground(String statusText) {
        Notification notification = buildServiceNotification(statusText);
        if (Build.VERSION.SDK_INT >= Build.VERSION_CODES.UPSIDE_DOWN_CAKE) {
            startForeground(
                NOTIFICATION_ID_SERVICE,
                notification,
                ServiceInfo.FOREGROUND_SERVICE_TYPE_SPECIAL_USE
            );
        } else {
            startForeground(NOTIFICATION_ID_SERVICE, notification);
        }
    }

    private void updateServiceStatus(String statusText) {
        NotificationManager nm = (NotificationManager) getSystemService(Context.NOTIFICATION_SERVICE);
        if (nm != null) {
            nm.notify(NOTIFICATION_ID_SERVICE, buildServiceNotification(statusText));
        }
    }

    private Notification buildServiceNotification(String statusText) {
        Intent openIntent = new Intent(this, MainActivity.class);
        openIntent.addFlags(Intent.FLAG_ACTIVITY_SINGLE_TOP | Intent.FLAG_ACTIVITY_CLEAR_TOP);
        PendingIntent pi = PendingIntent.getActivity(
            this,
            0,
            openIntent,
            PendingIntent.FLAG_UPDATE_CURRENT | PendingIntent.FLAG_IMMUTABLE
        );

        NotificationCompat.Builder builder = new NotificationCompat.Builder(this, CHANNEL_SERVICE)
            .setSmallIcon(R.drawable.ic_stat_agentchat)
            .setColor(NOTIFICATION_ACCENT_COLOR)
            .setContentTitle("AgentChat")
            .setContentText(statusText)
            .setOngoing(true)
            .setSilent(true)
            .setPriority(NotificationCompat.PRIORITY_LOW)
            .setCategory(NotificationCompat.CATEGORY_SERVICE)
            .setContentIntent(pi);
        Bitmap largeIcon = getNotificationLargeIcon(this);
        if (largeIcon != null) {
            builder.setLargeIcon(largeIcon);
        }
        return builder.build();
    }

    private static void ensureChannels(Context ctx) {
        if (Build.VERSION.SDK_INT < Build.VERSION_CODES.O) return;
        NotificationManager nm = (NotificationManager) ctx.getSystemService(Context.NOTIFICATION_SERVICE);
        if (nm == null) return;

        NotificationChannel serviceChannel = new NotificationChannel(
            CHANNEL_SERVICE,
            "后台消息连接",
            NotificationManager.IMPORTANCE_LOW
        );
        serviceChannel.setDescription("维持 AgentChat 私网长连接以接收后台通知");
        serviceChannel.setShowBadge(false);
        nm.createNotificationChannel(serviceChannel);

        NotificationChannel msgChannel = new NotificationChannel(
            CHANNEL_MESSAGES,
            "新消息提醒",
            NotificationManager.IMPORTANCE_HIGH
        );
        msgChannel.setDescription("收到新聊天消息时弹出高优先级通知");
        msgChannel.enableVibration(true);
        msgChannel.setLockscreenVisibility(Notification.VISIBILITY_PUBLIC);
        nm.createNotificationChannel(msgChannel);
    }

    private String buildWsUrl(String serverUrl) {
        try {
            URI uri = URI.create(serverUrl);
            String scheme = "https".equalsIgnoreCase(uri.getScheme()) ? "wss" : "ws";
            int port = uri.getPort();
            String authority = port > 0 ? uri.getHost() + ":" + port : uri.getHost();
            return scheme + "://" + authority + "/ws";
        } catch (Exception e) {
            return null;
        }
    }

    private void connectIfNeeded() {
        if (destroyed || authRejected || webSocket != null) return;
        if (!SessionStore.hasCredentials(this)) return;

        String wsUrl = buildWsUrl(SessionStore.getServerUrl(this));
        if (wsUrl == null) {
            setDiagField(this, "ws_state", "invalid_url");
            updateServiceStatus("服务器地址无效");
            return;
        }

        String token = SessionStore.getToken(this);
        Request request = new Request.Builder()
            .url(wsUrl)
            .addHeader("Authorization", "Bearer " + token)
            .build();

        setDiagField(this, "ws_state", "connecting");
        lastInboundAt = System.currentTimeMillis();
        webSocket = httpClient.newWebSocket(request, new WebSocketListener() {
            @Override
            public void onOpen(@NonNull WebSocket ws, @NonNull Response response) {
                handler.post(() -> {
                    if (destroyed || ws != webSocket) {
                        try { ws.cancel(); } catch (Exception ignored) {}
                        return;
                    }
                    long now = System.currentTimeMillis();
                    lastInboundAt = now;
                    backoffMs = MIN_BACKOFF_MS;
                    diagPrefs(WsForegroundService.this).edit()
                        .putString("ws_state", "connected")
                        .putLong("last_open_at", now)
                        .apply();
                    recordDiagEvent(WsForegroundService.this, "ws_open", wsUrl);
                    handler.removeCallbacks(appPingRunnable);
                    handler.postDelayed(appPingRunnable, PING_INTERVAL_MS);
                    // Authorization Bearer header already authenticates the upgrade; sending a
                    // redundant first-frame `auth` triggers an `unknown_type` error frame on server.
                    updateServiceStatus("消息服务已连接");
                });
            }

            @Override
            public void onMessage(@NonNull WebSocket ws, @NonNull String text) {
                if (ws != webSocket) return;
                lastInboundAt = System.currentTimeMillis();
                handleIncomingFrame(text);
            }

            @Override
            public void onClosed(@NonNull WebSocket ws, int code, @NonNull String reason) {
                handler.post(() -> {
                    if (ws != webSocket) return;
                    webSocket = null;
                    handler.removeCallbacks(appPingRunnable);
                    diagPrefs(WsForegroundService.this).edit()
                        .putString("ws_state", code == 4001 ? "auth_rejected" : "closed")
                        .putInt("last_close_code", code)
                        .putString("last_close_reason", reason != null ? reason : "")
                        .apply();
                    recordDiagEvent(WsForegroundService.this, "ws_closed", code + " " + reason);
                    if (code == 4001) {
                        authRejected = true;
                        updateServiceStatus("登录已失效，请重新配对");
                        return;
                    }
                    scheduleReconnect();
                });
            }

            @Override
            public void onFailure(@NonNull WebSocket ws, @NonNull Throwable t, @Nullable Response response) {
                handler.post(() -> {
                    if (ws != webSocket) return;
                    webSocket = null;
                    handler.removeCallbacks(appPingRunnable);
                    long now = System.currentTimeMillis();
                    String err = safeMsg(t);
                    if (response != null && response.code() == 401) {
                        authRejected = true;
                        diagPrefs(WsForegroundService.this).edit()
                            .putString("ws_state", "auth_rejected")
                            .putLong("last_error_at", now)
                            .putString("last_error_msg", "HTTP 401")
                            .apply();
                        recordDiagEvent(WsForegroundService.this, "ws_fail_401", "");
                        updateServiceStatus("登录已失效，请重新配对");
                        return;
                    }
                    diagPrefs(WsForegroundService.this).edit()
                        .putString("ws_state", "disconnected")
                        .putLong("last_error_at", now)
                        .putString("last_error_msg", err)
                        .apply();
                    recordDiagEvent(WsForegroundService.this, "ws_fail", err);
                    Log.d(TAG, "WS disconnected: " + err);
                    updateServiceStatus("连接断开，正在重连…");
                    scheduleReconnect();
                });
            }
        });
    }

    private void forceDropSocket(String reason) {
        handler.removeCallbacks(appPingRunnable);
        WebSocket old = webSocket;
        webSocket = null;
        if (old != null) {
            try {
                old.cancel();
            } catch (Exception ignored) {
            }
        }
        recordDiagEvent(this, "ws_drop", reason);
    }

    private void disconnect() {
        handler.removeCallbacks(reconnectRunnable);
        handler.removeCallbacks(appPingRunnable);
        WebSocket old = webSocket;
        webSocket = null;
        if (old != null) {
            try {
                old.close(1000, "fgs_stop");
            } catch (Exception ignored) {
                try { old.cancel(); } catch (Exception ignored2) {}
            }
        }
    }

    private void scheduleReconnect() {
        if (destroyed || authRejected || webSocket != null) return;
        handler.removeCallbacks(reconnectRunnable);
        SharedPreferences sp = diagPrefs(this);
        int count = sp.getInt("reconnect_count", 0) + 1;
        sp.edit().putInt("reconnect_count", count).apply();
        long delay = backoffMs;
        backoffMs = Math.min(MAX_BACKOFF_MS, (long) (backoffMs * 1.8));
        recordDiagEvent(this, "reconnect_sched", "delay_ms=" + delay + " n=" + count);
        handler.postDelayed(reconnectRunnable, delay);
    }

    private void handleIncomingFrame(String raw) {
        try {
            JSONObject obj = new JSONObject(raw);
            String type = obj.optString("type", "");
            long now = System.currentTimeMillis();
            diagPrefs(this).edit()
                .putLong("last_frame_at", now)
                .putString("last_frame_type", type)
                .apply();

            if ("ready".equals(type)) {
                recordDiagEvent(this, "ws_ready", "");
                handler.post(() -> updateServiceStatus("消息服务已连接"));
                return;
            }
            if (!"message.created".equals(type)) return;

            JSONObject msg = obj.optJSONObject("message");
            if (msg == null) return;

            String senderId = msg.optString("sender_id", "");
            String senderKind = msg.optString("sender_kind", "");
            String roomId = obj.optString("room_id", msg.optString("room_id", ""));
            String myId = SessionStore.getPrincipalId(this);
            boolean inFg = SessionStore.isAppInForeground;

            boolean forceNotify = obj.optBoolean("force_notify", false);
            String action;
            if (!forceNotify && (senderId.equals(myId) || "system".equals(senderKind))) {
                action = "skip_self_or_sys";
            } else if (inFg) {
                action = "skip_fg";
            } else {
                action = "notify";
            }

            diagPrefs(this).edit()
                .putLong("last_msg_at", now)
                .putString("last_msg_room", roomId)
                .putBoolean("last_msg_fg", inFg)
                .putString("last_msg_action", action)
                .apply();
            recordDiagEvent(this, "msg_in", "from=" + senderId + " fg=" + inFg + " act=" + action);

            if (!"notify".equals(action)) {
                return;
            }

            String senderName = obj.optString("sender_display_name", senderId);
            if (senderName == null || senderName.trim().isEmpty()) {
                senderName = "新消息";
            }
            String roomKind = obj.optString("room_kind", "dm");
            String roomName = obj.optString("room_name", "");
            String title = senderName;
            String preview = summarizeParts(msg.optJSONArray("parts"));
            if ("group".equals(roomKind) && roomName != null && !roomName.trim().isEmpty() && !"null".equals(roomName)) {
                title = roomName.trim();
                preview = senderName + ": " + preview;
            }
            showMessageNotification(roomId, title, preview);
        } catch (Exception e) {
            recordDiagEvent(this, "frame_err", safeMsg(e));
            Log.d(TAG, "Failed to parse WS frame: " + e.getMessage());
        }
    }

    private String summarizeParts(@Nullable JSONArray parts) {
        if (parts == null || parts.length() == 0) return "[新消息]";
        StringBuilder mentionPrefix = new StringBuilder();
        for (int i = 0; i < parts.length(); i++) {
            JSONObject part = parts.optJSONObject(i);
            if (part == null) continue;
            String pType = part.optString("type", "");
            switch (pType) {
                case "mention":
                    String mLabel = part.optString("label", part.optString("target_id", "")).trim();
                    if (!mLabel.isEmpty()) mentionPrefix.append("@").append(mLabel).append(" ");
                    break;
                case "text":
                    String text = (mentionPrefix.toString() + part.optString("text", "")).replaceAll("\\s+", " ").trim();
                    return text.isEmpty() ? "[文字消息]" : (text.length() > 100 ? text.substring(0, 100) + "…" : text);
                case "image":
                    return mentionPrefix.toString() + "[图片]";
                case "file":
                    String fname = part.optString("name", "");
                    return mentionPrefix.toString() + (fname.isEmpty() ? "[文件]" : "[文件] " + fname);
                case "voice":
                    String transcript = part.optString("transcript", "").trim();
                    return mentionPrefix.toString() + (transcript.isEmpty() || "null".equals(transcript) ? "[语音]" : "[语音] " + transcript);
                case "sticker":
                    String label = part.optString("label", "").trim();
                    return mentionPrefix.toString() + (label.isEmpty() ? "[表情]" : "[表情] " + label);
                case "notice":
                    return part.optString("text", "[系统提示]");
                default:
                    break;
            }
        }
        String fallback = mentionPrefix.toString().trim();
        return fallback.isEmpty() ? "[新消息]" : fallback;
    }

    private void showMessageNotification(String roomId, String title, String body) {
        try {
            NotificationManager nm = (NotificationManager) getSystemService(Context.NOTIFICATION_SERVICE);
            if (nm == null) {
                diagPrefs(this).edit().putString("last_notify_error", "nm_null").apply();
                return;
            }

            // Brief wake lock so lockscreen notification lights up reliably on OEM ROMs.
            acquireWakeLock(this, "agentchat:msg");
            pulseScreenWakeIfOff(this);

            Intent tapIntent = new Intent(this, MainActivity.class);
            tapIntent.addFlags(Intent.FLAG_ACTIVITY_SINGLE_TOP | Intent.FLAG_ACTIVITY_CLEAR_TOP);
            if (roomId != null && !roomId.isEmpty()) {
                tapIntent.putExtra(EXTRA_ROOM_ID, roomId);
            }
            int notifyId = computeRoomNotificationId(roomId);
            PendingIntent pi = PendingIntent.getActivity(
                this,
                notifyId,
                tapIntent,
                PendingIntent.FLAG_UPDATE_CURRENT | PendingIntent.FLAG_IMMUTABLE
            );

            NotificationCompat.Builder builder = new NotificationCompat.Builder(this, CHANNEL_MESSAGES)
                .setSmallIcon(R.drawable.ic_stat_agentchat)
                .setColor(NOTIFICATION_ACCENT_COLOR)
                .setContentTitle(title)
                .setContentText(body)
                .setTicker(title + ": " + body)
                .setStyle(new NotificationCompat.BigTextStyle().bigText(body))
                .setPriority(NotificationCompat.PRIORITY_HIGH)
                .setCategory(NotificationCompat.CATEGORY_MESSAGE)
                .setDefaults(NotificationCompat.DEFAULT_ALL)
                .setVisibility(Notification.VISIBILITY_PUBLIC)
                .setWhen(System.currentTimeMillis())
                .setShowWhen(true)
                .setOnlyAlertOnce(false)
                .setAutoCancel(true)
                .setContentIntent(pi);
            Bitmap largeIcon = getNotificationLargeIcon(this);
            if (largeIcon != null) {
                builder.setLargeIcon(largeIcon);
            }
            Notification notification = builder.build();

            nm.notify(notifyId, notification);
            diagPrefs(this).edit()
                .putLong("last_notify_at", System.currentTimeMillis())
                .putInt("last_notify_id", notifyId)
                .putString("last_notify_error", "")
                .apply();
            recordDiagEvent(this, "notify_ok", "id=" + notifyId + " room=" + roomId);
        } catch (Exception e) {
            String err = safeMsg(e);
            diagPrefs(this).edit().putString("last_notify_error", err).apply();
            recordDiagEvent(this, "notify_err", err);
        }
    }

    private void registerNetworkCallback() {
        try {
            connectivityManager = (ConnectivityManager) getSystemService(Context.CONNECTIVITY_SERVICE);
            if (connectivityManager == null) return;
            networkCallback = new ConnectivityManager.NetworkCallback() {
                @Override
                public void onAvailable(@NonNull Network network) {
                    handler.post(() -> {
                        if (destroyed || authRejected) return;
                        if (webSocket == null) {
                            backoffMs = MIN_BACKOFF_MS;
                            connectIfNeeded();
                        } else {
                            probeHealthOnResume();
                        }
                    });
                }
            };
            connectivityManager.registerNetworkCallback(new NetworkRequest.Builder().build(), networkCallback);
        } catch (Exception ignored) {
        }
    }

    private void unregisterNetworkCallback() {
        if (connectivityManager != null && networkCallback != null) {
            try {
                connectivityManager.unregisterNetworkCallback(networkCallback);
            } catch (Exception ignored) {
            }
            networkCallback = null;
        }
    }
}

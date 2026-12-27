package com.agentchat.mobile;

import android.content.Context;
import android.content.SharedPreferences;

public final class SessionStore {
    private static final String PREF_NAME = "agentchat_native_session";
    private static final String KEY_SERVER_URL = "server_url";
    private static final String KEY_TOKEN = "bearer_token";
    private static final String KEY_PRINCIPAL_ID = "principal_id";

    public static volatile boolean isAppInForeground = false;
    public static volatile String activeRoomId = "";

    private SessionStore() {}

    private static SharedPreferences prefs(Context ctx) {
        return ctx.getApplicationContext().getSharedPreferences(PREF_NAME, Context.MODE_PRIVATE);
    }

    public static void save(Context ctx, String serverUrl, String token, String principalId) {
        prefs(ctx).edit()
            .putString(KEY_SERVER_URL, serverUrl != null ? serverUrl.trim() : "")
            .putString(KEY_TOKEN, token != null ? token.trim() : "")
            .putString(KEY_PRINCIPAL_ID, principalId != null && !principalId.isEmpty() ? principalId.trim() : "owner")
            .apply();
    }

    public static void clear(Context ctx) {
        prefs(ctx).edit()
            .remove(KEY_SERVER_URL)
            .remove(KEY_TOKEN)
            .remove(KEY_PRINCIPAL_ID)
            .apply();
    }

    public static String getServerUrl(Context ctx) {
        return prefs(ctx).getString(KEY_SERVER_URL, "");
    }

    public static String getToken(Context ctx) {
        return prefs(ctx).getString(KEY_TOKEN, "");
    }

    public static String getPrincipalId(Context ctx) {
        return prefs(ctx).getString(KEY_PRINCIPAL_ID, "owner");
    }

    public static boolean hasCredentials(Context ctx) {
        String s = getServerUrl(ctx);
        String t = getToken(ctx);
        return s != null && !s.isEmpty() && t != null && !t.isEmpty();
    }
}

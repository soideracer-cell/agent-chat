package com.agentchat.mobile;

import android.content.BroadcastReceiver;
import android.content.Context;
import android.content.Intent;

public class BootReceiver extends BroadcastReceiver {
    @Override
    public void onReceive(Context context, Intent intent) {
        if (intent == null || !Intent.ACTION_BOOT_COMPLETED.equals(intent.getAction())) {
            return;
        }
        if (SessionStore.hasCredentials(context)) {
            try {
                WsForegroundService.startService(context);
            } catch (Exception ignored) {
                // Android 12+ may restrict background FGS start until user opens app once.
            }
        }
    }
}

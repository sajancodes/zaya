package com.zaya.companion.service

import android.content.BroadcastReceiver
import android.content.Context
import android.content.Intent

/** After a phone reboot the pairing survives in the Keystore, but nothing
 *  restarted the runtime. Re-start the (already start-guarded) service so
 *  the companion reconnects on its own; on Android versions that refuse
 *  background foreground-service starts this is a harmless no-op. */
class BootReceiver : BroadcastReceiver() {
    override fun onReceive(context: Context, intent: Intent?) {
        if (intent?.action == Intent.ACTION_BOOT_COMPLETED) {
            ZayaService.ensureRunning(context)
        }
    }
}

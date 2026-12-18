package com.remotehand.agent

import android.app.Notification
import android.app.NotificationChannel
import android.app.NotificationManager
import android.app.PendingIntent
import android.app.Service
import android.content.BroadcastReceiver
import android.content.Context
import android.content.Intent
import android.content.pm.ServiceInfo
import android.os.Build
import android.os.IBinder
import android.util.Log
import androidx.core.app.NotificationCompat
import androidx.core.content.ContextCompat
import kotlinx.coroutines.Job
import kotlinx.coroutines.flow.collectLatest
import kotlinx.coroutines.launch

/** Foreground service that keeps the WebSocket to the server alive. */
class AgentService : Service() {
    private var watcher: Job? = null

    override fun onBind(intent: Intent?): IBinder? = null

    override fun onCreate() {
        super.onCreate()
        createChannel(this)
        val n = notification(this, "Starting…")
        if (Build.VERSION.SDK_INT >= 34) {
            startForeground(NOTIFICATION_ID, n, ServiceInfo.FOREGROUND_SERVICE_TYPE_SPECIAL_USE)
        } else {
            startForeground(NOTIFICATION_ID, n)
        }
        val agent = Agent.get(this)
        watcher = agent.scope.launch {
            agent.connection.state.collectLatest { s ->
                val text = when (s.status) {
                    LinkStatus.CONNECTED -> "Connected to server"
                    LinkStatus.CONNECTING -> "Connecting…"
                    LinkStatus.AUTH_FAILED -> "Server rejected the device token"
                    LinkStatus.NOT_CONFIGURED -> "Not configured – open the app"
                    LinkStatus.DISCONNECTED -> "Disconnected – retrying" + (s.detail?.let { " ($it)" } ?: "")
                }
                getSystemService(NotificationManager::class.java)
                    .notify(NOTIFICATION_ID, notification(this@AgentService, text))
            }
        }
    }

    override fun onStartCommand(intent: Intent?, flags: Int, startId: Int): Int {
        if (intent?.action == ACTION_STOP) {
            Agent.get(this).connection.stop()
            stopSelf()
            return START_NOT_STICKY
        }
        Agent.get(this).connection.start()
        return START_STICKY
    }

    override fun onDestroy() {
        watcher?.cancel()
        super.onDestroy()
    }

    companion object {
        private const val TAG = "RH.Service"
        private const val CHANNEL_ID = "agent"
        private const val NOTIFICATION_ID = 1
        private const val ACTION_STOP = "com.remotehand.agent.STOP"

        fun start(context: Context) {
            try {
                ContextCompat.startForegroundService(context, Intent(context, AgentService::class.java))
            } catch (e: Exception) {
                // e.g. ForegroundServiceStartNotAllowedException when started from the background.
                Log.w(TAG, "could not start the agent service", e)
            }
        }

        fun stop(context: Context) {
            context.startService(Intent(context, AgentService::class.java).setAction(ACTION_STOP))
        }

        private fun createChannel(context: Context) {
            val ch = NotificationChannel(CHANNEL_ID, "Agent connection", NotificationManager.IMPORTANCE_LOW)
            ch.description = "Shows whether RemoteHand is connected to your server"
            context.getSystemService(NotificationManager::class.java).createNotificationChannel(ch)
        }

        private fun notification(context: Context, text: String): Notification {
            val open = PendingIntent.getActivity(
                context, 0, Intent(context, MainActivity::class.java),
                PendingIntent.FLAG_IMMUTABLE or PendingIntent.FLAG_UPDATE_CURRENT
            )
            return NotificationCompat.Builder(context, CHANNEL_ID)
                .setSmallIcon(R.drawable.ic_stat_hand)
                .setContentTitle("RemoteHand")
                .setContentText(text)
                .setOngoing(true)
                .setOnlyAlertOnce(true)
                .setContentIntent(open)
                .setForegroundServiceBehavior(NotificationCompat.FOREGROUND_SERVICE_IMMEDIATE)
                .build()
        }
    }
}

/** Starts the agent after a reboot or an app update. */
class BootReceiver : BroadcastReceiver() {
    override fun onReceive(context: Context, intent: Intent) {
        when (intent.action) {
            Intent.ACTION_BOOT_COMPLETED,
            Intent.ACTION_MY_PACKAGE_REPLACED,
            "android.intent.action.QUICKBOOT_POWERON" -> {
                if (Prefs(context).enabled) AgentService.start(context)
            }
        }
    }
}

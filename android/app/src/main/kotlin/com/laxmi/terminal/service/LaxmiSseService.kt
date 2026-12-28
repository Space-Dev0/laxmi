package com.laxmi.terminal.service

import android.app.Service
import android.content.Context
import android.content.Intent
import android.content.pm.ServiceInfo
import android.os.Build
import android.os.IBinder
import android.os.PowerManager
import com.laxmi.terminal.data.LaxmiApiClient
import com.laxmi.terminal.data.SecurePrefs
import com.laxmi.terminal.model.BotEvent
import kotlinx.coroutines.CoroutineScope
import kotlinx.coroutines.Dispatchers
import kotlinx.coroutines.Job
import kotlinx.coroutines.SupervisorJob
import kotlinx.coroutines.cancel
import kotlinx.coroutines.delay
import kotlinx.coroutines.isActive
import kotlinx.coroutines.launch
import okhttp3.sse.EventSource

class LaxmiSseService : Service() {
    private val scope = CoroutineScope(SupervisorJob() + Dispatchers.IO)
    private lateinit var prefs: SecurePrefs
    private val api = LaxmiApiClient()
    private var sse: EventSource? = null
    private var reconnectJob: Job? = null
    private var wakeLock: PowerManager.WakeLock? = null
    @Volatile
    private var isStopping: Boolean = false

    override fun onCreate() {
        super.onCreate()
        isStopping = false
        prefs = SecurePrefs(applicationContext)
        NotificationHelper.ensureChannels(this)
        val pm = getSystemService(Context.POWER_SERVICE) as PowerManager
        wakeLock = pm.newWakeLock(PowerManager.PARTIAL_WAKE_LOCK, "Laxmi::SseMonitor").apply {
            setReferenceCounted(false)
            acquire(6 * 60 * 60 * 1000L)
        }
    }

    override fun onStartCommand(intent: Intent?, flags: Int, startId: Int): Int {
        if (intent?.action == ACTION_DISCONNECT) {
            stopAndClearNotification()
            stopSelf()
            return START_NOT_STICKY
        }
        isStopping = false
        val notif = NotificationHelper.buildServiceNotification(this, "Connecting to Laxmi backend…")
        if (Build.VERSION.SDK_INT >= Build.VERSION_CODES.Q) {
            startForeground(
                NotificationHelper.FOREGROUND_NOTIFICATION_ID,
                notif,
                ServiceInfo.FOREGROUND_SERVICE_TYPE_DATA_SYNC,
            )
        } else {
            startForeground(NotificationHelper.FOREGROUND_NOTIFICATION_ID, notif)
        }
        startMonitorLoop()
        return START_STICKY
    }

    private fun startMonitorLoop() {
        reconnectJob?.cancel()
        reconnectJob = scope.launch {
            var backoffMs = 1_500L
            while (isActive && !isStopping && prefs.sseMonitorEnabled) {
                val url = prefs.serverUrl
                val token = prefs.apiToken
                if (url.isBlank()) {
                    delay(5_000L)
                    continue
                }
                // Catch up any missed trade events since last notified ID
                api.getEventsSince(url, token, prefs.lastNotifiedEventId).onSuccess { res ->
                    res.events.sortedBy { it.id ?: 0L }.forEach { ev ->
                        handleBotEvent(ev)
                    }
                }
                if (isStopping || !prefs.sseMonitorEnabled) break

                var disconnected = false
                sse?.cancel()
                sse = api.openSseStream(
                    baseUrl = url,
                    token = token,
                    symbols = listOf("NIFTY"),
                    onEvent = { dataJson, _ ->
                        if (isStopping) return@openSseStream
                        try {
                            val ev = api.json.decodeFromString<BotEvent>(dataJson)
                            handleBotEvent(ev)
                        } catch (_: Exception) {
                            // Ignore tick/snapshot frames that don't match trade.executed
                        }
                    },
                    onStateChange = { connected, err ->
                        if (isStopping || !prefs.sseMonitorEnabled) {
                            disconnected = true
                            return@openSseStream
                        }
                        val msg = if (connected) {
                            backoffMs = 1_500L
                            "Live SSE connected ($url)"
                        } else {
                            disconnected = true
                            "Reconnecting SSE (${err ?: "closed"})…"
                        }
                        val nm = getSystemService(Context.NOTIFICATION_SERVICE) as android.app.NotificationManager
                        nm.notify(
                            NotificationHelper.FOREGROUND_NOTIFICATION_ID,
                            NotificationHelper.buildServiceNotification(this@LaxmiSseService, msg),
                        )
                        if (isStopping) {
                            nm.cancel(NotificationHelper.FOREGROUND_NOTIFICATION_ID)
                        }
                    },
                )

                while (isActive && !isStopping && !disconnected && prefs.sseMonitorEnabled) {
                    delay(2_000L)
                }
                sse?.cancel()
                sse = null
                if (isStopping || !prefs.sseMonitorEnabled) break
                delay(backoffMs)
                backoffMs = (backoffMs * 2).coerceAtMost(30_000L)
            }
        }
    }

    private fun handleBotEvent(ev: BotEvent) {
        val eid = ev.id ?: return
        synchronized(prefs) {
            if (eid <= prefs.lastNotifiedEventId) return
            prefs.lastNotifiedEventId = eid
        }
        if (ev.type == "auth.required") {
            NotificationHelper.notifyAuthRequired(
                applicationContext,
                ev.reason ?: "Daily mStock OTP required to connect live quotes & orders.",
            )
            return
        }
        if (ev.type == "order.halted") {
            NotificationHelper.notifyOrderHalted(
                applicationContext,
                ev.reason ?: "Automated broker order halted after repeated rejections. Check Dashboard.",
            )
            return
        }
        if (ev.type != "trade.executed") return
        val trade = ev.trade ?: return
        NotificationHelper.notifyTrade(applicationContext, trade, eid)
    }

    private fun stopAndClearNotification() {
        isStopping = true
        reconnectJob?.cancel()
        reconnectJob = null
        sse?.cancel()
        sse = null
        api.closeConnections()
        if (wakeLock?.isHeld == true) {
            runCatching { wakeLock?.release() }
        }
        if (Build.VERSION.SDK_INT >= Build.VERSION_CODES.N) {
            runCatching { stopForeground(STOP_FOREGROUND_REMOVE) }
        } else {
            @Suppress("DEPRECATION")
            runCatching { stopForeground(true) }
        }
        val nm = getSystemService(Context.NOTIFICATION_SERVICE) as android.app.NotificationManager
        nm.cancel(NotificationHelper.FOREGROUND_NOTIFICATION_ID)
    }

    override fun onDestroy() {
        stopAndClearNotification()
        scope.cancel()
        super.onDestroy()
    }

    override fun onBind(intent: Intent?): IBinder? = null

    companion object {
        const val ACTION_DISCONNECT = "com.laxmi.terminal.action.DISCONNECT"

        fun start(context: Context) {
            val intent = Intent(context, LaxmiSseService::class.java)
            if (Build.VERSION.SDK_INT >= Build.VERSION_CODES.O) {
                context.startForegroundService(intent)
            } else {
                context.startService(intent)
            }
        }

        fun stop(context: Context) {
            val nm = context.getSystemService(Context.NOTIFICATION_SERVICE) as android.app.NotificationManager
            nm.cancel(NotificationHelper.FOREGROUND_NOTIFICATION_ID)
            context.stopService(Intent(context, LaxmiSseService::class.java))
        }

        fun disconnect(context: Context) {
            stop(context)
        }
    }
}

package com.laxmi.terminal.service

import android.Manifest
import android.app.NotificationChannel
import android.app.NotificationManager
import android.app.PendingIntent
import android.content.Context
import android.content.Intent
import android.content.pm.PackageManager
import android.os.Build
import androidx.core.app.NotificationCompat
import androidx.core.app.NotificationManagerCompat
import androidx.core.content.ContextCompat
import com.laxmi.terminal.MainActivity
import com.laxmi.terminal.model.TradeMarker
import java.util.Locale

object NotificationHelper {
    const val CHANNEL_SERVICE = "laxmi_service_channel"
    const val CHANNEL_TRADES = "laxmi_trades_channel"
    const val FOREGROUND_NOTIFICATION_ID = 1001
    const val AUTH_NOTIFICATION_ID = 1002
    const val HALTED_NOTIFICATION_ID = 1003
    const val EXTRA_CHART_SYMBOL = "extra_chart_symbol"
    const val EXTRA_OPEN_OTP = "extra_open_otp"

    fun ensureChannels(context: Context) {
        val nm = context.getSystemService(Context.NOTIFICATION_SERVICE) as NotificationManager
        val svcChan = NotificationChannel(
            CHANNEL_SERVICE,
            "Laxmi SSE Monitor",
            NotificationManager.IMPORTANCE_LOW,
        ).apply {
            description = "Keeps live SSE connection open for instant bot trade notifications"
            setShowBadge(false)
        }
        val tradeChan = NotificationChannel(
            CHANNEL_TRADES,
            "Bot Buy/Sell Executions",
            NotificationManager.IMPORTANCE_HIGH,
        ).apply {
            description = "Instant alerts whenever Laxmi executes a BUY or SELL leg"
            enableVibration(true)
            enableLights(true)
        }
        nm.createNotificationChannel(svcChan)
        nm.createNotificationChannel(tradeChan)
    }

    fun buildServiceNotification(context: Context, statusText: String) =
        NotificationCompat.Builder(context, CHANNEL_SERVICE)
            .setSmallIcon(android.R.drawable.stat_notify_sync)
            .setContentTitle("Laxmi Bot Monitor")
            .setContentText(statusText)
            .setOngoing(true)
            .setOnlyAlertOnce(true)
            .setContentIntent(
                PendingIntent.getActivity(
                    context,
                    0,
                    Intent(context, MainActivity::class.java),
                    PendingIntent.FLAG_UPDATE_CURRENT or PendingIntent.FLAG_IMMUTABLE,
                ),
            )
            .build()

    fun notifyTrade(context: Context, trade: TradeMarker, eventId: Long) {
        if (Build.VERSION.SDK_INT >= Build.VERSION_CODES.TIRAMISU) {
            val granted = ContextCompat.checkSelfPermission(
                context,
                Manifest.permission.POST_NOTIFICATIONS,
            ) == PackageManager.PERMISSION_GRANTED
            if (!granted) return
        }
        ensureChannels(context)

        val sideTag = trade.side.uppercase(Locale.US)
        val title = "BOT $sideTag • ${trade.strategy} ${trade.tradingsymbol}"
        val pnlText = trade.realizedPnl?.let {
            val sign = if (it >= 0) "+" else ""
            " • P&L ₹$sign${String.format(Locale.US, "%.2f", it)}"
        } ?: ""
        val body = "${trade.quantity} qty @ ₹${String.format(Locale.US, "%.2f", trade.price)} (${trade.reason})$pnlText"

        val openIntent = Intent(context, MainActivity::class.java).apply {
            flags = Intent.FLAG_ACTIVITY_SINGLE_TOP or Intent.FLAG_ACTIVITY_CLEAR_TOP
            putExtra(EXTRA_CHART_SYMBOL, trade.symbol)
        }
        val pi = PendingIntent.getActivity(
            context,
            (eventId % Int.MAX_VALUE).toInt(),
            openIntent,
            PendingIntent.FLAG_UPDATE_CURRENT or PendingIntent.FLAG_IMMUTABLE,
        )

        val notif = NotificationCompat.Builder(context, CHANNEL_TRADES)
            .setSmallIcon(android.R.drawable.ic_dialog_info)
            .setContentTitle(title)
            .setContentText(body)
            .setStyle(NotificationCompat.BigTextStyle().bigText(body))
            .setPriority(NotificationCompat.PRIORITY_HIGH)
            .setCategory(NotificationCompat.CATEGORY_STATUS)
            .setAutoCancel(true)
            .setContentIntent(pi)
            .build()

        NotificationManagerCompat.from(context).notify(
            2000 + (eventId % 10000).toInt(),
            notif,
        )
    }

    fun notifyAuthRequired(context: Context, reason: String) {
        if (Build.VERSION.SDK_INT >= Build.VERSION_CODES.TIRAMISU) {
            val granted = ContextCompat.checkSelfPermission(
                context,
                Manifest.permission.POST_NOTIFICATIONS,
            ) == PackageManager.PERMISSION_GRANTED
            if (!granted) return
        }
        ensureChannels(context)
        val openIntent = Intent(context, MainActivity::class.java).apply {
            flags = Intent.FLAG_ACTIVITY_SINGLE_TOP or Intent.FLAG_ACTIVITY_CLEAR_TOP
            putExtra(EXTRA_OPEN_OTP, true)
        }
        val pi = PendingIntent.getActivity(
            context,
            AUTH_NOTIFICATION_ID,
            openIntent,
            PendingIntent.FLAG_UPDATE_CURRENT or PendingIntent.FLAG_IMMUTABLE,
        )
        val notif = NotificationCompat.Builder(context, CHANNEL_TRADES)
            .setSmallIcon(android.R.drawable.ic_lock_idle_lock)
            .setContentTitle("Laxmi: mStock OTP Verification Required")
            .setContentText(reason)
            .setPriority(NotificationCompat.PRIORITY_HIGH)
            .setAutoCancel(true)
            .setContentIntent(pi)
            .build()
        NotificationManagerCompat.from(context).notify(AUTH_NOTIFICATION_ID, notif)
    }

    fun notifyOrderHalted(context: Context, reason: String) {
        if (Build.VERSION.SDK_INT >= Build.VERSION_CODES.TIRAMISU) {
            val granted = ContextCompat.checkSelfPermission(
                context,
                Manifest.permission.POST_NOTIFICATIONS,
            ) == PackageManager.PERMISSION_GRANTED
            if (!granted) return
        }
        ensureChannels(context)
        val openIntent = Intent(context, MainActivity::class.java).apply {
            flags = Intent.FLAG_ACTIVITY_SINGLE_TOP or Intent.FLAG_ACTIVITY_CLEAR_TOP
        }
        val pi = PendingIntent.getActivity(
            context,
            HALTED_NOTIFICATION_ID,
            openIntent,
            PendingIntent.FLAG_UPDATE_CURRENT or PendingIntent.FLAG_IMMUTABLE,
        )
        val notif = NotificationCompat.Builder(context, CHANNEL_TRADES)
            .setSmallIcon(android.R.drawable.stat_notify_error)
            .setContentTitle("Laxmi: Automated Order Halted")
            .setContentText(reason)
            .setStyle(NotificationCompat.BigTextStyle().bigText(reason))
            .setPriority(NotificationCompat.PRIORITY_HIGH)
            .setAutoCancel(true)
            .setContentIntent(pi)
            .build()
        NotificationManagerCompat.from(context).notify(HALTED_NOTIFICATION_ID, notif)
    }
}

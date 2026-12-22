package com.laxmi.terminal.ui.screens

import androidx.compose.foundation.clickable
import androidx.compose.foundation.layout.Arrangement
import androidx.compose.foundation.layout.Column
import androidx.compose.foundation.layout.Row
import androidx.compose.foundation.layout.Spacer
import androidx.compose.foundation.layout.fillMaxSize
import androidx.compose.foundation.layout.fillMaxWidth
import androidx.compose.foundation.layout.height
import androidx.compose.foundation.layout.padding
import androidx.compose.foundation.lazy.LazyColumn
import androidx.compose.foundation.lazy.items
import androidx.compose.foundation.text.KeyboardOptions
import androidx.compose.material3.Button
import androidx.compose.material3.Card
import androidx.compose.material3.MaterialTheme
import androidx.compose.material3.OutlinedButton
import androidx.compose.material3.OutlinedTextField
import androidx.compose.material3.Switch
import androidx.compose.material3.Text
import androidx.compose.runtime.Composable
import androidx.compose.runtime.getValue
import androidx.compose.runtime.mutableStateOf
import androidx.compose.runtime.remember
import androidx.compose.runtime.setValue
import androidx.compose.ui.Alignment
import androidx.compose.ui.Modifier
import androidx.compose.ui.graphics.Color
import androidx.compose.ui.text.font.FontFamily
import androidx.compose.ui.text.font.FontWeight
import androidx.compose.ui.text.input.KeyboardType
import androidx.compose.ui.text.input.PasswordVisualTransformation
import androidx.compose.ui.unit.dp
import com.laxmi.terminal.ui.LaxmiUiState
import com.laxmi.terminal.ui.LaxmiViewModel
import java.util.Locale

private val Green = Color(0xFF10B981)
private val Red = Color(0xFFEF4444)

@Composable
fun AlertsScreen(
    state: LaxmiUiState,
    vm: LaxmiViewModel,
    modifier: Modifier = Modifier,
) {
    var urlDraft by remember(state.serverUrl) { mutableStateOf(state.serverUrl) }
    var tokenDraft by remember(state.apiToken) { mutableStateOf(state.apiToken) }
    var sseEnabled by remember(state.sseServiceEnabled) { mutableStateOf(state.sseServiceEnabled) }
    var otpDraft by remember { mutableStateOf("") }
    var cookieDraft by remember { mutableStateOf("") }

    LazyColumn(
        modifier = modifier
            .fillMaxSize()
            .padding(horizontal = 12.dp),
        verticalArrangement = Arrangement.spacedBy(10.dp),
    ) {
        item { Spacer(Modifier.height(4.dp)) }

        // OCI Server Connection + Foreground SSE Service
        item {
            Card(modifier = Modifier.fillMaxWidth()) {
                Column(modifier = Modifier.padding(12.dp), verticalArrangement = Arrangement.spacedBy(8.dp)) {
                    Text("OCI Backend & Notifications", style = MaterialTheme.typography.titleMedium, fontWeight = FontWeight.SemiBold)
                    Text(
                        "Server URL (e.g. https://<ip>.sslip.io)",
                        style = MaterialTheme.typography.labelMedium,
                        color = MaterialTheme.colorScheme.onSurfaceVariant,
                    )
                    OutlinedTextField(
                        value = urlDraft,
                        onValueChange = { urlDraft = it },
                        singleLine = true,
                        modifier = Modifier.fillMaxWidth(),
                    )
                    Text(
                        "Bearer API Token",
                        style = MaterialTheme.typography.labelMedium,
                        color = MaterialTheme.colorScheme.onSurfaceVariant,
                    )
                    OutlinedTextField(
                        value = tokenDraft,
                        onValueChange = { tokenDraft = it },
                        singleLine = true,
                        visualTransformation = PasswordVisualTransformation(),
                        modifier = Modifier.fillMaxWidth(),
                    )
                    Row(
                        modifier = Modifier.fillMaxWidth(),
                        horizontalArrangement = Arrangement.SpaceBetween,
                        verticalAlignment = Alignment.CenterVertically,
                    ) {
                        Column(modifier = Modifier.weight(1f).padding(end = 10.dp)) {
                            Text("Background SSE Notification Service", style = MaterialTheme.typography.bodyMedium)
                            Text(
                                "Instant Buy/Sell push alerts even while app is minimized.",
                                style = MaterialTheme.typography.bodySmall,
                                color = MaterialTheme.colorScheme.onSurfaceVariant,
                            )
                        }
                        Switch(checked = sseEnabled, onCheckedChange = { sseEnabled = it })
                    }
                    Button(
                        onClick = { vm.saveConnectionSettings(urlDraft, tokenDraft, sseEnabled) },
                        modifier = Modifier.fillMaxWidth(),
                    ) {
                        Text("Save & Connect")
                    }
                }
            }
        }

        // Daily mStock OTP & Chartink Session
        item {
            Card(modifier = Modifier.fillMaxWidth()) {
                Column(modifier = Modifier.padding(12.dp), verticalArrangement = Arrangement.spacedBy(8.dp)) {
                    Text(
                        "Broker Auth (${state.health?.brokerAuthState ?: "UNKNOWN"})",
                        style = MaterialTheme.typography.titleMedium,
                        fontWeight = FontWeight.SemiBold,
                    )
                    OutlinedButton(
                        onClick = { vm.requestOtp() },
                        enabled = !state.isBusy,
                        modifier = Modifier.fillMaxWidth(),
                    ) {
                        Text("Send OTP to Mobile", maxLines = 1, softWrap = false)
                    }
                    Text(
                        "OTP / TOTP",
                        style = MaterialTheme.typography.labelMedium,
                        color = MaterialTheme.colorScheme.onSurfaceVariant,
                    )
                    Row(
                        modifier = Modifier.fillMaxWidth(),
                        horizontalArrangement = Arrangement.spacedBy(8.dp),
                        verticalAlignment = Alignment.CenterVertically,
                    ) {
                        OutlinedTextField(
                            value = otpDraft,
                            onValueChange = { otpDraft = it.trim() },
                            placeholder = { Text("6-digit OTP") },
                            singleLine = true,
                            keyboardOptions = KeyboardOptions(keyboardType = KeyboardType.Number),
                            modifier = Modifier.weight(1f),
                        )
                        Button(
                            onClick = {
                                vm.verifyOtp(otpDraft)
                                otpDraft = ""
                            },
                            enabled = !state.isBusy && otpDraft.isNotBlank(),
                        ) {
                            Text("Verify", maxLines = 1, softWrap = false)
                        }
                    }
                    Text(
                        "Chartink ci_session cookie",
                        style = MaterialTheme.typography.labelMedium,
                        color = MaterialTheme.colorScheme.onSurfaceVariant,
                    )
                    OutlinedTextField(
                        value = cookieDraft,
                        onValueChange = { cookieDraft = it },
                        placeholder = { Text("Paste cookie value") },
                        singleLine = true,
                        modifier = Modifier.fillMaxWidth(),
                    )
                    OutlinedButton(
                        onClick = {
                            vm.updateChartinkCookie(cookieDraft)
                            cookieDraft = ""
                        },
                        enabled = !state.isBusy && cookieDraft.isNotBlank(),
                        modifier = Modifier.fillMaxWidth(),
                    ) {
                        Text("Update Chartink Cookie", maxLines = 1, softWrap = false)
                    }
                }
            }
        }

        // Trade Execution Notifications Feed
        item {
            Text(
                "Bot Buy/Sell Notifications (${state.recentEvents.size})",
                style = MaterialTheme.typography.titleMedium,
                fontWeight = FontWeight.SemiBold,
            )
        }

        if (state.recentEvents.isEmpty()) {
            item {
                Card(modifier = Modifier.fillMaxWidth()) {
                    Text(
                        "No bot buy/sell events recorded yet today.",
                        modifier = Modifier.padding(12.dp),
                        style = MaterialTheme.typography.bodySmall,
                    )
                }
            }
        } else {
            items(state.recentEvents, key = { it.id ?: it.tsMs }) { ev ->
                val trade = ev.trade ?: return@items
                val isBuy = trade.side.equals("BUY", ignoreCase = true)
                Card(
                    modifier = Modifier
                        .fillMaxWidth()
                        .clickable { vm.openChartForSymbol(trade.symbol) },
                ) {
                    Column(modifier = Modifier.padding(10.dp), verticalArrangement = Arrangement.spacedBy(2.dp)) {
                        Row(
                            modifier = Modifier.fillMaxWidth(),
                            horizontalArrangement = Arrangement.SpaceBetween,
                            verticalAlignment = Alignment.CenterVertically,
                        ) {
                            Text(
                                "${if (isBuy) "▲ BUY" else "▼ SELL"} • [${trade.strategy}] ${trade.tradingsymbol}",
                                color = if (isBuy) Green else Red,
                                fontWeight = FontWeight.Bold,
                                modifier = Modifier.weight(1f).padding(end = 8.dp),
                            )
                            Text(
                                trade.mode,
                                style = MaterialTheme.typography.labelSmall,
                                maxLines = 1,
                                softWrap = false,
                            )
                        }
                        Text(
                            "${trade.quantity} qty @ ₹${String.format(Locale.US, "%.2f", trade.price)} • ${trade.reason}",
                            style = MaterialTheme.typography.bodySmall,
                            fontFamily = FontFamily.Monospace,
                        )
                        trade.realizedPnl?.let { pnl ->
                            Text(
                                "Realized P&L: ₹${String.format(Locale.US, "%+.2f", pnl)}",
                                color = if (pnl >= 0) Green else Red,
                                style = MaterialTheme.typography.labelMedium,
                                fontFamily = FontFamily.Monospace,
                            )
                        }
                    }
                }
            }
        }

        // Closed Trades History
        val closed = state.health?.closedTrades.orEmpty()
        if (closed.isNotEmpty()) {
            item {
                Text(
                    "Closed Legs (${closed.size})",
                    style = MaterialTheme.typography.titleMedium,
                    fontWeight = FontWeight.SemiBold,
                )
            }
            items(closed.take(25)) { c ->
                Card(modifier = Modifier.fillMaxWidth()) {
                    Row(
                        modifier = Modifier
                            .fillMaxWidth()
                            .padding(10.dp),
                        horizontalArrangement = Arrangement.SpaceBetween,
                        verticalAlignment = Alignment.CenterVertically,
                    ) {
                        Column(modifier = Modifier.weight(1f).padding(end = 8.dp)) {
                            Text("${c.symbolName} (${c.side} x${c.quantity})", fontWeight = FontWeight.Medium)
                            Text(
                                "Entry ₹${String.format(Locale.US, "%.2f", c.entryPrice)} → Exit ₹${String.format(Locale.US, "%.2f", c.exitPrice)}",
                                style = MaterialTheme.typography.bodySmall,
                                fontFamily = FontFamily.Monospace,
                            )
                        }
                        Text(
                            "₹${String.format(Locale.US, "%+.2f", c.realizedPnl)}",
                            color = if (c.realizedPnl >= 0) Green else Red,
                            fontWeight = FontWeight.Bold,
                            fontFamily = FontFamily.Monospace,
                            maxLines = 1,
                            softWrap = false,
                        )
                    }
                }
            }
        }

        item { Spacer(Modifier.height(12.dp)) }
    }
}

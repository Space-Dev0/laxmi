package com.laxmi.terminal.ui.screens

import androidx.compose.foundation.clickable
import androidx.compose.foundation.layout.Arrangement
import androidx.compose.foundation.layout.Column
import androidx.compose.foundation.layout.ExperimentalLayoutApi
import androidx.compose.foundation.layout.FlowRow
import androidx.compose.foundation.layout.Row
import androidx.compose.foundation.layout.Spacer
import androidx.compose.foundation.layout.fillMaxSize
import androidx.compose.foundation.layout.fillMaxWidth
import androidx.compose.foundation.layout.height
import androidx.compose.foundation.layout.padding
import androidx.compose.foundation.layout.width
import androidx.compose.foundation.lazy.LazyColumn
import androidx.compose.foundation.lazy.items
import androidx.compose.foundation.text.KeyboardOptions
import androidx.compose.material3.AlertDialog
import androidx.compose.material3.AssistChip
import androidx.compose.material3.Button
import androidx.compose.material3.ButtonDefaults
import androidx.compose.material3.Card
import androidx.compose.material3.CardDefaults
import androidx.compose.material3.FilterChip
import androidx.compose.material3.MaterialTheme
import androidx.compose.material3.OutlinedButton
import androidx.compose.material3.OutlinedTextField
import androidx.compose.material3.Switch
import androidx.compose.material3.Text
import androidx.compose.material3.TextButton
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
import androidx.compose.ui.unit.dp
import com.laxmi.terminal.ui.LaxmiUiState
import com.laxmi.terminal.ui.LaxmiViewModel
import java.util.Locale

private val Green = Color(0xFF10B981)
private val Red = Color(0xFFEF4444)
private val Amber = Color(0xFFF59E0B)

@OptIn(ExperimentalLayoutApi::class)
@Composable
fun DashboardScreen(
    state: LaxmiUiState,
    vm: LaxmiViewModel,
    modifier: Modifier = Modifier,
) {
    val health = state.health
    var scripInput by remember { mutableStateOf("") }
    var lotsInput by remember { mutableStateOf("") }
    var confirmExitAll by remember { mutableStateOf(false) }
    var showOtpDialog by remember { mutableStateOf(false) }

    LazyColumn(
        modifier = modifier
            .fillMaxSize()
            .padding(horizontal = 12.dp),
        verticalArrangement = Arrangement.spacedBy(10.dp),
    ) {
        item { Spacer(Modifier.height(4.dp)) }

        // Broker OTP banner if server is awaiting daily OTP
        if (health?.brokerAuthState == "AWAITING_OTP") {
            item {
                Card(
                    colors = CardDefaults.cardColors(containerColor = Amber.copy(alpha = 0.16f)),
                    modifier = Modifier.fillMaxWidth(),
                ) {
                    Row(
                        modifier = Modifier
                            .fillMaxWidth()
                            .padding(12.dp),
                        horizontalArrangement = Arrangement.SpaceBetween,
                        verticalAlignment = Alignment.CenterVertically,
                    ) {
                        Column(modifier = Modifier.weight(1f)) {
                            Text("mStock Session Needs Daily OTP", fontWeight = FontWeight.Bold, color = Amber)
                            Text(
                                "Submit OTP from here to connect live quotes & WebSocket ticker.",
                                style = MaterialTheme.typography.bodySmall,
                            )
                        }
                        Button(onClick = { showOtpDialog = true }) {
                            Text("Enter OTP")
                        }
                    }
                }
            }
        }

        // Top Live P&L + Regime Summary Card
        item {
            Card(modifier = Modifier.fillMaxWidth()) {
                Column(modifier = Modifier.padding(12.dp), verticalArrangement = Arrangement.spacedBy(8.dp)) {
                    Row(
                        modifier = Modifier.fillMaxWidth(),
                        horizontalArrangement = Arrangement.SpaceBetween,
                        verticalAlignment = Alignment.CenterVertically,
                    ) {
                        Row(horizontalArrangement = Arrangement.spacedBy(8.dp), verticalAlignment = Alignment.CenterVertically) {
                            val isLive = health?.mode == "LIVE"
                            FilterChip(
                                selected = true,
                                onClick = { vm.setPaperMode(isLive) },
                                enabled = !state.isBusy,
                                label = { Text(health?.mode ?: "OFFLINE") },
                            )
                            val reg = health?.s1NiftyRegime
                            val regLabel = reg?.optType ?: "—"
                            Text(
                                text = "NIFTY 5m: $regLabel" + (reg?.emaFast?.let { f ->
                                    reg.emaSlow?.let { s -> " ($f / $s)" } ?: ""
                                } ?: ""),
                                style = MaterialTheme.typography.labelLarge,
                                color = when (regLabel) {
                                    "CE" -> Green
                                    "PE" -> Red
                                    else -> Amber
                                },
                            )
                        }
                        Text(
                            text = if (state.isConnected) "● LIVE" else "○ OFFLINE",
                            color = if (state.isConnected) Green else Red,
                            style = MaterialTheme.typography.labelMedium,
                        )
                    }

                    val netPnl = health?.netDayPnl ?: 0.0
                    val realized = health?.dailyRealizedPnl ?: 0.0
                    val unrealized = health?.unrealizedPnl ?: 0.0
                    Row(
                        modifier = Modifier.fillMaxWidth(),
                        horizontalArrangement = Arrangement.SpaceBetween,
                    ) {
                        Column {
                            Text("Net Day P&L", style = MaterialTheme.typography.labelSmall)
                            Text(
                                text = "₹${if (netPnl >= 0) "+" else ""}${String.format(Locale.US, "%.2f", netPnl)}",
                                color = if (netPnl >= 0) Green else Red,
                                style = MaterialTheme.typography.titleLarge,
                                fontFamily = FontFamily.Monospace,
                                fontWeight = FontWeight.Bold,
                            )
                        }
                        Column(horizontalAlignment = Alignment.End) {
                            Text(
                                "Realized: ₹${String.format(Locale.US, "%+.2f", realized)}",
                                style = MaterialTheme.typography.bodySmall,
                                fontFamily = FontFamily.Monospace,
                            )
                            Text(
                                "MTM: ₹${String.format(Locale.US, "%+.2f", unrealized)}",
                                style = MaterialTheme.typography.bodySmall,
                                fontFamily = FontFamily.Monospace,
                            )
                            val losses = health?.dailyLossesCount ?: 0
                            val maxLosses = health?.maxLossesPerDay ?: 3
                            Text(
                                "Losses: $losses/${if (maxLosses > 0) maxLosses else "∞"}" +
                                    if (health?.dailyLossCapReached == true) " [HALTED]" else "",
                                style = MaterialTheme.typography.labelSmall,
                                color = if (health?.dailyLossCapReached == true) Red else MaterialTheme.colorScheme.onSurfaceVariant,
                            )
                        }
                    }

                    Row(horizontalArrangement = Arrangement.spacedBy(8.dp)) {
                        OutlinedButton(
                            onClick = { vm.setPaused(!(health?.paused ?: false)) },
                            enabled = !state.isBusy,
                            modifier = Modifier.weight(1f),
                        ) {
                            Text(if (health?.paused == true) "Resume Bot" else "Pause Bot")
                        }
                        Button(
                            onClick = { confirmExitAll = true },
                            enabled = !state.isBusy && (health?.openCount ?: 0) > 0,
                            colors = ButtonDefaults.buttonColors(containerColor = Red),
                            modifier = Modifier.weight(1f),
                        ) {
                            Text("Exit All (${health?.openCount ?: 0})")
                        }
                    }
                }
            }
        }

        // Strategy Selection Card
        item {
            Card(modifier = Modifier.fillMaxWidth()) {
                Column(modifier = Modifier.padding(12.dp), verticalArrangement = Arrangement.spacedBy(6.dp)) {
                    Row(
                        modifier = Modifier.fillMaxWidth(),
                        horizontalArrangement = Arrangement.SpaceBetween,
                        verticalAlignment = Alignment.CenterVertically,
                    ) {
                        Text("Strategy Selection", style = MaterialTheme.typography.titleMedium, fontWeight = FontWeight.SemiBold)
                        OutlinedButton(onClick = { vm.scanNow() }, enabled = !state.isBusy) {
                            Text("Scan S1 Now")
                        }
                    }
                    listOf(
                        Triple("S1", "Strategy 1 • Auto Chartink Scanner + ADX/ATR", health?.strategies?.get("S1") ?: true),
                        Triple("S2", "Strategy 2 • ATM Option + 5m EMA Rotation", health?.strategies?.get("S2") ?: true),
                        Triple("S3", "Strategy 3 • ITM-1 Hedge + Future Rotation", health?.strategies?.get("S3") ?: true),
                        Triple("S4", "Strategy 4 • BankNifty 30m Base Breakout", health?.strategies?.get("S4") ?: true),
                    ).forEach { (sid, desc, enabled) ->
                        Row(
                            modifier = Modifier.fillMaxWidth(),
                            horizontalArrangement = Arrangement.SpaceBetween,
                            verticalAlignment = Alignment.CenterVertically,
                        ) {
                            Text(desc, style = MaterialTheme.typography.bodyMedium, modifier = Modifier.weight(1f))
                            Switch(
                                checked = enabled,
                                onCheckedChange = { vm.toggleStrategy(sid, it) },
                                enabled = !state.isBusy,
                            )
                        }
                    }

                    val candidates = health?.s1LastScanCandidates.orEmpty()
                    if (candidates.isNotEmpty()) {
                        Text(
                            "S1 Top Candidates (${health?.s1LastScanTime ?: "recent"}):",
                            style = MaterialTheme.typography.labelSmall,
                        )
                        FlowRow(horizontalArrangement = Arrangement.spacedBy(6.dp)) {
                            candidates.take(6).forEach { sym ->
                                AssistChip(
                                    onClick = {
                                        scripInput = sym
                                        vm.openChartForSymbol(sym)
                                    },
                                    label = { Text(sym) },
                                )
                            }
                        }
                    }
                }
            }
        }

        // Strategy 2 & Strategy 3 Scrip Inputs (starts automated strategy rotation on server)
        item {
            Card(modifier = Modifier.fillMaxWidth()) {
                Column(modifier = Modifier.padding(12.dp), verticalArrangement = Arrangement.spacedBy(8.dp)) {
                    Text(
                        "Start S2 / S3 Automated Strategy",
                        style = MaterialTheme.typography.titleMedium,
                        fontWeight = FontWeight.SemiBold,
                    )
                    Text(
                        "Submits a scrip to the OCI strategy engine (with automated 5m EMA rotation & hedging; no raw order tickets).",
                        style = MaterialTheme.typography.bodySmall,
                        color = MaterialTheme.colorScheme.onSurfaceVariant,
                    )
                    Row(horizontalArrangement = Arrangement.spacedBy(8.dp)) {
                        OutlinedTextField(
                            value = scripInput,
                            onValueChange = { scripInput = it.uppercase() },
                            label = { Text("Scrip (e.g. ABB, HAL)") },
                            singleLine = true,
                            modifier = Modifier.weight(1.6f),
                        )
                        OutlinedTextField(
                            value = lotsInput,
                            onValueChange = { lotsInput = it.filter { ch -> ch.isDigit() } },
                            label = { Text("Lots") },
                            singleLine = true,
                            keyboardOptions = KeyboardOptions(keyboardType = KeyboardType.Number),
                            modifier = Modifier.weight(0.8f),
                        )
                    }
                    val lotsVal = lotsInput.toIntOrNull()
                    Row(horizontalArrangement = Arrangement.spacedBy(8.dp)) {
                        Button(
                            onClick = { vm.launchStrategyInput("buy_call", scripInput, lotsVal) },
                            enabled = !state.isBusy,
                            colors = ButtonDefaults.buttonColors(containerColor = Green),
                            modifier = Modifier.weight(1f),
                        ) { Text("S2 Call") }
                        Button(
                            onClick = { vm.launchStrategyInput("buy_put", scripInput, lotsVal) },
                            enabled = !state.isBusy,
                            colors = ButtonDefaults.buttonColors(containerColor = Red),
                            modifier = Modifier.weight(1f),
                        ) { Text("S2 Put") }
                    }
                    Row(horizontalArrangement = Arrangement.spacedBy(8.dp)) {
                        OutlinedButton(
                            onClick = { vm.launchStrategyInput("long", scripInput, lotsVal) },
                            enabled = !state.isBusy,
                            modifier = Modifier.weight(1f),
                        ) { Text("S3 Long Hedge+Fut") }
                        OutlinedButton(
                            onClick = { vm.launchStrategyInput("short", scripInput, lotsVal) },
                            enabled = !state.isBusy,
                            modifier = Modifier.weight(1f),
                        ) { Text("S3 Short Hedge+Fut") }
                    }
                }
            }
        }

        // Running Positions
        item {
            Text(
                "Running Scrips & Positions (${health?.positions?.size ?: 0})",
                style = MaterialTheme.typography.titleMedium,
                fontWeight = FontWeight.SemiBold,
            )
        }

        val positions = health?.positions.orEmpty()
        if (positions.isEmpty()) {
            item {
                Card(modifier = Modifier.fillMaxWidth()) {
                    Text(
                        "No active positions right now.",
                        modifier = Modifier.padding(14.dp),
                        style = MaterialTheme.typography.bodyMedium,
                        color = MaterialTheme.colorScheme.onSurfaceVariant,
                    )
                }
            }
        } else {
            items(positions, key = { it.id }) { pos ->
                Card(
                    modifier = Modifier
                        .fillMaxWidth()
                        .clickable { vm.openChartForSymbol(pos.symbol) },
                ) {
                    Column(modifier = Modifier.padding(12.dp), verticalArrangement = Arrangement.spacedBy(4.dp)) {
                        Row(
                            modifier = Modifier.fillMaxWidth(),
                            horizontalArrangement = Arrangement.SpaceBetween,
                            verticalAlignment = Alignment.CenterVertically,
                        ) {
                            Text(
                                "${pos.id} • ${pos.lots} lot(s)",
                                fontWeight = FontWeight.Bold,
                                style = MaterialTheme.typography.titleSmall,
                            )
                            Text(
                                text = "MTM ₹${String.format(Locale.US, "%+.2f", pos.unrealizedPnl)}",
                                color = if (pos.unrealizedPnl >= 0) Green else Red,
                                fontFamily = FontFamily.Monospace,
                                fontWeight = FontWeight.Bold,
                            )
                        }
                        pos.legs.forEach { leg ->
                            Text(leg, style = MaterialTheme.typography.bodySmall, fontFamily = FontFamily.Monospace)
                        }
                        Row(
                            modifier = Modifier.fillMaxWidth(),
                            horizontalArrangement = Arrangement.SpaceBetween,
                            verticalAlignment = Alignment.CenterVertically,
                        ) {
                            Text(
                                "Entered ${pos.entryTime ?: "-"} • Realized ₹${String.format(Locale.US, "%+.2f", pos.realizedPnl)}",
                                style = MaterialTheme.typography.labelSmall,
                            )
                            Row {
                                TextButton(onClick = { vm.openChartForSymbol(pos.symbol) }) {
                                    Text("Chart")
                                }
                                Spacer(Modifier.width(4.dp))
                                TextButton(
                                    onClick = { vm.closePosition(pos.id) },
                                    enabled = !state.isBusy,
                                ) {
                                    Text("Square Off", color = Red)
                                }
                            }
                        }
                    }
                }
            }
        }

        item { Spacer(Modifier.height(12.dp)) }
    }

    if (confirmExitAll) {
        AlertDialog(
            onDismissRequest = { confirmExitAll = false },
            title = { Text("Square Off All Positions?") },
            text = { Text("This will close all open legs across S1, S2, and S3 immediately.") },
            confirmButton = {
                Button(
                    onClick = {
                        confirmExitAll = false
                        vm.exitAll()
                    },
                    colors = ButtonDefaults.buttonColors(containerColor = Red),
                ) { Text("Exit All") }
            },
            dismissButton = {
                TextButton(onClick = { confirmExitAll = false }) { Text("Cancel") }
            },
        )
    }

    if (showOtpDialog) {
        var otpCode by remember { mutableStateOf("") }
        AlertDialog(
            onDismissRequest = { showOtpDialog = false },
            title = { Text("Submit mStock Daily OTP") },
            text = {
                Column(verticalArrangement = Arrangement.spacedBy(8.dp)) {
                    OutlinedButton(onClick = { vm.requestOtp() }, modifier = Modifier.fillMaxWidth()) {
                        Text("1. Send OTP to Mobile")
                    }
                    OutlinedTextField(
                        value = otpCode,
                        onValueChange = { otpCode = it.trim() },
                        label = { Text("2. Enter OTP / TOTP") },
                        keyboardOptions = KeyboardOptions(keyboardType = KeyboardType.Number),
                        singleLine = true,
                    )
                }
            },
            confirmButton = {
                Button(
                    onClick = {
                        showOtpDialog = false
                        vm.verifyOtp(otpCode)
                    },
                    enabled = otpCode.isNotBlank(),
                ) { Text("Verify") }
            },
            dismissButton = {
                TextButton(onClick = { showOtpDialog = false }) { Text("Close") }
            },
        )
    }
}

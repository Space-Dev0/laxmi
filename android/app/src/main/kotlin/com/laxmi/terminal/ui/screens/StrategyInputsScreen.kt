package com.laxmi.terminal.ui.screens

import androidx.compose.foundation.layout.Arrangement
import androidx.compose.foundation.layout.Column
import androidx.compose.foundation.layout.Row
import androidx.compose.foundation.layout.Spacer
import androidx.compose.foundation.layout.fillMaxSize
import androidx.compose.foundation.layout.fillMaxWidth
import androidx.compose.foundation.layout.height
import androidx.compose.foundation.layout.padding
import androidx.compose.foundation.lazy.LazyColumn
import androidx.compose.foundation.text.KeyboardOptions
import androidx.compose.material3.Button
import androidx.compose.material3.Card
import androidx.compose.material3.MaterialTheme
import androidx.compose.material3.OutlinedButton
import androidx.compose.material3.OutlinedTextField
import androidx.compose.material3.Switch
import androidx.compose.material3.Text
import androidx.compose.runtime.Composable
import androidx.compose.runtime.LaunchedEffect
import androidx.compose.runtime.getValue
import androidx.compose.runtime.mutableStateOf
import androidx.compose.runtime.remember
import androidx.compose.runtime.setValue
import androidx.compose.ui.Alignment
import androidx.compose.ui.Modifier
import androidx.compose.ui.text.font.FontWeight
import androidx.compose.ui.text.input.KeyboardType
import androidx.compose.ui.unit.dp
import com.laxmi.terminal.model.EditableConfig
import com.laxmi.terminal.ui.LaxmiUiState
import com.laxmi.terminal.ui.LaxmiViewModel

@Composable
fun StrategyInputsScreen(
    state: LaxmiUiState,
    vm: LaxmiViewModel,
    modifier: Modifier = Modifier,
) {
    var draft by remember(state.config) { mutableStateOf(state.config ?: EditableConfig()) }

    LaunchedEffect(Unit) {
        if (state.config == null) vm.refreshConfig()
    }

    LazyColumn(
        modifier = modifier
            .fillMaxSize()
            .padding(horizontal = 12.dp),
        verticalArrangement = Arrangement.spacedBy(10.dp),
    ) {
        item { Spacer(Modifier.height(4.dp)) }

        item {
            Row(
                modifier = Modifier.fillMaxWidth(),
                horizontalArrangement = Arrangement.SpaceBetween,
                verticalAlignment = Alignment.CenterVertically,
            ) {
                Text("Strategy Inputs", style = MaterialTheme.typography.titleLarge, fontWeight = FontWeight.Bold)
                Row(horizontalArrangement = Arrangement.spacedBy(8.dp)) {
                    OutlinedButton(onClick = { vm.refreshConfig() }) { Text("Reload") }
                    Button(
                        onClick = { vm.saveStrategyConfig(draft) },
                        enabled = !state.isBusy,
                    ) { Text("Save Live") }
                }
            }
        }

        // Universal Safeguards
        item {
            Card(modifier = Modifier.fillMaxWidth()) {
                Column(modifier = Modifier.padding(12.dp), verticalArrangement = Arrangement.spacedBy(8.dp)) {
                    Text("Universal Risk & Execution", style = MaterialTheme.typography.titleMedium, fontWeight = FontWeight.SemiBold)
                    SwitchRow("Paper Trading Simulation", draft.defaults.paperTrading) {
                        draft = draft.copy(defaults = draft.defaults.copy(paperTrading = it))
                    }
                    Row(horizontalArrangement = Arrangement.spacedBy(8.dp)) {
                        NumField("Max Losses / Day", draft.defaults.maxLossesPerDay.toString(), Modifier.weight(1f)) { v ->
                            v.toIntOrNull()?.let { draft = draft.copy(defaults = draft.defaults.copy(maxLossesPerDay = it)) }
                        }
                        NumField("Max Capital Loss %", draft.defaults.maxCapitalLossPct.toString(), Modifier.weight(1f)) { v ->
                            v.toDoubleOrNull()?.let { draft = draft.copy(defaults = draft.defaults.copy(maxCapitalLossPct = it)) }
                        }
                    }
                    Row(horizontalArrangement = Arrangement.spacedBy(8.dp)) {
                        NumField("Max Hold (min)", draft.defaults.maxHoldMinutes.toString(), Modifier.weight(1f)) { v ->
                            v.toDoubleOrNull()?.let { draft = draft.copy(defaults = draft.defaults.copy(maxHoldMinutes = it)) }
                        }
                        NumField("Scan Interval (s)", draft.defaults.scanRefreshSeconds.toString(), Modifier.weight(1f)) { v ->
                            v.toDoubleOrNull()?.let { draft = draft.copy(defaults = draft.defaults.copy(scanRefreshSeconds = it)) }
                        }
                    }
                }
            }
        }

        // Strategy 1 Inputs
        item {
            val s1 = draft.strategy1
            Card(modifier = Modifier.fillMaxWidth()) {
                Column(modifier = Modifier.padding(12.dp), verticalArrangement = Arrangement.spacedBy(8.dp)) {
                    Text("Strategy 1 • Auto Chartink Scanner", style = MaterialTheme.typography.titleMedium, fontWeight = FontWeight.SemiBold)
                    SwitchRow("Enabled", s1.enabled) { draft = draft.copy(strategy1 = s1.copy(enabled = it)) }
                    SwitchRow("Require Rising ADX(14)", s1.requireRisingAdx) {
                        draft = draft.copy(strategy1 = s1.copy(requireRisingAdx = it))
                    }
                    SwitchRow("ADX/ATR Conviction Lot Scaling", s1.adxLotScaling) {
                        draft = draft.copy(strategy1 = s1.copy(adxLotScaling = it))
                    }
                    SwitchRow("OTM-1 Hedge Enabled", s1.hedgeEnabled) {
                        draft = draft.copy(strategy1 = s1.copy(hedgeEnabled = it))
                    }
                    Row(horizontalArrangement = Arrangement.spacedBy(8.dp)) {
                        NumField("Top N Candidates", s1.lookTopN.toString(), Modifier.weight(1f)) { v ->
                            v.toIntOrNull()?.let { draft = draft.copy(strategy1 = s1.copy(lookTopN = it)) }
                        }
                        NumField("Max Open Pos", s1.maxOpenPositions.toString(), Modifier.weight(1f)) { v ->
                            v.toIntOrNull()?.let { draft = draft.copy(strategy1 = s1.copy(maxOpenPositions = it)) }
                        }
                        NumField("Base Lots", s1.lotsPerPosition.toString(), Modifier.weight(1f)) { v ->
                            v.toIntOrNull()?.let { draft = draft.copy(strategy1 = s1.copy(lotsPerPosition = it)) }
                        }
                    }
                    Row(horizontalArrangement = Arrangement.spacedBy(8.dp)) {
                        NumField("Capital/Lot (₹)", s1.maxCapitalPerLot.toInt().toString(), Modifier.weight(1f)) { v ->
                            v.toDoubleOrNull()?.let { draft = draft.copy(strategy1 = s1.copy(maxCapitalPerLot = it)) }
                        }
                        NumField("Max Entry ADX", s1.maxEntryAdx.toString(), Modifier.weight(1f)) { v ->
                            v.toDoubleOrNull()?.let { draft = draft.copy(strategy1 = s1.copy(maxEntryAdx = it)) }
                        }
                        NumField("Min ATR%", s1.minEntryAtrPct.toString(), Modifier.weight(1f)) { v ->
                            v.toDoubleOrNull()?.let { draft = draft.copy(strategy1 = s1.copy(minEntryAtrPct = it)) }
                        }
                    }
                    Row(horizontalArrangement = Arrangement.spacedBy(8.dp)) {
                        TextField("Start (IST)", s1.freshEntryStartTime, Modifier.weight(1f)) { v ->
                            draft = draft.copy(strategy1 = s1.copy(freshEntryStartTime = v))
                        }
                        TextField("CE Cutoff", s1.ceFreshEntryCutoffTime, Modifier.weight(1f)) { v ->
                            draft = draft.copy(strategy1 = s1.copy(ceFreshEntryCutoffTime = v))
                        }
                        TextField("PE Cutoff", s1.peFreshEntryCutoffTime, Modifier.weight(1f)) { v ->
                            draft = draft.copy(strategy1 = s1.copy(peFreshEntryCutoffTime = v))
                        }
                    }
                    Row(horizontalArrangement = Arrangement.spacedBy(8.dp)) {
                        NumField("Hedge Drop %", s1.hedgeTriggerDropPct.toString(), Modifier.weight(1f)) { v ->
                            v.toDoubleOrNull()?.let { draft = draft.copy(strategy1 = s1.copy(hedgeTriggerDropPct = it)) }
                        }
                        NumField("Target %", s1.profitTargetPct.toString(), Modifier.weight(1f)) { v ->
                            v.toDoubleOrNull()?.let { draft = draft.copy(strategy1 = s1.copy(profitTargetPct = it)) }
                        }
                        NumField("Tighten (m)", s1.exitTightenAfterMinutes.toString(), Modifier.weight(1f)) { v ->
                            v.toIntOrNull()?.let { draft = draft.copy(strategy1 = s1.copy(exitTightenAfterMinutes = it)) }
                        }
                    }
                }
            }
        }

        // Strategy 2 & 3 Inputs
        item {
            val s2 = draft.strategy2
            val s3 = draft.strategy3
            Card(modifier = Modifier.fillMaxWidth()) {
                Column(modifier = Modifier.padding(12.dp), verticalArrangement = Arrangement.spacedBy(8.dp)) {
                    Text("Strategy 2 & 3 Inputs", style = MaterialTheme.typography.titleMedium, fontWeight = FontWeight.SemiBold)
                    SwitchRow("S2 ATM Rotation Enabled", s2.enabled) {
                        draft = draft.copy(strategy2 = s2.copy(enabled = it))
                    }
                    Row(horizontalArrangement = Arrangement.spacedBy(8.dp)) {
                        NumField("S2 Default Lots", s2.lots.toString(), Modifier.weight(1f)) { v ->
                            v.toIntOrNull()?.let { draft = draft.copy(strategy2 = s2.copy(lots = it)) }
                        }
                        TextField("S2 Strike", s2.optionStrike, Modifier.weight(1f)) { v ->
                            draft = draft.copy(strategy2 = s2.copy(optionStrike = v.uppercase()))
                        }
                    }
                    SwitchRow("S3 Hedge + Future Enabled", s3.enabled) {
                        draft = draft.copy(strategy3 = s3.copy(enabled = it))
                    }
                    Row(horizontalArrangement = Arrangement.spacedBy(8.dp)) {
                        NumField("S3 Lots", s3.lots.toString(), Modifier.weight(1f)) { v ->
                            v.toIntOrNull()?.let { draft = draft.copy(strategy3 = s3.copy(lots = it)) }
                        }
                        NumField("ITM Depth", s3.hedgeItmDepth.toString(), Modifier.weight(1f)) { v ->
                            v.toIntOrNull()?.let { draft = draft.copy(strategy3 = s3.copy(hedgeItmDepth = it)) }
                        }
                        NumField("Order Gap (s)", s3.multiOrderGapSeconds.toString(), Modifier.weight(1f)) { v ->
                            v.toDoubleOrNull()?.let { draft = draft.copy(strategy3 = s3.copy(multiOrderGapSeconds = it)) }
                        }
                    }
                }
            }
        }

        item { Spacer(Modifier.height(12.dp)) }
    }
}

@Composable
private fun SwitchRow(label: String, checked: Boolean, onChange: (Boolean) -> Unit) {
    Row(
        modifier = Modifier.fillMaxWidth(),
        horizontalArrangement = Arrangement.SpaceBetween,
        verticalAlignment = Alignment.CenterVertically,
    ) {
        Text(label, style = MaterialTheme.typography.bodyMedium)
        Switch(checked = checked, onCheckedChange = onChange)
    }
}

@Composable
private fun NumField(label: String, value: String, modifier: Modifier, onChange: (String) -> Unit) {
    OutlinedTextField(
        value = value,
        onValueChange = onChange,
        label = { Text(label) },
        singleLine = true,
        keyboardOptions = KeyboardOptions(keyboardType = KeyboardType.Decimal),
        modifier = modifier,
    )
}

@Composable
private fun TextField(label: String, value: String, modifier: Modifier, onChange: (String) -> Unit) {
    OutlinedTextField(
        value = value,
        onValueChange = onChange,
        label = { Text(label) },
        singleLine = true,
        modifier = modifier,
    )
}

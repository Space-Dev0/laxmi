package com.laxmi.terminal.ui.screens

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
import androidx.compose.ui.platform.LocalDensity
import androidx.compose.ui.text.font.FontWeight
import androidx.compose.ui.text.input.KeyboardType
import androidx.compose.ui.unit.dp
import com.laxmi.terminal.model.EditableConfig
import com.laxmi.terminal.ui.LaxmiUiState
import com.laxmi.terminal.ui.LaxmiViewModel

@OptIn(ExperimentalLayoutApi::class)
@Composable
fun StrategyInputsScreen(
    state: LaxmiUiState,
    vm: LaxmiViewModel,
    modifier: Modifier = Modifier,
) {
    val isLargeFont = LocalDensity.current.fontScale >= 1.35f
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
            FlowRow(
                modifier = Modifier.fillMaxWidth(),
                horizontalArrangement = Arrangement.SpaceBetween,
                verticalArrangement = Arrangement.spacedBy(8.dp),
            ) {
                Text(
                    "Strategy Inputs",
                    style = MaterialTheme.typography.titleLarge,
                    fontWeight = FontWeight.Bold,
                    modifier = Modifier.align(Alignment.CenterVertically),
                )
                Row(horizontalArrangement = Arrangement.spacedBy(8.dp)) {
                    OutlinedButton(onClick = { vm.refreshConfig() }) {
                        Text("Reload", maxLines = 1, softWrap = false)
                    }
                    Button(
                        onClick = { vm.saveStrategyConfig(draft) },
                        enabled = !state.isBusy,
                    ) {
                        Text("Save Live", maxLines = 1, softWrap = false)
                    }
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
                    FieldGrid(
                        isSingleCol = isLargeFont,
                        items = listOf(
                            { m ->
                                NumField("Max Losses / Day", draft.defaults.maxLossesPerDay.toString(), m) { v ->
                                    v.toIntOrNull()?.let { draft = draft.copy(defaults = draft.defaults.copy(maxLossesPerDay = it)) }
                                }
                            },
                            { m ->
                                NumField("Max Capital Loss %", draft.defaults.maxCapitalLossPct.toString(), m) { v ->
                                    v.toDoubleOrNull()?.let { draft = draft.copy(defaults = draft.defaults.copy(maxCapitalLossPct = it)) }
                                }
                            },
                            { m ->
                                NumField("Max Hold (min)", draft.defaults.maxHoldMinutes.toString(), m) { v ->
                                    v.toDoubleOrNull()?.let { draft = draft.copy(defaults = draft.defaults.copy(maxHoldMinutes = it)) }
                                }
                            },
                            { m ->
                                NumField("Scan Interval (s)", draft.defaults.scanRefreshSeconds.toString(), m) { v ->
                                    v.toDoubleOrNull()?.let { draft = draft.copy(defaults = draft.defaults.copy(scanRefreshSeconds = it)) }
                                }
                            },
                        ),
                    )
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
                    FieldGrid(
                        isSingleCol = isLargeFont,
                        items = listOf(
                            { m ->
                                NumField("Top N Candidates", s1.lookTopN.toString(), m) { v ->
                                    v.toIntOrNull()?.let { draft = draft.copy(strategy1 = s1.copy(lookTopN = it)) }
                                }
                            },
                            { m ->
                                NumField("Max Open Pos", s1.maxOpenPositions.toString(), m) { v ->
                                    v.toIntOrNull()?.let { draft = draft.copy(strategy1 = s1.copy(maxOpenPositions = it)) }
                                }
                            },
                            { m ->
                                NumField("Base Lots", s1.lotsPerPosition.toString(), m) { v ->
                                    v.toIntOrNull()?.let { draft = draft.copy(strategy1 = s1.copy(lotsPerPosition = it)) }
                                }
                            },
                            { m ->
                                NumField("Capital/Lot (₹)", s1.maxCapitalPerLot.toInt().toString(), m) { v ->
                                    v.toDoubleOrNull()?.let { draft = draft.copy(strategy1 = s1.copy(maxCapitalPerLot = it)) }
                                }
                            },
                            { m ->
                                NumField("Max Entry ADX", s1.maxEntryAdx.toString(), m) { v ->
                                    v.toDoubleOrNull()?.let { draft = draft.copy(strategy1 = s1.copy(maxEntryAdx = it)) }
                                }
                            },
                            { m ->
                                NumField("Min ATR%", s1.minEntryAtrPct.toString(), m) { v ->
                                    v.toDoubleOrNull()?.let { draft = draft.copy(strategy1 = s1.copy(minEntryAtrPct = it)) }
                                }
                            },
                            { m ->
                                TextField("Start (IST)", s1.freshEntryStartTime, m) { v ->
                                    draft = draft.copy(strategy1 = s1.copy(freshEntryStartTime = v))
                                }
                            },
                            { m ->
                                TextField("CE Cutoff", s1.ceFreshEntryCutoffTime, m) { v ->
                                    draft = draft.copy(strategy1 = s1.copy(ceFreshEntryCutoffTime = v))
                                }
                            },
                            { m ->
                                TextField("PE Cutoff", s1.peFreshEntryCutoffTime, m) { v ->
                                    draft = draft.copy(strategy1 = s1.copy(peFreshEntryCutoffTime = v))
                                }
                            },
                            { m ->
                                NumField("Hedge Drop %", s1.hedgeTriggerDropPct.toString(), m) { v ->
                                    v.toDoubleOrNull()?.let { draft = draft.copy(strategy1 = s1.copy(hedgeTriggerDropPct = it)) }
                                }
                            },
                            { m ->
                                NumField("Target %", s1.profitTargetPct.toString(), m) { v ->
                                    v.toDoubleOrNull()?.let { draft = draft.copy(strategy1 = s1.copy(profitTargetPct = it)) }
                                }
                            },
                            { m ->
                                NumField("Tighten (m)", s1.exitTightenAfterMinutes.toString(), m) { v ->
                                    v.toIntOrNull()?.let { draft = draft.copy(strategy1 = s1.copy(exitTightenAfterMinutes = it)) }
                                }
                            },
                        ),
                    )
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
                    FieldGrid(
                        isSingleCol = isLargeFont,
                        items = listOf(
                            { m ->
                                NumField("S2 Default Lots", s2.lots.toString(), m) { v ->
                                    v.toIntOrNull()?.let { draft = draft.copy(strategy2 = s2.copy(lots = it)) }
                                }
                            },
                            { m ->
                                TextField("S2 Strike", s2.optionStrike, m) { v ->
                                    draft = draft.copy(strategy2 = s2.copy(optionStrike = v.uppercase()))
                                }
                            },
                        ),
                    )
                    SwitchRow("S3 Hedge + Future Enabled", s3.enabled) {
                        draft = draft.copy(strategy3 = s3.copy(enabled = it))
                    }
                    SwitchRow("S3 Profit Lock Enabled", s3.profitLockEnabled) {
                        draft = draft.copy(strategy3 = s3.copy(profitLockEnabled = it))
                    }
                    SwitchRow("S3 BTST Carry Enabled", s3.btstEnabled) {
                        draft = draft.copy(strategy3 = s3.copy(btstEnabled = it))
                    }
                    SwitchRow("S3 Auto BTST Scan", s3.btstAutoEnabled) {
                        draft = draft.copy(strategy3 = s3.copy(btstAutoEnabled = it))
                    }
                    FieldGrid(
                        isSingleCol = isLargeFont,
                        items = listOf(
                            { m ->
                                NumField("S3 Lots", s3.lots.toString(), m) { v ->
                                    v.toIntOrNull()?.let { draft = draft.copy(strategy3 = s3.copy(lots = it)) }
                                }
                            },
                            { m ->
                                NumField("ITM Depth", s3.hedgeItmDepth.toString(), m) { v ->
                                    v.toIntOrNull()?.let { draft = draft.copy(strategy3 = s3.copy(hedgeItmDepth = it)) }
                                }
                            },
                            { m ->
                                NumField("Order Gap (s)", s3.multiOrderGapSeconds.toString(), m) { v ->
                                    v.toDoubleOrNull()?.let { draft = draft.copy(strategy3 = s3.copy(multiOrderGapSeconds = it)) }
                                }
                            },
                            { m ->
                                NumField("S3 Max Loss %", s3.maxLossPct.toString(), m) { v ->
                                    v.toDoubleOrNull()?.let { draft = draft.copy(strategy3 = s3.copy(maxLossPct = it)) }
                                }
                            },
                            { m ->
                                TextField("BTST Start (IST)", s3.btstAutoEntryStartTime, m) { v ->
                                    draft = draft.copy(strategy3 = s3.copy(btstAutoEntryStartTime = v))
                                }
                            },
                            { m ->
                                TextField("BTST Cutoff (IST)", s3.btstAutoEntryCutoffTime, m) { v ->
                                    draft = draft.copy(strategy3 = s3.copy(btstAutoEntryCutoffTime = v))
                                }
                            },
                            { m ->
                                TextField("BTST Exit (T+1)", s3.btstNextDayExitTime, m) { v ->
                                    draft = draft.copy(strategy3 = s3.copy(btstNextDayExitTime = v))
                                }
                            },
                        ),
                    )
                }
            }
        }

        item { Spacer(Modifier.height(12.dp)) }
    }
}

@Composable
private fun FieldGrid(
    isSingleCol: Boolean,
    items: List<@Composable (Modifier) -> Unit>,
) {
    val cols = if (isSingleCol) 1 else 2
    Column(verticalArrangement = Arrangement.spacedBy(8.dp)) {
        items.chunked(cols).forEach { rowItems ->
            Row(
                modifier = Modifier.fillMaxWidth(),
                horizontalArrangement = Arrangement.spacedBy(8.dp),
            ) {
                rowItems.forEach { renderItem ->
                    renderItem(Modifier.weight(1f))
                }
                if (rowItems.size < cols) {
                    Spacer(Modifier.weight(1f))
                }
            }
        }
    }
}

@Composable
private fun SwitchRow(label: String, checked: Boolean, onChange: (Boolean) -> Unit) {
    Row(
        modifier = Modifier.fillMaxWidth(),
        horizontalArrangement = Arrangement.SpaceBetween,
        verticalAlignment = Alignment.CenterVertically,
    ) {
        Text(
            label,
            style = MaterialTheme.typography.bodyMedium,
            modifier = Modifier.weight(1f).padding(end = 12.dp),
        )
        Switch(checked = checked, onCheckedChange = onChange)
    }
}

@Composable
private fun NumField(label: String, value: String, modifier: Modifier, onChange: (String) -> Unit) {
    Column(modifier = modifier, verticalArrangement = Arrangement.spacedBy(4.dp)) {
        Text(
            label,
            style = MaterialTheme.typography.labelMedium,
            color = MaterialTheme.colorScheme.onSurfaceVariant,
        )
        OutlinedTextField(
            value = value,
            onValueChange = onChange,
            singleLine = true,
            keyboardOptions = KeyboardOptions(keyboardType = KeyboardType.Decimal),
            modifier = Modifier.fillMaxWidth(),
        )
    }
}

@Composable
private fun TextField(label: String, value: String, modifier: Modifier, onChange: (String) -> Unit) {
    Column(modifier = modifier, verticalArrangement = Arrangement.spacedBy(4.dp)) {
        Text(
            label,
            style = MaterialTheme.typography.labelMedium,
            color = MaterialTheme.colorScheme.onSurfaceVariant,
        )
        OutlinedTextField(
            value = value,
            onValueChange = onChange,
            singleLine = true,
            modifier = Modifier.fillMaxWidth(),
        )
    }
}

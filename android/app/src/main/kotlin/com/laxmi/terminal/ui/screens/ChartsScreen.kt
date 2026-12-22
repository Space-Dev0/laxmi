package com.laxmi.terminal.ui.screens

import androidx.compose.foundation.horizontalScroll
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
import androidx.compose.foundation.rememberScrollState
import androidx.compose.foundation.verticalScroll
import androidx.compose.material3.Card
import androidx.compose.material3.FilterChip
import androidx.compose.material3.MaterialTheme
import androidx.compose.material3.OutlinedButton
import androidx.compose.material3.Text
import androidx.compose.runtime.Composable
import androidx.compose.ui.Alignment
import androidx.compose.ui.Modifier
import androidx.compose.ui.graphics.Color
import androidx.compose.ui.platform.LocalDensity
import androidx.compose.ui.text.font.FontFamily
import androidx.compose.ui.text.font.FontWeight
import androidx.compose.ui.unit.dp
import com.laxmi.terminal.model.ChartBundle
import com.laxmi.terminal.ui.LaxmiUiState
import com.laxmi.terminal.ui.LaxmiViewModel
import com.laxmi.terminal.ui.chart.CandlestickChart
import java.util.Locale

@OptIn(ExperimentalLayoutApi::class)
@Composable
fun ChartsScreen(
    state: LaxmiUiState,
    vm: LaxmiViewModel,
    modifier: Modifier = Modifier,
) {
    val isLargeFont = LocalDensity.current.fontScale >= 1.35f
    val symbols = LaxmiViewModel.buildChartSymbolList(state.health)
    val timeframes = listOf("5m", "15m", "30m", "1h", "1d")
    val runningPosSyms = state.health?.positions?.map { it.symbol.uppercase() }?.toSet().orEmpty()
    val bundle = state.chartBundle ?: ChartBundle(symbol = state.selectedChartSymbol, rootSymbol = state.selectedChartSymbol)

    val containerMod = if (isLargeFont) {
        modifier
            .fillMaxSize()
            .verticalScroll(rememberScrollState())
            .padding(horizontal = 10.dp, vertical = 6.dp)
    } else {
        modifier
            .fillMaxSize()
            .padding(horizontal = 10.dp, vertical = 6.dp)
    }

    Column(
        modifier = containerMod,
        verticalArrangement = Arrangement.spacedBy(6.dp),
    ) {
        // Scrip selector: NIFTY + every running scrip + S1 candidates
        Row(
            modifier = Modifier
                .fillMaxWidth()
                .horizontalScroll(rememberScrollState()),
            horizontalArrangement = Arrangement.spacedBy(6.dp),
            verticalAlignment = Alignment.CenterVertically,
        ) {
            symbols.forEach { sym ->
                val isRunning = sym in runningPosSyms
                FilterChip(
                    selected = state.selectedChartSymbol == sym,
                    onClick = { vm.openChartForSymbol(sym) },
                    label = { Text(if (isRunning) "● $sym" else sym) },
                )
            }
        }

        // Timeframes + Indicator visibility toggles
        Row(
            modifier = Modifier
                .fillMaxWidth()
                .horizontalScroll(rememberScrollState()),
            horizontalArrangement = Arrangement.spacedBy(6.dp),
            verticalAlignment = Alignment.CenterVertically,
        ) {
            timeframes.forEach { tf ->
                FilterChip(
                    selected = state.selectedTimeframe == tf,
                    onClick = { vm.selectTimeframe(tf) },
                    label = { Text(tf) },
                )
            }
            val vis = state.indicatorVisibility
            FilterChip(
                selected = vis.showEma5,
                onClick = { vm.updateIndicatorVisibility { it.copy(showEma5 = !it.showEma5) } },
                label = { Text("EMA5") },
            )
            FilterChip(
                selected = vis.showRotationEmas,
                onClick = { vm.updateIndicatorVisibility { it.copy(showRotationEmas = !it.showRotationEmas) } },
                label = { Text(if (bundle.rootSymbol == "NIFTY") "EMA25" else "H14/C20/L14") },
            )
            FilterChip(
                selected = vis.showAdxAtr,
                onClick = { vm.updateIndicatorVisibility { it.copy(showAdxAtr = !it.showAdxAtr) } },
                label = { Text("ADX/ATR") },
            )
            FilterChip(
                selected = vis.showArrows,
                onClick = { vm.updateIndicatorVisibility { it.copy(showArrows = !it.showArrows) } },
                label = { Text("Bot Arrows (${bundle.markers.size})") },
            )
        }

        // Candlestick Chart with exact bot indicators and BUY/SELL arrows
        CandlestickChart(
            bundle = bundle,
            visibility = state.indicatorVisibility,
            modifier = if (isLargeFont) {
                Modifier
                    .fillMaxWidth()
                    .height(380.dp)
            } else {
                Modifier
                    .fillMaxWidth()
                    .weight(1f)
            },
        )

        // Running position summary / quick refresh footer (zero direct buy/sell buttons)
        val activePos = bundle.activePosition
        if (activePos != null) {
            Card(modifier = Modifier.fillMaxWidth()) {
                FlowRow(
                    modifier = Modifier
                        .fillMaxWidth()
                        .padding(10.dp),
                    horizontalArrangement = Arrangement.SpaceBetween,
                    verticalArrangement = Arrangement.spacedBy(6.dp),
                ) {
                    Column(modifier = Modifier.fillMaxWidth(if (isLargeFont) 1f else 0.65f)) {
                        Text(
                            "${activePos.id} • ${activePos.lots} lot(s)",
                            fontWeight = FontWeight.Bold,
                            style = MaterialTheme.typography.labelLarge,
                        )
                        Text(
                            "Entered ${activePos.entryTime ?: "-"} • SL ${activePos.runnerSlPrice?.let { "₹$it" } ?: "Dynamic"}",
                            style = MaterialTheme.typography.bodySmall,
                            fontFamily = FontFamily.Monospace,
                        )
                    }
                    OutlinedButton(onClick = { vm.closePosition(activePos.id) }) {
                        Text("Square Off", color = Color(0xFFEF4444), maxLines = 1, softWrap = false)
                    }
                }
            }
        } else if (bundle.quote != null) {
            FlowRow(
                modifier = Modifier.fillMaxWidth(),
                horizontalArrangement = Arrangement.SpaceBetween,
                verticalArrangement = Arrangement.spacedBy(6.dp),
            ) {
                Text(
                    "${bundle.symbol} Bid ${String.format(Locale.US, "%.2f", bundle.quote.bid)} / Ask ${String.format(Locale.US, "%.2f", bundle.quote.ask)}",
                    style = MaterialTheme.typography.labelSmall,
                    fontFamily = FontFamily.Monospace,
                    modifier = Modifier.align(Alignment.CenterVertically),
                )
                OutlinedButton(onClick = { vm.refreshChart() }) {
                    Text("Refresh", maxLines = 1, softWrap = false)
                }
            }
        }
        Spacer(Modifier.height(2.dp))
    }
}

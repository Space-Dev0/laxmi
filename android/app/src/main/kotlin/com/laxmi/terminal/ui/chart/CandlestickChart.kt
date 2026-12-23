package com.laxmi.terminal.ui.chart

import androidx.compose.foundation.Canvas
import androidx.compose.foundation.background
import androidx.compose.foundation.border
import androidx.compose.foundation.clickable
import androidx.compose.foundation.gestures.detectTapGestures
import androidx.compose.foundation.gestures.detectTransformGestures
import androidx.compose.foundation.layout.Arrangement
import androidx.compose.foundation.layout.Box
import androidx.compose.foundation.layout.Column
import androidx.compose.foundation.layout.ExperimentalLayoutApi
import androidx.compose.foundation.layout.FlowRow
import androidx.compose.foundation.layout.Row
import androidx.compose.foundation.layout.Spacer
import androidx.compose.foundation.layout.fillMaxSize
import androidx.compose.foundation.layout.fillMaxWidth
import androidx.compose.foundation.layout.height
import androidx.compose.foundation.layout.padding
import androidx.compose.foundation.shape.RoundedCornerShape
import androidx.compose.material3.Text
import androidx.compose.runtime.Composable
import androidx.compose.runtime.LaunchedEffect
import androidx.compose.runtime.getValue
import androidx.compose.runtime.mutableFloatStateOf
import androidx.compose.runtime.mutableIntStateOf
import androidx.compose.runtime.remember
import androidx.compose.runtime.rememberUpdatedState
import androidx.compose.runtime.setValue
import androidx.compose.ui.Alignment
import androidx.compose.ui.Modifier
import androidx.compose.ui.geometry.Offset
import androidx.compose.ui.geometry.Size
import androidx.compose.ui.graphics.Color
import androidx.compose.ui.graphics.Path
import androidx.compose.ui.graphics.PathEffect
import androidx.compose.ui.graphics.StrokeCap
import androidx.compose.ui.graphics.drawscope.DrawScope
import androidx.compose.ui.graphics.drawscope.Stroke
import androidx.compose.ui.input.pointer.pointerInput
import androidx.compose.ui.platform.LocalDensity
import androidx.compose.ui.text.TextMeasurer
import androidx.compose.ui.text.TextStyle
import androidx.compose.ui.text.drawText
import androidx.compose.ui.text.font.FontFamily
import androidx.compose.ui.text.font.FontWeight
import androidx.compose.ui.text.rememberTextMeasurer
import androidx.compose.ui.unit.dp
import androidx.compose.ui.unit.sp
import com.laxmi.terminal.model.CandleBar
import com.laxmi.terminal.model.ChartBundle
import com.laxmi.terminal.model.TradeMarker
import java.time.Instant
import java.time.ZoneId
import java.time.format.DateTimeFormatter
import java.util.Locale
import kotlin.math.max
import kotlin.math.min
import kotlin.math.roundToInt

private val IstZone = ZoneId.of("Asia/Kolkata")
private val TimeFmt = DateTimeFormatter.ofPattern("dd MMM HH:mm", Locale.US).withZone(IstZone)
private val AxisHmFmt = DateTimeFormatter.ofPattern("HH:mm", Locale.US).withZone(IstZone)
private val AxisDayFmt = DateTimeFormatter.ofPattern("dd MMM", Locale.US).withZone(IstZone)
private val AxisDayHmFmt = DateTimeFormatter.ofPattern("dd MMM HH:mm", Locale.US).withZone(IstZone)
private const val MIN_VISIBLE_BARS = 12f
private const val DEFAULT_VISIBLE_BARS = 72f

private val BgCanvas = Color(0xFF0B0F17)
private val GridLine = Color(0xFF1B2332)
private val BullColor = Color(0xFF10B981)
private val BearColor = Color(0xFFEF4444)
private val Ema5Color = Color(0xFF22D3EE)
private val EmaH14Color = Color(0xFFFBBF24)
private val EmaC20Color = Color(0xFFE879F9)
private val EmaL14Color = Color(0xFFFB923C)
private val EmaSlowNiftyColor = Color(0xFFA78BFA)
private val AdxColor = Color(0xFF38BDF8)
private val AtrColor = Color(0xFFFACC15)

data class IndicatorVisibility(
    val showEma5: Boolean = true,
    val showRotationEmas: Boolean = true,
    val showAdxAtr: Boolean = true,
    val showArrows: Boolean = true,
)

fun formatAxisTimeLabel(epochSec: Long, timeframe: String, prevEpochSec: Long?): String {
    val inst = Instant.ofEpochSecond(epochSec)
    val tf = timeframe.lowercase(Locale.US)
    if (tf == "1d" || tf == "1w") {
        return AxisDayFmt.format(inst)
    }
    if (prevEpochSec == null) {
        return AxisDayHmFmt.format(inst)
    }
    val curDate = inst.atZone(IstZone).toLocalDate()
    val prevDate = Instant.ofEpochSecond(prevEpochSec).atZone(IstZone).toLocalDate()
    return if (curDate != prevDate) AxisDayHmFmt.format(inst) else AxisHmFmt.format(inst)
}

fun computeZoomViewport(
    visibleCount: Float,
    scrollOffset: Float,
    total: Int,
    zoom: Float,
    panX: Float,
    plotWidthPx: Float,
    centroidX: Float,
    minVisible: Float = MIN_VISIBLE_BARS,
): Pair<Float, Float> {
    if (total <= 0) return minVisible to 0f
    val maxVis = max(minVisible, total.toFloat())
    val oldVis = visibleCount.coerceIn(minVisible, maxVis)
    val oldScroll = scrollOffset.coerceIn(0f, max(0f, total - oldVis))
    val safePlotW = max(1f, plotWidthPx)
    val rightFrac = 1f - (centroidX / safePlotW).coerceIn(0f, 1f)
    val anchorFromRight = oldScroll + rightFrac * oldVis
    val safeZoom = if (zoom.isFinite() && zoom > 0f) zoom.coerceIn(0.25f, 4f) else 1f
    val newVis = (oldVis / safeZoom).coerceIn(minVisible, maxVis)
    val zoomedScroll = anchorFromRight - rightFrac * newVis
    val pxPerBar = max(1f, safePlotW / newVis)
    val newScroll = (zoomedScroll + panX / pxPerBar).coerceIn(0f, max(0f, total - newVis))
    return newVis to newScroll
}

fun mapMarkersToBarIndices(candles: List<CandleBar>, markers: List<TradeMarker>): Map<Int, List<TradeMarker>> {
    if (candles.isEmpty() || markers.isEmpty()) return emptyMap()
    val result = linkedMapOf<Int, MutableList<TradeMarker>>()
    for (m in markers) {
        var idx = candles.indexOfLast { it.time <= m.time }
        if (idx < 0) idx = 0
        result.getOrPut(idx) { mutableListOf() }.add(m)
    }
    return result
}

@OptIn(ExperimentalLayoutApi::class)
@Composable
fun CandlestickChart(
    bundle: ChartBundle,
    visibility: IndicatorVisibility,
    modifier: Modifier = Modifier,
) {
    val candles = bundle.candles
    val ind = bundle.indicators
    val isNifty = bundle.rootSymbol == "NIFTY" || bundle.rootSymbol == "BANKNIFTY"
    val textMeasurer = rememberTextMeasurer()

    var visibleCount by remember(bundle.symbol, bundle.timeframe) { mutableFloatStateOf(DEFAULT_VISIBLE_BARS) }
    var scrollOffset by remember(bundle.symbol, bundle.timeframe) { mutableFloatStateOf(0f) } // bars from right edge
    var selectedIdx by remember(bundle.symbol, bundle.timeframe) { mutableIntStateOf(-1) }
    var chartWidthPx by remember { mutableFloatStateOf(1f) }

    LaunchedEffect(candles.size) {
        if (selectedIdx >= candles.size) selectedIdx = -1
    }

    val markerMap = remember(candles, bundle.markers) {
        mapMarkersToBarIndices(candles, bundle.markers)
    }

    val total = candles.size
    val minVis = MIN_VISIBLE_BARS
    val maxVis = max(minVis, total.toFloat())
    val clampedVisible = visibleCount.coerceIn(minVis, maxVis)
    val maxScroll = max(0f, total - clampedVisible)
    val clampedScroll = scrollOffset.coerceIn(0f, maxScroll)
    val endIdx = (total - clampedScroll.roundToInt()).coerceIn(0, total)
    val startIdx = (endIdx - clampedVisible.roundToInt()).coerceIn(0, endIdx)

    val inspectIdx = if (selectedIdx in startIdx until endIdx) selectedIdx else (endIdx - 1).coerceAtLeast(0)
    val inspectBar = candles.getOrNull(inspectIdx)
    val inspectMarkers = markerMap[inspectIdx].orEmpty()

    Column(
        modifier = modifier
            .background(BgCanvas, RoundedCornerShape(10.dp))
            .border(1.dp, GridLine, RoundedCornerShape(10.dp))
            .padding(8.dp),
    ) {
        // Crosshair / OHLC + exact indicator readout bar
        if (inspectBar != null) {
            val timeStr = TimeFmt.format(Instant.ofEpochSecond(inspectBar.time))
            val ema5v = ind.emaC5.getOrNull(inspectIdx)
            val emaSlowV = if (isNifty) ind.emaSlow.getOrNull(inspectIdx) else ind.emaC20.getOrNull(inspectIdx)
            val adxV = ind.adx14.getOrNull(inspectIdx)
            val atrV = ind.atr14Pct.getOrNull(inspectIdx)
            Row(
                modifier = Modifier.fillMaxWidth(),
                horizontalArrangement = Arrangement.SpaceBetween,
                verticalAlignment = Alignment.CenterVertically,
            ) {
                Text(
                    text = "$timeStr  O:${fmt(inspectBar.open)} H:${fmt(inspectBar.high)} L:${fmt(inspectBar.low)} C:${fmt(inspectBar.close)}",
                    color = Color(0xFFD1D5DB),
                    fontSize = 10.sp,
                    fontFamily = FontFamily.Monospace,
                )
            }
            FlowRow(
                modifier = Modifier.fillMaxWidth(),
                horizontalArrangement = Arrangement.spacedBy(8.dp),
            ) {
                ema5v?.let {
                    Text("EMA5: ${fmt(it)}", color = Ema5Color, fontSize = 10.sp, fontFamily = FontFamily.Monospace)
                }
                emaSlowV?.let {
                    val lbl = if (isNifty) "EMA25" else "EMA20"
                    val col = if (isNifty) EmaSlowNiftyColor else EmaC20Color
                    Text("$lbl: ${fmt(it)}", color = col, fontSize = 10.sp, fontFamily = FontFamily.Monospace)
                }
                if (!isNifty && visibility.showRotationEmas) {
                    ind.emaH14.getOrNull(inspectIdx)?.let {
                        Text("H14: ${fmt(it)}", color = EmaH14Color, fontSize = 10.sp, fontFamily = FontFamily.Monospace)
                    }
                    ind.emaL14.getOrNull(inspectIdx)?.let {
                        Text("L14: ${fmt(it)}", color = EmaL14Color, fontSize = 10.sp, fontFamily = FontFamily.Monospace)
                    }
                }
                adxV?.let {
                    Text("ADX: ${String.format(Locale.US, "%.1f", it)}", color = AdxColor, fontSize = 10.sp, fontFamily = FontFamily.Monospace)
                }
                atrV?.let {
                    Text("ATR: ${String.format(Locale.US, "%.2f%%", it)}", color = AtrColor, fontSize = 10.sp, fontFamily = FontFamily.Monospace)
                }
            }
            if (total > 0) {
                Row(
                    modifier = Modifier
                        .fillMaxWidth()
                        .padding(top = 4.dp),
                    horizontalArrangement = Arrangement.spacedBy(6.dp, Alignment.End),
                    verticalAlignment = Alignment.CenterVertically,
                ) {
                    Text(
                        text = "${endIdx - startIdx}/$total bars",
                        color = Color(0xFF9CA3AF),
                        fontSize = 10.sp,
                        fontFamily = FontFamily.Monospace,
                        modifier = Modifier.weight(1f),
                    )
                    if (scrollOffset > 0.5f || selectedIdx >= 0 || kotlin.math.abs(visibleCount - DEFAULT_VISIBLE_BARS) > 2f) {
                        ZoomPill("Live") {
                            visibleCount = DEFAULT_VISIBLE_BARS.coerceAtMost(max(MIN_VISIBLE_BARS, total.toFloat()))
                            scrollOffset = 0f
                            selectedIdx = -1
                        }
                    }
                    ZoomPill("-") {
                        val (nv, ns) = computeZoomViewport(
                            visibleCount, scrollOffset, total, zoom = 0.72f,
                            panX = 0f, plotWidthPx = chartWidthPx, centroidX = chartWidthPx * 0.5f,
                        )
                        visibleCount = nv
                        scrollOffset = ns
                    }
                    ZoomPill("+") {
                        val (nv, ns) = computeZoomViewport(
                            visibleCount, scrollOffset, total, zoom = 1.38f,
                            panX = 0f, plotWidthPx = chartWidthPx, centroidX = chartWidthPx * 0.5f,
                        )
                        visibleCount = nv
                        scrollOffset = ns
                    }
                    ZoomPill("All") {
                        visibleCount = max(MIN_VISIBLE_BARS, total.toFloat())
                        scrollOffset = 0f
                    }
                }
            }
        } else {
            Text(
                text = "Waiting for candles for ${bundle.symbol}…",
                color = Color(0xFF9CA3AF),
                fontSize = 12.sp,
            )
        }

        Spacer(Modifier.height(4.dp))

        val density = LocalDensity.current
        val axisSampleW = remember(density.fontScale, density.density) {
            textMeasurer.measure(
                text = "999999.99",
                style = TextStyle(fontSize = 9.sp, fontFamily = FontFamily.Monospace),
            ).size.width.toFloat()
        }
        val adxSampleW = remember(density.fontScale, density.density) {
            textMeasurer.measure(
                text = "ADX100",
                style = TextStyle(fontSize = 9.sp, fontFamily = FontFamily.Monospace),
            ).size.width.toFloat()
        }
        val dynamicRightAxisW = max(126f, max(axisSampleW, adxSampleW) + 16f)
        val latestTotal by rememberUpdatedState(total)
        val latestRightAxisW by rememberUpdatedState(dynamicRightAxisW)
        val latestStartIdx by rememberUpdatedState(startIdx)
        val latestEndIdx by rememberUpdatedState(endIdx)

        Box(
            modifier = Modifier
                .fillMaxWidth()
                .weight(1f)
                .pointerInput(bundle.symbol, bundle.timeframe) {
                    detectTransformGestures(panZoomLock = true) { centroid, pan, zoom, _ ->
                        val t = latestTotal
                        if (t <= 0) return@detectTransformGestures
                        val plotW = max(1f, size.width - latestRightAxisW)
                        val (nv, ns) = computeZoomViewport(
                            visibleCount = visibleCount,
                            scrollOffset = scrollOffset,
                            total = t,
                            zoom = zoom,
                            panX = pan.x,
                            plotWidthPx = plotW,
                            centroidX = centroid.x,
                        )
                        visibleCount = nv
                        scrollOffset = ns
                    }
                }
                .pointerInput(bundle.symbol, bundle.timeframe) {
                    detectTapGestures(
                        onTap = { offset ->
                            val sIdx = latestStartIdx
                            val eIdx = latestEndIdx
                            if (eIdx <= sIdx) return@detectTapGestures
                            val plotW = max(1f, size.width - latestRightAxisW)
                            val frac = (offset.x / plotW).coerceIn(0f, 1f)
                            val bar = sIdx + (frac * (eIdx - sIdx - 1)).roundToInt()
                            selectedIdx = if (selectedIdx == bar) -1 else bar
                        },
                        onDoubleTap = { offset ->
                            val t = latestTotal
                            if (t <= 0) return@detectTapGestures
                            val plotW = max(1f, size.width - latestRightAxisW)
                            val targetVis = if (visibleCount > 40f) 32f else DEFAULT_VISIBLE_BARS
                            val zoomFactor = visibleCount / targetVis
                            val (nv, ns) = computeZoomViewport(
                                visibleCount = visibleCount,
                                scrollOffset = scrollOffset,
                                total = t,
                                zoom = zoomFactor,
                                panX = 0f,
                                plotWidthPx = plotW,
                                centroidX = offset.x,
                            )
                            visibleCount = nv
                            scrollOffset = ns
                        },
                    )
                },
        ) {
            Canvas(modifier = Modifier.fillMaxSize()) {
                val rightAxisW = dynamicRightAxisW
                chartWidthPx = max(1f, size.width - rightAxisW)
                if (endIdx <= startIdx) return@Canvas

                val plotW = max(10f, size.width - rightAxisW)
                val showSub = visibility.showAdxAtr && ind.adx14.isNotEmpty()
                val axisLabelH = textMeasurer.measure(
                    text = "0",
                    style = TextStyle(fontSize = 9.sp, fontFamily = FontFamily.Monospace),
                ).size.height.toFloat()
                val timeAxisH = axisLabelH + 10f
                val timeAxisTop = max(40f, size.height - timeAxisH)
                val contentH = max(36f, timeAxisTop - 2f)
                val priceH = if (showSub) contentH * 0.72f else contentH - 2f
                val subTop = priceH + 12f
                val subH = if (showSub) max(24f, timeAxisTop - subTop - 4f) else 0f

                val slice = candles.subList(startIdx, endIdx)
                var minP = slice.minOf { it.low }
                var maxP = slice.maxOf { it.high }

                // Include visible indicator lines in price bounds
                for (i in startIdx until endIdx) {
                    if (visibility.showEma5) {
                        ind.emaC5.getOrNull(i)?.let { minP = min(minP, it); maxP = max(maxP, it) }
                    }
                    if (visibility.showRotationEmas) {
                        if (isNifty) {
                            ind.emaSlow.getOrNull(i)?.let { minP = min(minP, it); maxP = max(maxP, it) }
                        } else {
                            ind.emaH14.getOrNull(i)?.let { minP = min(minP, it); maxP = max(maxP, it) }
                            ind.emaC20.getOrNull(i)?.let { minP = min(minP, it); maxP = max(maxP, it) }
                            ind.emaL14.getOrNull(i)?.let { minP = min(minP, it); maxP = max(maxP, it) }
                        }
                    }
                }
                val pad = max(0.5, (maxP - minP) * 0.10)
                minP -= pad
                maxP += pad
                val rangeP = max(0.01, maxP - minP)

                fun priceToY(p: Double): Float {
                    val norm = ((p - minP) / rangeP).toFloat()
                    return priceH - norm * (priceH - 12f) - 4f
                }

                val count = endIdx - startIdx
                val stepX = plotW / count.toFloat()
                val bodyW = (stepX * 0.62f).coerceIn(2f, 18f)

                // Horizontal price grid + axis labels
                var lastPriceLabelBottom = -Float.MAX_VALUE
                for (g in 0..4) {
                    val y = 6f + (priceH - 12f) * (g / 4f)
                    val pVal = maxP - rangeP * (g / 4.0)
                    drawLine(GridLine, Offset(0f, y), Offset(plotW, y), strokeWidth = 1f)
                    val labelY = (y - axisLabelH / 2f).coerceIn(0f, max(0f, priceH - axisLabelH - 2f))
                    if (labelY >= lastPriceLabelBottom + 2f) {
                        drawAxisLabel(textMeasurer, fmt(pVal), plotW + 6f, labelY, Color(0xFF9CA3AF))
                        lastPriceLabelBottom = labelY + axisLabelH
                    }
                }

                // Candles
                for (localI in 0 until count) {
                    val bar = slice[localI]
                    val cx = localI * stepX + stepX / 2f
                    val col = if (bar.close >= bar.open) BullColor else BearColor
                    val yHigh = priceToY(bar.high)
                    val yLow = priceToY(bar.low)
                    val yOpen = priceToY(bar.open)
                    val yClose = priceToY(bar.close)
                    drawLine(col, Offset(cx, yHigh), Offset(cx, yLow), strokeWidth = max(1.2f, bodyW * 0.18f))
                    val topY = min(yOpen, yClose)
                    val h = max(1.5f, kotlin.math.abs(yClose - yOpen))
                    drawRect(col, topLeft = Offset(cx - bodyW / 2f, topY), size = Size(bodyW, h))
                }

                // EMA Overlays
                if (visibility.showEma5) {
                    drawSeriesLine(ind.emaC5, startIdx, endIdx, stepX, ::priceToY, Ema5Color, 2.2f)
                }
                if (visibility.showRotationEmas) {
                    if (isNifty) {
                        drawSeriesLine(ind.emaSlow, startIdx, endIdx, stepX, ::priceToY, EmaSlowNiftyColor, 2.2f)
                    } else {
                        drawSeriesLine(ind.emaH14, startIdx, endIdx, stepX, ::priceToY, EmaH14Color, 1.6f, dashed = true)
                        drawSeriesLine(ind.emaC20, startIdx, endIdx, stepX, ::priceToY, EmaC20Color, 2.0f)
                        drawSeriesLine(ind.emaL14, startIdx, endIdx, stepX, ::priceToY, EmaL14Color, 1.6f, dashed = true)
                    }
                }

                // Current LTP dashed line
                val lastClose = slice.last().close
                val ltpY = priceToY(lastClose)
                drawLine(
                    color = Color(0xFF60A5FA),
                    start = Offset(0f, ltpY),
                    end = Offset(plotW, ltpY),
                    strokeWidth = 1.2f,
                    pathEffect = PathEffect.dashPathEffect(floatArrayOf(6f, 6f)),
                )

                // Bot BUY / SELL Arrow Markers
                if (visibility.showArrows) {
                    for (localI in 0 until count) {
                        val absI = startIdx + localI
                        val barMarkers = markerMap[absI] ?: continue
                        val bar = slice[localI]
                        val cx = localI * stepX + stepX / 2f
                        barMarkers.forEachIndexed { stackIdx, m ->
                            val isBuy = m.side.equals("BUY", ignoreCase = true)
                            val offsetPx = 12f + stackIdx * 18f
                            if (isBuy) {
                                val tipY = min(priceH - 16f, priceToY(bar.low) + offsetPx)
                                drawBuyArrow(cx, tipY, BullColor)
                            } else {
                                val tipY = max(16f, priceToY(bar.high) - offsetPx)
                                drawSellArrow(cx, tipY, BearColor)
                            }
                        }
                    }
                }

                // Selected crosshair vertical line
                if (selectedIdx in startIdx until endIdx) {
                    val cx = (selectedIdx - startIdx) * stepX + stepX / 2f
                    drawLine(
                        color = Color(0x66FFFFFF),
                        start = Offset(cx, 0f),
                        end = Offset(cx, size.height),
                        strokeWidth = 1f,
                        pathEffect = PathEffect.dashPathEffect(floatArrayOf(4f, 4f)),
                    )
                }

                // Sub-pane: ADX(14) & ATR(14)%
                if (showSub && subH > 20f) {
                    drawLine(GridLine, Offset(0f, subTop - 4f), Offset(size.width, subTop - 4f), strokeWidth = 1.5f)
                    val adxMax = max(50.0, (startIdx until endIdx).maxOfOrNull { ind.adx14.getOrNull(it) ?: 0.0 } ?: 50.0)
                    val atrMax = max(0.5, (startIdx until endIdx).maxOfOrNull { ind.atr14Pct.getOrNull(it) ?: 0.0 } ?: 0.5)

                    fun adxToY(v: Double): Float = subTop + subH - ((v / adxMax).toFloat().coerceIn(0f, 1f) * subH)
                    fun atrToY(v: Double): Float = subTop + subH - ((v / atrMax).toFloat().coerceIn(0f, 1f) * subH)

                    // ADX 40 anti-exhaustion threshold line
                    val adx40Y = adxToY(40.0)
                    drawLine(
                        color = Color(0x55EF4444),
                        start = Offset(0f, adx40Y),
                        end = Offset(plotW, adx40Y),
                        strokeWidth = 1f,
                        pathEffect = PathEffect.dashPathEffect(floatArrayOf(4f, 4f)),
                    )
                    drawAxisLabel(
                        textMeasurer,
                        "ADX40",
                        plotW + 6f,
                        (adx40Y - axisLabelH / 2f).coerceIn(subTop, max(subTop, timeAxisTop - axisLabelH)),
                        Color(0xFF9CA3AF),
                    )
                    drawSeriesLine(ind.adx14, startIdx, endIdx, stepX, ::adxToY, AdxColor, 1.8f)
                    drawSeriesLine(ind.atr14Pct, startIdx, endIdx, stepX, ::atrToY, AtrColor, 1.5f)
                }

                // Vertical time gridlines + bottom X-axis time labels (IST)
                drawLine(GridLine, Offset(0f, timeAxisTop), Offset(plotW, timeAxisTop), strokeWidth = 1.5f)
                val axisTextStyle = TextStyle(color = Color(0xFF9CA3AF), fontSize = 9.sp, fontFamily = FontFamily.Monospace)
                val tickStepBars = max(1, (count / 4).coerceAtLeast(1))
                var lastLabelRight = -Float.MAX_VALUE
                var lastLabeledEpoch: Long? = null
                val tickIndices = buildList {
                    var idx = 0
                    while (idx < count) {
                        add(idx)
                        idx += tickStepBars
                    }
                    if (count > 1 && lastOrNull() != count - 1) {
                        add(count - 1)
                    }
                }
                tickIndices.forEach { localI ->
                    val cx = localI * stepX + stepX / 2f
                    val barEpoch = slice[localI].time
                    val lbl = formatAxisTimeLabel(barEpoch, bundle.timeframe, lastLabeledEpoch)
                    val measured = textMeasurer.measure(text = lbl, style = axisTextStyle, softWrap = false, maxLines = 1)
                    val lblW = measured.size.width.toFloat()
                    val labelX = (cx - lblW / 2f).coerceIn(0f, max(0f, plotW - lblW))
                    if (labelX >= lastLabelRight + 14f) {
                        drawLine(GridLine, Offset(cx, 0f), Offset(cx, timeAxisTop), strokeWidth = 1f)
                        drawText(
                            textMeasurer = textMeasurer,
                            text = lbl,
                            topLeft = Offset(labelX, timeAxisTop + 4f),
                            softWrap = false,
                            maxLines = 1,
                            style = axisTextStyle,
                        )
                        lastLabelRight = labelX + lblW
                        lastLabeledEpoch = barEpoch
                    }
                }

                // Highlight selected bar crosshair timestamp & price badge on axes
                if (selectedIdx in startIdx until endIdx) {
                    val localSel = selectedIdx - startIdx
                    val selBar = slice[localSel]
                    val cx = localSel * stepX + stepX / 2f
                    val selTimeLbl = AxisDayHmFmt.format(Instant.ofEpochSecond(selBar.time))
                    val badgeStyle = TextStyle(color = Color(0xFFF9FAFB), fontSize = 9.sp, fontFamily = FontFamily.Monospace)
                    val measuredT = textMeasurer.measure(text = selTimeLbl, style = badgeStyle, softWrap = false, maxLines = 1)
                    val boxW = measuredT.size.width + 10f
                    val boxX = (cx - boxW / 2f).coerceIn(0f, max(0f, plotW - boxW))
                    drawRect(
                        color = Color(0xFF2563EB),
                        topLeft = Offset(boxX, timeAxisTop + 2f),
                        size = Size(boxW, timeAxisH - 2f),
                    )
                    drawText(
                        textMeasurer = textMeasurer,
                        text = selTimeLbl,
                        topLeft = Offset(boxX + 5f, timeAxisTop + 4f),
                        softWrap = false,
                        maxLines = 1,
                        style = badgeStyle,
                    )

                    val selPriceLbl = fmt(selBar.close)
                    val selPriceY = (priceToY(selBar.close) - axisLabelH / 2f).coerceIn(0f, max(0f, priceH - axisLabelH - 2f))
                    val measuredP = textMeasurer.measure(text = selPriceLbl, style = badgeStyle, softWrap = false, maxLines = 1)
                    drawRect(
                        color = Color(0xFF2563EB),
                        topLeft = Offset(plotW + 2f, selPriceY - 2f),
                        size = Size(measuredP.size.width + 8f, axisLabelH + 4f),
                    )
                    drawText(
                        textMeasurer = textMeasurer,
                        text = selPriceLbl,
                        topLeft = Offset(plotW + 6f, selPriceY),
                        softWrap = false,
                        maxLines = 1,
                        style = badgeStyle,
                    )
                }
            }
        }

        // Bot Trade Marker detail pill when tapping/inspecting a bar with arrows
        if (inspectMarkers.isNotEmpty()) {
            Spacer(Modifier.height(6.dp))
            Column(
                modifier = Modifier
                    .fillMaxWidth()
                    .background(Color(0xFF151C28), RoundedCornerShape(6.dp))
                    .padding(horizontal = 8.dp, vertical = 6.dp),
                verticalArrangement = Arrangement.spacedBy(2.dp),
            ) {
                inspectMarkers.forEach { m ->
                    val isBuy = m.side.equals("BUY", ignoreCase = true)
                    val col = if (isBuy) BullColor else BearColor
                    val arrow = if (isBuy) "▲ BUY" else "▼ SELL"
                    val pnl = m.realizedPnl?.let { " • P&L ₹${if (it >= 0) "+" else ""}${fmt(it)}" } ?: ""
                    Text(
                        text = "$arrow [${m.strategy}] ${m.tradingsymbol} x${m.quantity} @ ₹${fmt(m.price)} (${m.reason})$pnl",
                        color = col,
                        fontSize = 11.sp,
                        fontWeight = FontWeight.Medium,
                    )
                }
            }
        }
    }
}

@Composable
private fun ZoomPill(label: String, onClick: () -> Unit) {
    Text(
        text = label,
        color = Color(0xFFE5E7EB),
        fontSize = 10.sp,
        fontWeight = FontWeight.SemiBold,
        fontFamily = FontFamily.Monospace,
        maxLines = 1,
        softWrap = false,
        modifier = Modifier
            .background(Color(0xFF1F2937), RoundedCornerShape(5.dp))
            .border(1.dp, Color(0xFF374151), RoundedCornerShape(5.dp))
            .clickable(onClick = onClick)
            .padding(horizontal = 8.dp, vertical = 3.dp),
    )
}

private fun DrawScope.drawSeriesLine(
    series: List<Double>,
    startIdx: Int,
    endIdx: Int,
    stepX: Float,
    toY: (Double) -> Float,
    color: Color,
    width: Float,
    dashed: Boolean = false,
) {
    if (series.isEmpty()) return
    val path = Path()
    var started = false
    for (localI in 0 until (endIdx - startIdx)) {
        val v = series.getOrNull(startIdx + localI) ?: continue
        val x = localI * stepX + stepX / 2f
        val y = toY(v)
        if (!started) {
            path.moveTo(x, y)
            started = true
        } else {
            path.lineTo(x, y)
        }
    }
    if (started) {
        drawPath(
            path = path,
            color = color,
            style = Stroke(
                width = width,
                cap = StrokeCap.Round,
                pathEffect = if (dashed) PathEffect.dashPathEffect(floatArrayOf(6f, 5f)) else null,
            ),
        )
    }
}

private fun DrawScope.drawBuyArrow(cx: Float, tipY: Float, color: Color) {
    val path = Path().apply {
        moveTo(cx, tipY)
        lineTo(cx - 7f, tipY + 10f)
        lineTo(cx - 2.5f, tipY + 10f)
        lineTo(cx - 2.5f, tipY + 16f)
        lineTo(cx + 2.5f, tipY + 16f)
        lineTo(cx + 2.5f, tipY + 10f)
        lineTo(cx + 7f, tipY + 10f)
        close()
    }
    drawPath(path, color = color)
}

private fun DrawScope.drawSellArrow(cx: Float, tipY: Float, color: Color) {
    val path = Path().apply {
        moveTo(cx, tipY)
        lineTo(cx - 7f, tipY - 10f)
        lineTo(cx - 2.5f, tipY - 10f)
        lineTo(cx - 2.5f, tipY - 16f)
        lineTo(cx + 2.5f, tipY - 16f)
        lineTo(cx + 2.5f, tipY - 10f)
        lineTo(cx + 7f, tipY - 10f)
        close()
    }
    drawPath(path, color = color)
}

private fun DrawScope.drawAxisLabel(
    measurer: TextMeasurer,
    text: String,
    x: Float,
    y: Float,
    color: Color,
) {
    drawText(
        textMeasurer = measurer,
        text = text,
        topLeft = Offset(x, y.coerceAtLeast(0f)),
        softWrap = false,
        maxLines = 1,
        style = TextStyle(color = color, fontSize = 9.sp, fontFamily = FontFamily.Monospace),
    )
}

private fun fmt(v: Double): String = String.format(Locale.US, "%.2f", v)

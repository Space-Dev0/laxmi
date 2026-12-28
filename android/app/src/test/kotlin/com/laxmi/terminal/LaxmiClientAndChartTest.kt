package com.laxmi.terminal

import com.laxmi.terminal.data.LaxmiApiClient
import com.laxmi.terminal.model.BotEvent
import com.laxmi.terminal.model.CandleBar
import com.laxmi.terminal.model.EditableConfig
import com.laxmi.terminal.model.LaxmiHealth
import com.laxmi.terminal.model.TradeMarker
import com.laxmi.terminal.ui.AppTab
import com.laxmi.terminal.ui.chart.computeZoomViewport
import com.laxmi.terminal.ui.chart.formatAxisTimeLabel
import com.laxmi.terminal.ui.chart.mapMarkersToBarIndices
import kotlinx.coroutines.test.runTest
import okhttp3.mockwebserver.MockResponse
import okhttp3.mockwebserver.MockWebServer
import org.junit.Assert.assertEquals
import org.junit.Assert.assertTrue
import org.junit.Test

class LaxmiClientAndChartTest {

    @Test
    fun mapMarkersToBarIndices_snapsArrowsToNearestPriorBar() {
        val candles = listOf(
            CandleBar(time = 1000L, open = 100.0, high = 105.0, low = 99.0, close = 104.0),
            CandleBar(time = 1300L, open = 104.0, high = 108.0, low = 103.0, close = 107.0),
            CandleBar(time = 1600L, open = 107.0, high = 109.0, low = 101.0, close = 102.0),
        )
        val markers = listOf(
            TradeMarker(id = "m1", time = 1350L, side = "BUY", price = 107.0),
            TradeMarker(id = "m2", time = 1620L, side = "SELL", price = 102.0),
        )
        val mapped = mapMarkersToBarIndices(candles, markers)
        assertEquals(listOf("m1"), mapped[1]?.map { it.id })
        assertEquals(listOf("m2"), mapped[2]?.map { it.id })
    }

    @Test
    fun apiClient_sendsBearerAuthAndParsesChartBundleAndHealth() = runTest {
        val server = MockWebServer()
        server.start()
        try {
            server.enqueue(
                MockResponse().setBody(
                    """
                    {
                      "mode": "PAPER",
                      "broker_auth_state": "CONNECTED",
                      "strategies": {"S1": true, "S2": true, "S3": false},
                      "paused": false,
                      "shutdown": false,
                      "daily_losses_count": 1,
                      "max_losses_per_day": 3,
                      "daily_loss_cap_reached": false,
                      "open_count": 1,
                      "net_day_pnl": 1250.5,
                      "running_symbols": ["NIFTY", "ABB"]
                    }
                    """.trimIndent(),
                ),
            )
            server.enqueue(
                MockResponse().setBody(
                    """
                    {
                      "symbol": "ABB",
                      "rootSymbol": "ABB",
                      "timeframe": "5m",
                      "candles": [{"time": 1765800000, "open": 7400.0, "high": 7420.0, "low": 7395.0, "close": 7415.0, "volume": 1000.0}],
                      "indicators": {
                        "times": [1765800000],
                        "ema_c5": [7410.0],
                        "ema_h14": [7418.0],
                        "ema_c20": [7405.0],
                        "ema_l14": [7398.0],
                        "ema_slow": [7405.0],
                        "adx14": [28.4],
                        "atr14_pct": [0.31]
                      },
                      "markers": [{"id": "mk1", "time": 1765800000, "symbol": "ABB", "tradingsymbol": "ABB26DEC7400CE", "side": "BUY", "quantity": 125, "price": 150.0, "strategy": "S1", "reason": "S1_AUTO_CALL"}]
                    }
                    """.trimIndent(),
                ),
            )

            val client = LaxmiApiClient()
            val baseUrl = server.url("/").toString().trimEnd('/')
            val health = client.getHealth(baseUrl, "tok-abc").getOrThrow()
            assertEquals("PAPER", health.mode)
            assertEquals(true, health.strategies["S1"])
            assertEquals(false, health.strategies["S3"])
            assertEquals(listOf("NIFTY", "ABB"), health.runningSymbols)

            val req1 = server.takeRequest()
            assertEquals("Bearer tok-abc", req1.getHeader("Authorization"))

            val bundle = client.getChartBundle(baseUrl, "tok-abc", "ABB").getOrThrow()
            assertEquals(1, bundle.candles.size)
            assertEquals(28.4, bundle.indicators.adx14[0], 0.01)
            assertTrue(bundle.markers.single().side == "BUY")
            server.takeRequest()

            // Pause & Mode switch actions serialize exact JSON payloads
            server.enqueue(MockResponse().setBody("""{"ok":true,"message":"Bot paused."}"""))
            server.enqueue(MockResponse().setBody("""{"ok":true,"message":"Mode set to PAPER."}"""))
            server.enqueue(MockResponse().setBody("""{"ok":true,"message":"S3 scan complete."}"""))
            assertTrue(client.setPaused(baseUrl, "tok-abc", true).getOrThrow().ok)
            assertTrue(client.setPaperMode(baseUrl, "tok-abc", true).getOrThrow().ok)
            assertTrue(client.runS3Scan(baseUrl, "tok-abc").getOrThrow().ok)
            val pauseBody = server.takeRequest().body.readUtf8()
            val paperBody = server.takeRequest().body.readUtf8()
            val scan3Body = server.takeRequest().body.readUtf8()
            assertTrue(pauseBody.contains(""""action":"pause""""))
            assertTrue(paperBody.contains(""""action":"paper"""") && paperBody.contains(""""enabled":true"""))
            assertTrue(scan3Body.contains(""""action":"scan3""""))
        } finally {
            server.shutdown()
        }
    }

    @Test
    fun appTabs_remainCompactForLargeFontScaling_andOrderHaltedEventDecodes() {
        assertEquals(listOf("Home", "Charts", "Config", "Alerts"), AppTab.entries.map { it.label })
        val json = LaxmiApiClient().json
        val ev = json.decodeFromString<BotEvent>(
            """{"type":"order.halted","id":42,"reason":"Automated exit HALTED for S1:ABB"}""",
        )
        assertEquals("order.halted", ev.type)
        assertEquals(42L, ev.id)
        assertTrue(ev.reason!!.contains("HALTED"))

        val health = json.decodeFromString<LaxmiHealth>(
            """{"mode":"LIVE","positions":[{"id":"S3:APARINDS","strategy":"S3","symbol":"APARINDS","entry_date":"2026-12-28","entry_time":"15:05","btst":true,"profit_lock_floor_pct":3.0}]}""",
        )
        assertTrue(health.positions.single().btst)
        assertEquals("2026-12-28", health.positions.single().entryDate)
        assertEquals(3.0, health.positions.single().profitLockFloorPct!!, 0.01)

        val cfg = json.decodeFromString<EditableConfig>(
            """{"strategy_3_hedge_position":{"enabled":true,"lots":1,"hedge_itm_depth":1,"multi_order_gap_seconds":5.0,"rotation_enabled":true,"max_loss_pct":15.0,"profit_lock_enabled":true,"btst_enabled":true,"btst_auto_enabled":true,"btst_auto_entry_start_time":"14:55","btst_auto_entry_cutoff_time":"15:10","btst_next_day_exit_time":"09:40"}}""",
        )
        assertTrue(cfg.strategy3.btstAutoEnabled)
        assertTrue(cfg.strategy3.profitLockEnabled)
        assertEquals("09:40", cfg.strategy3.btstNextDayExitTime)
    }

    @Test
    fun chartTimeLabels_andAnchoredZoomViewport_workCorrectly() {
        // Same IST day -> HH:mm after initial dd MMM HH:mm label; day transition -> dd MMM HH:mm; 1d -> dd MMM
        val t1 = 1766463900L // 2025-12-23 09:55 IST (or corresponding IST date)
        val t2 = t1 + 1800L // +30m same day
        val tNextDay = t1 + 86400L // +1 day
        val first = formatAxisTimeLabel(t1, "5m", null)
        val sameDay = formatAxisTimeLabel(t2, "5m", t1)
        val nextDay = formatAxisTimeLabel(tNextDay, "5m", t2)
        val daily = formatAxisTimeLabel(t1, "1d", null)
        assertTrue(first.contains(":") && first.contains(" "))
        assertTrue(sameDay.contains(":") && !sameDay.contains(" "))
        assertTrue(nextDay.contains(":") && nextDay.contains(" "))
        assertTrue(!daily.contains(":"))

        // Pinch zoom anchored at center keeps center candle index invariant
        val total = 200
        val initVis = 80f
        val initScroll = 20f
        val centerAnchorBefore = initScroll + 0.5f * initVis
        val (zoomedVis, zoomedScroll) = computeZoomViewport(
            visibleCount = initVis,
            scrollOffset = initScroll,
            total = total,
            zoom = 2.0f,
            panX = 0f,
            plotWidthPx = 400f,
            centroidX = 200f,
        )
        assertEquals(40f, zoomedVis, 0.01f)
        val centerAnchorAfter = zoomedScroll + 0.5f * zoomedVis
        assertEquals(centerAnchorBefore, centerAnchorAfter, 0.01f)

        // Pan right drags earlier bars into view (increases scrollOffset)
        val (pannedVis, pannedScroll) = computeZoomViewport(
            visibleCount = 40f,
            scrollOffset = 0f,
            total = total,
            zoom = 1.0f,
            panX = 100f,
            plotWidthPx = 400f,
            centroidX = 200f,
        )
        assertEquals(40f, pannedVis, 0.01f)
        assertEquals(10f, pannedScroll, 0.01f)
    }
}

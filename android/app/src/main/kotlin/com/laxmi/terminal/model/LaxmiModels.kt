package com.laxmi.terminal.model

import kotlinx.serialization.SerialName
import kotlinx.serialization.Serializable

@Serializable
data class NiftyRegime(
    val symbol: String = "NIFTY",
    @SerialName("opt_type") val optType: String? = null,
    @SerialName("ema_fast") val emaFast: Double? = null,
    @SerialName("ema_slow") val emaSlow: Double? = null,
    val adx14: Double? = null,
    @SerialName("atr14_pct") val atr14Pct: Double? = null,
    @SerialName("updated_at") val updatedAt: String? = null,
)

@Serializable
data class PositionSummary(
    val id: String,
    val strategy: String,
    val symbol: String,
    @SerialName("entry_date") val entryDate: String? = null,
    @SerialName("entry_time") val entryTime: String? = null,
    val btst: Boolean = false,
    @SerialName("unrealized_pnl") val unrealizedPnl: Double = 0.0,
    @SerialName("realized_pnl") val realizedPnl: Double = 0.0,
    @SerialName("runner_sl_price") val runnerSlPrice: Double? = null,
    @SerialName("peak_profit_pct") val peakProfitPct: Double? = null,
    @SerialName("profit_lock_floor_pct") val profitLockFloorPct: Double? = null,
    @SerialName("multi_lot_stage") val multiLotStage: Int = 0,
    val lots: Int = 1,
    val legs: List<String> = emptyList(),
)

@Serializable
data class ClosedTrade(
    val id: String = "",
    val symbolName: String = "",
    val side: String = "",
    val quantity: Int = 0,
    val entryPrice: Double = 0.0,
    val exitPrice: Double = 0.0,
    val realizedPnl: Double = 0.0,
    val closedAt: String = "",
    val isPartialClose: Boolean = false,
)

@Serializable
data class LaxmiHealth(
    val mode: String = "PAPER",
    @SerialName("broker_auth_state") val brokerAuthState: String = "UNKNOWN",
    @SerialName("broker_auth_error") val brokerAuthError: String? = null,
    val strategies: Map<String, Boolean> = emptyMap(),
    val paused: Boolean = false,
    val shutdown: Boolean = false,
    @SerialName("daily_losses_count") val dailyLossesCount: Int = 0,
    @SerialName("max_losses_per_day") val maxLossesPerDay: Int = 3,
    @SerialName("daily_loss_cap_reached") val dailyLossCapReached: Boolean = false,
    @SerialName("open_count") val openCount: Int = 0,
    @SerialName("s1_reentry_watch") val s1ReentryWatch: List<String> = emptyList(),
    @SerialName("s1_nifty_regime") val s1NiftyRegime: NiftyRegime? = null,
    @SerialName("s1_last_scan_candidates") val s1LastScanCandidates: List<String> = emptyList(),
    @SerialName("s1_last_scan_time") val s1LastScanTime: String? = null,
    @SerialName("daily_realized_pnl") val dailyRealizedPnl: Double = 0.0,
    @SerialName("unrealized_pnl") val unrealizedPnl: Double = 0.0,
    @SerialName("net_day_pnl") val netDayPnl: Double = 0.0,
    val positions: List<PositionSummary> = emptyList(),
    @SerialName("closed_trades") val closedTrades: List<ClosedTrade> = emptyList(),
    @SerialName("running_symbols") val runningSymbols: List<String> = listOf("NIFTY"),
    @SerialName("server_time_ist") val serverTimeIst: String? = null,
    @SerialName("latest_event_id") val latestEventId: Long = 0L,
)

@Serializable
data class StrategyActionResponse(
    val ok: Boolean = false,
    val message: String = "",
    val health: LaxmiHealth? = null,
)

@Serializable
data class CandleBar(
    val time: Long,
    val open: Double,
    val high: Double,
    val low: Double,
    val close: Double,
    val volume: Double = 0.0,
)

@Serializable
data class ChartIndicators(
    val times: List<Long> = emptyList(),
    @SerialName("ema_c5") val emaC5: List<Double> = emptyList(),
    @SerialName("ema_h14") val emaH14: List<Double> = emptyList(),
    @SerialName("ema_c20") val emaC20: List<Double> = emptyList(),
    @SerialName("ema_l14") val emaL14: List<Double> = emptyList(),
    @SerialName("ema_slow") val emaSlow: List<Double> = emptyList(),
    val adx14: List<Double> = emptyList(),
    @SerialName("atr14_pct") val atr14Pct: List<Double> = emptyList(),
)

@Serializable
data class TradeMarker(
    val id: String = "",
    val time: Long = 0L,
    @SerialName("ts_iso") val tsIso: String = "",
    val symbol: String = "",
    val tradingsymbol: String = "",
    val side: String = "BUY",
    val quantity: Int = 0,
    val price: Double = 0.0,
    val strategy: String = "S1",
    val reason: String = "",
    val realizedPnl: Double? = null,
    val mode: String = "PAPER",
)

@Serializable
data class LiveQuote(
    val symbol: String = "",
    val bid: Double = 0.0,
    val ask: Double = 0.0,
    val timestamp: Long = 0L,
)

@Serializable
data class ActiveChartPosition(
    val id: String = "",
    val strategy: String = "",
    val symbol: String = "",
    @SerialName("entry_time") val entryTime: String? = null,
    val lots: Int = 1,
    @SerialName("runner_sl_price") val runnerSlPrice: Double? = null,
    @SerialName("realized_pnl") val realizedPnl: Double = 0.0,
)

@Serializable
data class ChartBundle(
    val symbol: String = "",
    val rootSymbol: String = "",
    val timeframe: String = "5m",
    val candles: List<CandleBar> = emptyList(),
    val indicators: ChartIndicators = ChartIndicators(),
    val markers: List<TradeMarker> = emptyList(),
    val quote: LiveQuote? = null,
    val activePosition: ActiveChartPosition? = null,
)

@Serializable
data class BotEvent(
    val type: String = "",
    val id: Long? = null,
    @SerialName("ts_ms") val tsMs: Long = 0L,
    @SerialName("ts_iso") val tsIso: String = "",
    val trade: TradeMarker? = null,
    val reason: String? = null,
)

@Serializable
data class EventsResponse(
    val events: List<BotEvent> = emptyList(),
    @SerialName("latest_event_id") val latestEventId: Long = 0L,
)

@Serializable
data class DefaultsConfig(
    @SerialName("paper_trading") val paperTrading: Boolean = false,
    @SerialName("max_losses_per_day") val maxLossesPerDay: Int = 3,
    @SerialName("max_capital_loss_pct") val maxCapitalLossPct: Double = 20.0,
    @SerialName("max_hold_minutes") val maxHoldMinutes: Double = 90.0,
    @SerialName("min_hold_continue_profit_pct") val minHoldContinueProfitPct: Double = 2.0,
    @SerialName("scan_refresh_seconds") val scanRefreshSeconds: Double = 120.0,
    @SerialName("multi_order_gap_seconds") val multiOrderGapSeconds: Double = 5.0,
    @SerialName("max_ask_bid_diff_pct") val maxAskBidDiffPct: Double = 2.0,
    @SerialName("max_ltp_age_seconds") val maxLtpAgeSeconds: Double = 100.0,
)

@Serializable
data class Strategy1Config(
    val enabled: Boolean = true,
    @SerialName("look_top_n") val lookTopN: Int = 3,
    @SerialName("max_open_positions") val maxOpenPositions: Int = 3,
    @SerialName("lots_per_position") val lotsPerPosition: Int = 3,
    @SerialName("max_capital_per_lot") val maxCapitalPerLot: Double = 25000.0,
    @SerialName("fresh_entry_start_time") val freshEntryStartTime: String = "09:45",
    @SerialName("ce_fresh_entry_cutoff_time") val ceFreshEntryCutoffTime: String = "12:00",
    @SerialName("pe_fresh_entry_cutoff_time") val peFreshEntryCutoffTime: String = "10:30",
    @SerialName("require_rising_adx") val requireRisingAdx: Boolean = true,
    @SerialName("max_entry_adx") val maxEntryAdx: Double = 40.0,
    @SerialName("min_entry_atr_pct") val minEntryAtrPct: Double = 0.25,
    @SerialName("adx_lot_scaling") val adxLotScaling: Boolean = true,
    @SerialName("adx_lot_min_lots") val adxLotMinLots: Int = 2,
    @SerialName("adx_lot_max_lots") val adxLotMaxLots: Int = 4,
    @SerialName("hedge_enabled") val hedgeEnabled: Boolean = true,
    @SerialName("hedge_trigger_drop_pct") val hedgeTriggerDropPct: Double = 11.5,
    @SerialName("profit_target_pct") val profitTargetPct: Double = 60.0,
    @SerialName("exit_trigger_mode") val exitTriggerMode: String = "DYNAMIC_PHASE",
    @SerialName("exit_tighten_after_minutes") val exitTightenAfterMinutes: Int = 75,
    @SerialName("apply_max_hold_rule") val applyMaxHoldRule: Boolean = true,
)

@Serializable
data class Strategy2Config(
    val enabled: Boolean = true,
    @SerialName("option_strike") val optionStrike: String = "ATM",
    val lots: Int = 2,
    @SerialName("rotation_enabled") val rotationEnabled: Boolean = true,
)

@Serializable
data class Strategy3Config(
    val enabled: Boolean = true,
    val lots: Int = 1,
    @SerialName("hedge_itm_depth") val hedgeItmDepth: Int = 1,
    @SerialName("multi_order_gap_seconds") val multiOrderGapSeconds: Double = 5.0,
    @SerialName("rotation_enabled") val rotationEnabled: Boolean = true,
    @SerialName("max_loss_pct") val maxLossPct: Double = 15.0,
    @SerialName("profit_lock_enabled") val profitLockEnabled: Boolean = false,
    @SerialName("btst_enabled") val btstEnabled: Boolean = false,
    @SerialName("btst_auto_enabled") val btstAutoEnabled: Boolean = false,
    @SerialName("btst_auto_entry_start_time") val btstAutoEntryStartTime: String = "14:55",
    @SerialName("btst_auto_entry_cutoff_time") val btstAutoEntryCutoffTime: String = "15:10",
    @SerialName("btst_next_day_exit_time") val btstNextDayExitTime: String = "09:40",
)

@Serializable
data class EditableConfig(
    val defaults: DefaultsConfig = DefaultsConfig(),
    @SerialName("strategy_1_auto_call") val strategy1: Strategy1Config = Strategy1Config(),
    @SerialName("strategy_2_manual_option") val strategy2: Strategy2Config = Strategy2Config(),
    @SerialName("strategy_3_hedge_position") val strategy3: Strategy3Config = Strategy3Config(),
)

@Serializable
data class ConfigUpdateResponse(
    val ok: Boolean = false,
    val message: String = "",
    val config: EditableConfig? = null,
    val health: LaxmiHealth? = null,
)

@Serializable
data class AuthActionResponse(
    val ok: Boolean = false,
    val message: String = "",
    @SerialName("broker_auth_state") val brokerAuthState: String = "UNKNOWN",
    val error: String? = null,
)

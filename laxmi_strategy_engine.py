"""
laxmi_strategy_engine.py - Unified execution & monitoring engine for Strategies 1, 2, and 3.
"""

import json
import logging
import os
import queue
import re
import threading
import time
from concurrent.futures import ThreadPoolExecutor
from datetime import datetime
from zoneinfo import ZoneInfo

import yaml

from chartink_client import get_chartink_client, parse_pct_change, sort_candidates_by_pct_change
from instrument_utils import InstrumentCatalog
from market_utils import (
    CandleCache,
    evaluate_30m_base_breakout,
    evaluate_ema_crossover,
    evaluate_ema_regime,
    extract_execution_price,
    extract_latest_adx_atr,
    extract_option_atp,
    fetch_5m_candles,
    fetch_rest_quote,
    place_strategy_order,
    validate_quote_guard,
)

_ORIG_FETCH_5M_CANDLES = fetch_5m_candles

log = logging.getLogger(__name__)
IST = ZoneInfo("Asia/Kolkata")
LIVE_STATE_FILE = ".cache/laxmi_live_state.json"
PAPER_STATE_FILE = ".cache/laxmi_paper_state.json"


def _root_symbol(tsym: str) -> str:
    s = str(tsym or "").strip().upper()
    if s in ("NIFTY", "NIFTY50", "NIFTY 50"):
        return "NIFTY"
    if s in ("BANKNIFTY", "NIFTY BANK"):
        return "BANKNIFTY"
    m = re.match(r"^([A-Z0-9&-]+?)\d{2}[A-Z]{3}(?:FUT|\d+(?:\.\d+)?(?:CE|PE))$", s)
    return m.group(1) if m else s


class LaxmiStrategyManager:
    """
    Coordinates Strategy 1 (Auto Call from Scan Link), Strategy 2 (Manual Call/Put Rotation),
    and Strategy 3 (Hedge Position + Future Rotation) with shared risk, quote, and 5m EMA engines.
    """

    def __init__(
        self,
        mconnect,
        config: dict,
        ticker=None,
        instrument_csv: str = "instrument_master.csv",
        state_file: str | None = None,
        now_fn=None,
        time_fn=None,
    ):
        self.mconnect = mconnect
        self.config = config or {}
        self.defaults = self.config.get("defaults", {})
        self.s1_cfg = self.config.get("strategy_1_auto_call", {})
        self.s2_cfg = self.config.get("strategy_2_manual_option", {})
        self.s3_cfg = self.config.get("strategy_3_hedge_position", {})
        self.s4_cfg = self.config.get("strategy_4_afternoon_ratio", {})
        self.ticker = ticker
        self._now_fn = now_fn or (lambda: datetime.now(tz=IST))
        self._time_fn = time_fn or time.time

        self.catalog = InstrumentCatalog(instrument_csv, today=self._now_fn().date())
        self.chartink = get_chartink_client(self.config)

        # Runtime flags
        self.paper_trading = bool(self.defaults.get("paper_trading", False))
        if state_file:
            self._live_state_file = f"{state_file}.live" if self.paper_trading else state_file
            self._paper_state_file = state_file if self.paper_trading else f"{state_file}.paper"
        else:
            self._live_state_file = LIVE_STATE_FILE
            self._paper_state_file = PAPER_STATE_FILE
        self.state_file = self._paper_state_file if self.paper_trading else self._live_state_file
        self.paused = False
        self.shutdown_triggered = False
        self.running = False

        # Shared execution defaults
        self.product_type = str(self.defaults.get("product_type", "INVEST"))
        self.order_type = str(self.defaults.get("order_type", "LIMIT"))
        self.order_validity = str(self.defaults.get("order_validity", "IOC"))
        self.order_price_type = str(self.defaults.get("order_price_type", "BEST_BID"))
        self.max_spread_pct = float(self.defaults.get("max_ask_bid_diff_pct", 2.0))
        self.max_ltp_age = float(self.defaults.get("max_ltp_age_seconds", 100.0))
        self.multi_order_gap = float(self.defaults.get("multi_order_gap_seconds", 5.0))
        self.max_capital_loss_pct = float(self.defaults.get("max_capital_loss_pct", 20.0))
        self.shutdown_on_loss = bool(self.defaults.get("shutdown_on_max_capital_loss", True))
        self.max_losses_per_day = int(self.defaults.get("max_losses_per_day", 0))
        self.max_hold_minutes = float(self.defaults.get("max_hold_minutes", 60.0))
        self.min_hold_profit_pct = float(self.defaults.get("min_hold_continue_profit_pct", 0.0))
        self.scan_refresh_sec = float(self.defaults.get("scan_refresh_seconds", 120.0))
        self.eod_time = str(self.defaults.get("square_off_time", "15:15"))

        # Thread synchronization & caches
        self.lock = threading.RLock()
        self.ticks_by_token: dict[int, dict] = {}
        self.positions: dict[str, dict] = {}       # Keyed by position id e.g. "S1:HAL", "S2:ABB", "S3:ABB"
        self.s1_entered_today: set[str] = set()
        self.s1_reentry_watch: dict[str, dict] = {}  # Scrips waiting for crossover Call/Put re-entry
        self.s1_nifty_regime: dict = {}
        self.s1_last_scan_candidates: list[str] = []
        self.s1_last_scan_time: str | None = None
        self.s3_entered_today: set[str] = set()
        self.s3_auto_entries_today: int = 0
        self.s3_sl_hit_today: bool = False
        self.s3_nifty_regime: dict = {}
        self.s4_entered_today: set[str] = set()
        self.s4_entries_count: dict[str, int] = {}
        self.s4_used_buckets: dict[str, list[str]] = {}
        self.s4_reentry_watch: dict[str, dict] = {}
        self.s4_nifty_regime: dict = {}
        self.closed_trades_log: list[dict] = []
        self.recent_orders_log: list[dict] = []
        self.trade_markers_log: list[dict] = []
        self.events_log: list[dict] = []
        self._event_seq: int = 0
        self._event_subscribers: set[queue.Queue] = set()
        self._last_tick_emit_ts: dict[int, float] = {}
        self.last_candle_ts: dict[str, str] = {}   # Prevents duplicate actions on same 5m bar
        self.daily_realized_pnl: float = 0.0
        self.daily_losses_count: int = 0
        self.daily_loss_cap_reached: bool = False
        self.peak_capital_deployed: float = 0.0
        self.last_scan_ts: float = 0.0
        self.eod_done_today: bool = False
        self.active_ist_date: str = self._now_fn().strftime("%Y-%m-%d")
        self.broker_auth_state: str = (
            "OFFLINE_PAPER"
            if getattr(mconnect, "is_offline_stub", False)
            else ("AWAITING_OTP" if getattr(mconnect, "awaiting_otp", False) else "CONNECTED")
        )
        self.broker_auth_error: str | None = None
        self.config_local_path: str | None = self.config.get("_config_local_path")

        self._candle_cache = CandleCache(
            refresh_seconds=float(self.defaults.get("candle_cache_seconds", 20.0))
        )
        self._quote_executor = ThreadPoolExecutor(max_workers=6, thread_name_prefix="LaxmiQuotes")
        self._scan_executor = ThreadPoolExecutor(max_workers=1, thread_name_prefix="LaxmiS1Scan")
        self._s1_scan_lock = threading.Lock()
        self._s3_scan_lock = threading.Lock()
        self._scan_in_flight: bool = False
        self._auto_exit_failures: dict[str, dict] = {}
        self._auto_hedge_failures: dict[str, dict] = {}
        self.reconcile_interval_seconds: float = max(
            30.0, float(self.defaults.get("broker_reconcile_interval_seconds", 300.0))
        )
        self._last_reconcile_ts: float = 0.0
        self.last_reconciliation: dict = {}
        self._stop_event = threading.Event()
        self._monitor_thread: threading.Thread | None = None
        self._load_state()

    # ------------------------------------------------------------------
    # State Persistence & Ticker Subscription
    # ------------------------------------------------------------------

    def set_ticker(self, ticker) -> None:
        self.ticker = ticker
        self._subscribe_active_tokens()

    def get_active_tokens(self) -> list[int]:
        tokens = set()
        with self.lock:
            for pos in self.positions.values():
                for key in ("main_leg", "hedge_leg", "future_leg"):
                    leg = pos.get(key)
                    if leg and leg.get("token"):
                        tokens.add(int(leg["token"]))
                if pos.get("fut_token"):
                    tokens.add(int(pos["fut_token"]))
            for w in self.s1_reentry_watch.values():
                if w.get("fut_token"):
                    tokens.add(int(w["fut_token"]))
            # Keep NIFTY/BANKNIFTY futures subscribed so WebSocket stays active & warms regime/S4 ticks
            if self.catalog is not None:
                for idx_sym in ("NIFTY", "BANKNIFTY"):
                    fut = self.catalog.get_current_month_future(idx_sym)
                    if fut and fut.get("instrument_token"):
                        tokens.add(int(fut["instrument_token"]))
        return sorted(tokens)

    def _subscribe_tokens(self, tokens: list[int]) -> None:
        clean = [int(t) for t in tokens if t and int(t) > 0]
        if not clean or not self.ticker:
            return
        try:
            if hasattr(self.ticker, "is_connected") and not self.ticker.is_connected():
                return
            self.ticker.subscribe(clean)
            mode = getattr(self.ticker, "MODE_FULL", "full")
            self.ticker.set_mode(mode, clean)
        except Exception as e:
            log.debug(f"WebSocket subscribe warning for {clean}: {e}")

    def _subscribe_active_tokens(self) -> None:
        self._subscribe_tokens(self.get_active_tokens())

    def _save_state(self) -> None:
        try:
            os.makedirs(os.path.dirname(self.state_file) or ".", exist_ok=True)
            payload = {
                "date": self._now_fn().strftime("%Y-%m-%d"),
                "mode": "PAPER" if self.paper_trading else "LIVE",
                "paused": bool(self.paused),
                "daily_realized_pnl": round(self.daily_realized_pnl, 2),
                "daily_losses_count": int(self.daily_losses_count),
                "daily_loss_cap_reached": bool(self.daily_loss_cap_reached),
                "peak_capital_deployed": round(self.peak_capital_deployed, 2),
                "s1_entered_today": sorted(self.s1_entered_today),
                "s1_reentry_watch": self.s1_reentry_watch,
                "s3_entered_today": sorted(self.s3_entered_today),
                "s3_auto_entries_today": int(self.s3_auto_entries_today),
                "s3_sl_hit_today": bool(self.s3_sl_hit_today),
                "s4_entered_today": sorted(self.s4_entered_today),
                "s4_entries_count": self.s4_entries_count,
                "s4_used_buckets": self.s4_used_buckets,
                "s4_reentry_watch": self.s4_reentry_watch,
                "positions": self.positions,
                "trade_markers_log": self.trade_markers_log[:500],
                "events_log": self.events_log[:500],
                "event_seq": int(self._event_seq),
            }
            tmp_path = f"{self.state_file}.tmp"
            with open(tmp_path, "w", encoding="utf-8") as f:
                json.dump(payload, f, indent=2)
            os.replace(tmp_path, self.state_file)
        except Exception as e:
            log.warning(f"Failed saving state: {e}")

    def _load_state(self) -> None:
        if not os.path.exists(self.state_file):
            return
        try:
            with open(self.state_file, "r", encoding="utf-8") as f:
                data = json.load(f)
            today_str = self._now_fn().strftime("%Y-%m-%d")
            expected_mode = "PAPER" if self.paper_trading else "LIVE"
            saved_mode = data.get("mode", expected_mode)
            if data.get("date") == today_str and saved_mode == expected_mode:
                self.paused = bool(data.get("paused", False))
                self.daily_realized_pnl = float(data.get("daily_realized_pnl", 0.0))
                self.daily_losses_count = int(data.get("daily_losses_count", 0))
                self.daily_loss_cap_reached = bool(
                    data.get("daily_loss_cap_reached", False)
                    or (self.max_losses_per_day > 0 and self.daily_losses_count >= self.max_losses_per_day)
                )
                self.peak_capital_deployed = float(data.get("peak_capital_deployed", 0.0))
                self.s1_entered_today = set(data.get("s1_entered_today", []))
                self.s1_reentry_watch = data.get("s1_reentry_watch", {})
                self.s3_entered_today = set(data.get("s3_entered_today", []))
                self.s3_auto_entries_today = int(data.get("s3_auto_entries_today", 0))
                self.s3_sl_hit_today = bool(data.get("s3_sl_hit_today", False))
                self.s4_entered_today = set(data.get("s4_entered_today", []))
                self.s4_entries_count = {str(k): int(v) for k, v in (data.get("s4_entries_count") or {}).items()}
                self.s4_used_buckets = {str(k): list(v) for k, v in (data.get("s4_used_buckets") or {}).items()}
                self.s4_reentry_watch = data.get("s4_reentry_watch", {})
                self.positions = data.get("positions", {})
                self.trade_markers_log = list(data.get("trade_markers_log", []))[:500]
                self.events_log = list(data.get("events_log", []))[:500]
                self._event_seq = int(data.get("event_seq", len(self.events_log)))
                if self.positions:
                    log.info(f"Restored {len(self.positions)} {expected_mode} position(s) from {self.state_file}.")
            elif saved_mode == expected_mode:
                saved_date = str(data.get("date") or "")
                carried = {}
                for pid, pos in (data.get("positions") or {}).items():
                    if isinstance(pos, dict) and pos.get("strategy") == "S3" and bool(pos.get("btst", False)):
                        pos_copy = dict(pos)
                        pos_copy.setdefault("entry_date", saved_date)
                        carried[pid] = pos_copy
                if carried:
                    self.positions = carried
                    self.peak_capital_deployed = sum(float(p.get("capital_deployed") or 0.0) for p in carried.values())
                    self.trade_markers_log = list(data.get("trade_markers_log", []))[:500]
                    self.events_log = list(data.get("events_log", []))[:500]
                    self._event_seq = int(data.get("event_seq", len(self.events_log)))
                    log.info(
                        f"Restored {len(carried)} carried S3 BTST {expected_mode} position(s) "
                        f"from {saved_date} via {self.state_file}."
                    )
        except Exception as e:
            log.warning(f"Failed loading state: {e}")

    def _current_deployed_capital(self, strategy: str | None = None) -> float:
        """Return currently deployed option/hedge capital across open positions (optionally filtered by strategy)."""
        total = 0.0
        with self.lock:
            for pos in self.positions.values():
                if strategy and pos.get("strategy") != strategy:
                    continue
                for key in ("main_leg", "hedge_leg"):
                    leg = pos.get(key)
                    if leg:
                        total += float(leg.get("entry_price") or 0.0) * int(leg.get("qty") or 0)
        return round(total, 2)

    def _available_budget_for_strategy(self, cfg_dict: dict, strategy: str) -> float | None:
        """Return remaining capital available under strategy sub-budget and defaults.total_capital_limit (None if uncapped)."""
        limits = []
        tot_limit = float(self.defaults.get("total_capital_limit") or 0.0)
        if tot_limit > 0:
            limits.append(tot_limit - self._current_deployed_capital())
        strat_budget = float(cfg_dict.get("max_total_capital_budget") or 0.0)
        if strat_budget > 0:
            limits.append(strat_budget - self._current_deployed_capital(strategy=strategy))
        if not limits:
            return None
        return round(min(limits), 2)

    def _strategy_cfg_for(self, strat: str) -> dict:
        """Return the config dictionary corresponding to strategy id ('S1'..'S4')."""
        return {
            "S1": self.s1_cfg,
            "S2": self.s2_cfg,
            "S3": self.s3_cfg,
            "S4": self.s4_cfg,
        }.get(str(strat).upper(), {})

    # ------------------------------------------------------------------
    # Event Bus & Trade Markers (for Low-Latency SSE & Notifications)
    # ------------------------------------------------------------------

    def subscribe_events(self) -> queue.Queue:
        q: queue.Queue = queue.Queue(maxsize=256)
        with self.lock:
            self._event_subscribers.add(q)
        return q

    def unsubscribe_events(self, q: queue.Queue) -> None:
        with self.lock:
            self._event_subscribers.discard(q)

    def _push_sse_payload(self, event_type: str, payload: dict, persist: bool = False) -> dict:
        with self.lock:
            if persist:
                self._event_seq += 1
                ev_id = self._event_seq
            else:
                ev_id = None
            envelope = {
                "type": event_type,
                "id": ev_id,
                "ts_ms": int(self._time_fn() * 1000),
                "ts_iso": self._now_fn().isoformat(),
                **payload,
            }
            if persist:
                self.events_log.insert(0, envelope)
                self.events_log = self.events_log[:500]
            subs = list(self._event_subscribers)
        for q in subs:
            try:
                q.put_nowait(envelope)
            except queue.Full:
                try:
                    q.get_nowait()
                    q.put_nowait(envelope)
                except Exception:
                    pass
        return envelope

    def get_events_since(self, since_id: int = 0) -> list[dict]:
        with self.lock:
            matched = [e for e in self.events_log if int(e.get("id") or 0) > int(since_id)]
        matched.sort(key=lambda e: int(e.get("id") or 0))
        return matched

    def get_trade_markers(self, symbol: str | None = None) -> list[dict]:
        sym_up = _root_symbol(symbol) if symbol else None
        with self.lock:
            rows = list(self.trade_markers_log)
        if sym_up:
            rows = [m for m in rows if _root_symbol(m.get("symbol", "")) == sym_up]
        rows.sort(key=lambda m: int(m.get("time") or 0))
        return rows

    def _record_trade_marker(
        self,
        tradingsymbol: str,
        side: str,
        qty: int,
        price: float,
        tag: str,
        order_id: str = "",
        realized_pnl: float | None = None,
    ) -> None:
        sym = _root_symbol(tradingsymbol)
        tag_u = str(tag or "").upper()
        strategy = (
            "S1" if tag_u.startswith("S1")
            else ("S2" if tag_u.startswith("S2") else ("S3" if tag_u.startswith("S3") else ("S4" if tag_u.startswith("S4") else "BOT")))
        )
        marker = {
            "id": str(order_id or f"mk-{int(self._time_fn() * 1000)}"),
            "time": int(self._time_fn()),
            "ts_iso": self._now_fn().isoformat(),
            "symbol": sym,
            "tradingsymbol": tradingsymbol,
            "side": side.upper(),
            "quantity": int(qty),
            "price": round(float(price), 2),
            "strategy": strategy,
            "reason": tag,
            "realizedPnl": round(float(realized_pnl), 2) if realized_pnl is not None else None,
            "mode": "PAPER" if self.paper_trading else "LIVE",
        }
        with self.lock:
            self.trade_markers_log.insert(0, marker)
            self.trade_markers_log = self.trade_markers_log[:500]
        self._push_sse_payload("trade.executed", {"trade": marker}, persist=True)

    def _live_broker_block_reason(self) -> str | None:
        """Prevent LIVE orders or live state mutation when running on OfflineMConnect or awaiting OTP."""
        if self.paper_trading:
            return None
        if getattr(self.mconnect, "is_offline_stub", False) or getattr(self.mconnect, "awaiting_otp", False):
            return f"Live broker offline ({self.broker_auth_state}); complete daily OTP before LIVE trading."
        if self.broker_auth_state != "CONNECTED":
            return f"Broker auth state is {self.broker_auth_state}; complete daily OTP before LIVE trading."
        return None

    def set_paused(self, paused: bool) -> tuple[bool, str]:
        """Pause or resume all automated entries, rotations, hedges, and automated exits."""
        with self.lock:
            self.paused = bool(paused)
            self._save_state()
        msg = (
            "Bot paused (all automated orders halted; manual Square Off remains active)."
            if self.paused
            else "Bot resumed."
        )
        log.info(f"[{'PAUSED' if self.paused else 'RESUMED'}] {msg}")
        self._push_sse_payload("health.updated", {"paused": self.paused}, persist=False)
        return True, msg

    def _persist_paper_trading_config(self, config_path: str, enabled: bool) -> bool:
        """Update `defaults.paper_trading` in YAML while preserving comments and formatting."""
        import re

        try:
            if not config_path or not os.path.exists(config_path):
                return False
            with open(config_path, "r", encoding="utf-8") as f:
                raw = f.read()
            val = "true" if enabled else "false"
            updated, count = re.subn(
                r"^(\s*paper_trading:\s*)(?:true|false)(.*)$",
                rf"\g<1>{val}\g<2>",
                raw,
                count=1,
                flags=re.IGNORECASE | re.MULTILINE,
            )
            if count == 0:
                return False
            with open(config_path, "w", encoding="utf-8") as f:
                f.write(updated)
            return True
        except Exception as e:
            log.warning(f"Failed persisting paper_trading to {config_path}: {e}")
            return False

    def set_paper_trading(self, enabled: bool, *, persist_path: str | None = None) -> tuple[bool, str]:
        """Switch cleanly between PAPER and LIVE with isolated state files and offline stub guard."""
        target = bool(enabled)
        with self.lock:
            if not target and getattr(self.mconnect, "is_offline_stub", False):
                return False, "Cannot switch to LIVE mode on OfflineMConnect stub without broker login."
            if target == self.paper_trading:
                saved = self._persist_paper_trading_config(persist_path, target) if persist_path else False
                mode_lbl = "PAPER" if target else "LIVE"
                suffix = f" (saved to {persist_path})" if saved else ""
                return True, f"Mode already set to {mode_lbl}{suffix}."
            self._save_state()
            self.paper_trading = target
            self.defaults["paper_trading"] = target
            self.state_file = self._paper_state_file if target else self._live_state_file
            self.positions.clear()
            self.s1_entered_today.clear()
            self.s1_reentry_watch.clear()
            self.s4_entered_today.clear()
            self.s4_entries_count.clear()
            self.s4_used_buckets.clear()
            self.s4_reentry_watch.clear()
            self.closed_trades_log.clear()
            self.recent_orders_log.clear()
            self.trade_markers_log.clear()
            self.events_log.clear()
            self._event_seq = 0
            self.last_candle_ts.clear()
            self.daily_realized_pnl = 0.0
            self.daily_losses_count = 0
            self.daily_loss_cap_reached = False
            self.peak_capital_deployed = 0.0
            self.shutdown_triggered = False
            self.eod_done_today = False
            self._auto_exit_failures.clear()
            self._auto_hedge_failures.clear()
            self._load_state()
            self._subscribe_active_tokens()
            saved = self._persist_paper_trading_config(persist_path, target) if persist_path else False
        mode_lbl = "PAPER" if target else "LIVE"
        suffix = f" (saved to {persist_path})" if saved else ""
        log.info(f"[MODE] Switched to {mode_lbl} (state={self.state_file}, open={len(self.positions)}){suffix}.")
        self._push_sse_payload("health.updated", {"mode": mode_lbl}, persist=False)
        return True, f"Mode set to {mode_lbl}{suffix}."

    def _is_auto_retry_blocked(self, store: dict[str, dict], pos_id: str) -> tuple[bool, str]:
        with self.lock:
            rec = store.get(pos_id)
            if not rec:
                return False, ""
            if rec.get("blocked"):
                return True, str(rec.get("last_error") or "repeated order failure")
            if self._time_fn() < float(rec.get("next_ts") or 0.0):
                return True, "cooldown active"
            return False, ""

    def _record_auto_failure(
        self,
        store: dict[str, dict],
        pos_id: str,
        action_label: str,
        err: str,
        is_exit: bool | None = None,
    ) -> None:
        err_l = str(err or "").lower()
        is_hard_rms = any(
            k in err_l
            for k in ("fund limit insufficient", "insufficient", "margin", "rms:", "order rejected", "session expired")
        )
        urgent_exit = (action_label in ("exit", "partial_close")) if is_exit is None else bool(is_exit)
        # Keep halting repeated hard RMS rejections (avoids infinite retry storm),
        # but NEVER permanently halt urgent exits on transient unfilled/IOC/timeout errors.
        never_halt = urgent_exit and not is_hard_rms
        max_attempts = 2 if is_hard_rms else 3
        with self.lock:
            rec = store.get(pos_id) or {"count": 0, "next_ts": 0.0, "blocked": False, "last_error": ""}
            count = int(rec.get("count", 0)) + 1
            blocked = (not never_halt) and (count >= max_attempts)
            cooldown = min(30.0, 10.0 * count) if never_halt else (30.0 * count)
            store[pos_id] = {
                "count": count,
                "next_ts": self._time_fn() + cooldown,
                "blocked": blocked,
                "last_error": str(err)[:220],
            }
        if blocked:
            msg = (
                f"Automated {action_label} HALTED for {pos_id} after {count} failed broker order(s): {err}. "
                "Use manual Square Off or Drop if already closed on broker."
            )
            log.critical(f"[ORDER GUARD] {msg}")
            self._push_sse_payload("order.halted", {"pos_id": pos_id, "action": action_label, "reason": msg}, persist=True)
        else:
            log.warning(
                f"[ORDER GUARD] Automated {action_label} for {pos_id} failed "
                f"(attempt {count}{'' if never_halt else f'/{max_attempts}'}: {err}); "
                f"retrying after {cooldown:.0f}s."
            )
            if urgent_exit:
                self._push_sse_payload(
                    "order.exit_retry",
                    {"pos_id": pos_id, "action": action_label, "attempt": count, "cooldown_sec": cooldown, "reason": str(err)[:220]},
                    persist=True,
                )

    def _clear_auto_failures(self, pos_id: str) -> None:
        with self.lock:
            self._auto_exit_failures.pop(pos_id, None)
            self._auto_hedge_failures.pop(pos_id, None)

    def _can_open_new_trade(self) -> tuple[bool, str]:
        """Universal pre-entry risk gate (live auth readiness, capital loss shutdown, daily max losses)."""
        block_reason = self._live_broker_block_reason()
        if block_reason:
            return False, block_reason
        if self.shutdown_triggered:
            return False, f"Trading halted due to {int(round(self.max_capital_loss_pct))}% capital loss circuit breaker."
        if self.max_losses_per_day > 0 and (self.daily_loss_cap_reached or self.daily_losses_count >= self.max_losses_per_day):
            self.daily_loss_cap_reached = True
            return False, f"Daily loss cap reached ({self.daily_losses_count}/{self.max_losses_per_day} losses). Trading halted for today."
        return True, "OK"

    def _record_closed_trade_pnl(self, pnl: float, context: str = "", prior_realized_pnl: float = 0.0) -> bool:
        """
        Add closed P&L to daily_realized_pnl and increment daily_losses_count if full trade <= 0.
        Returns True when daily loss cap (max_losses_per_day) is triggered.
        """
        with self.lock:
            self.daily_realized_pnl += float(pnl)
            trade_net = float(prior_realized_pnl) + float(pnl)
            if trade_net <= 0:
                self.daily_losses_count += 1
                if self.max_losses_per_day > 0 and self.daily_losses_count >= self.max_losses_per_day:
                    if not self.daily_loss_cap_reached:
                        self.daily_loss_cap_reached = True
                        self.s1_reentry_watch.clear()
                        self.s4_reentry_watch.clear()
                        log.critical(
                            f"[UNIVERSAL DAILY LOSS CAP] {self.daily_losses_count}/{self.max_losses_per_day} "
                            f"losses reached ({context}). Halting new entries & rotations for today."
                        )
            self._save_state()
            return self.daily_loss_cap_reached

    # ------------------------------------------------------------------
    # Market Data & Quote Helpers
    # ------------------------------------------------------------------

    def process_tick(self, tick: dict) -> None:
        token = tick.get("instrument_token")
        if not token:
            return
        tok_int = int(token)
        now_ts = time.time()
        enriched = dict(tick)
        enriched["received_at"] = now_ts
        should_emit = False
        with self.lock:
            self.ticks_by_token[tok_int] = enriched
            if self._event_subscribers:
                last_emit = self._last_tick_emit_ts.get(tok_int, 0.0)
                if (now_ts - last_emit) >= 0.25:
                    self._last_tick_emit_ts[tok_int] = now_ts
                    should_emit = True
        if should_emit:
            c = self.catalog.by_token.get(tok_int)
            if c:
                sym = c.get("tradingsymbol") or c.get("symbol") or ""
                ltp = float(enriched.get("last_price") or 0.0)
                if sym and ltp > 0:
                    depth = enriched.get("depth") if isinstance(enriched.get("depth"), dict) else {}
                    buys = depth.get("buy") or []
                    asks = depth.get("ask") or []
                    tick_sz = float(c.get("tick_size") or 0.05)
                    bid = float(buys[0].get("price") or 0) if buys and float(buys[0].get("price") or 0) > 0 else ltp
                    ask = float(asks[0].get("price") or 0) if asks and float(asks[0].get("price") or 0) > 0 else round(ltp + tick_sz, 2)
                    self._push_sse_payload(
                        "tick",
                        {"symbol": sym.upper(), "bid": round(bid, 2), "ask": round(ask, 2), "timestamp": int(now_ts * 1000)},
                        persist=False,
                    )

    def _fetch_5m_candles(self, exchange: str, token: int, lookback_days: int = 5):
        """Fetch 5m candles using bar-aligned CandleCache for live MConnect sessions."""
        if fetch_5m_candles is _ORIG_FETCH_5M_CANDLES and hasattr(self.mconnect, "request_session"):
            with self.lock:
                tick = self.ticks_by_token.get(int(token))
            ws_ltp = float(tick["last_price"]) if tick and float(tick.get("last_price") or 0) > 0 else None
            return self._candle_cache.get_5m_candles(
                self.mconnect,
                exchange,
                int(token),
                lookback_days=lookback_days,
                live_ltp=ws_ltp,
                fetch_fn=fetch_5m_candles,
            )
        return fetch_5m_candles(self.mconnect, exchange, int(token))

    def _get_live_quote(self, exchange: str, tradingsymbol: str, token: int) -> tuple[dict | None, str]:
        with self.lock:
            tick = self.ticks_by_token.get(int(token)) if token else None
        if tick:
            # Prefer WebSocket ticks only when genuinely fresh (<= 10s); otherwise refresh via REST
            ws_ttl = min(self.max_ltp_age, 10.0)
            ok, reason = validate_quote_guard(tick, self.max_spread_pct, ws_ttl)
            if ok:
                return tick, "WS"
            log.debug(f"WS tick guard fallback for {tradingsymbol}: {reason}")

        rest_tick = fetch_rest_quote(self.mconnect, exchange, tradingsymbol)
        if not rest_tick:
            return None, f"Quote unavailable for {exchange}:{tradingsymbol}"
        ok, reason = validate_quote_guard(rest_tick, self.max_spread_pct, self.max_ltp_age)
        if not ok:
            return None, reason
        return rest_tick, "REST"

    def _get_spot_price(self, symbol: str) -> float | None:
        sym = symbol.strip().upper()
        eq = self.catalog.eq_by_symbol.get(sym)
        if eq:
            q_sym = eq.get("quote_symbol") or eq["tradingsymbol"]
            tick, _ = self._get_live_quote("NSE", q_sym, eq["instrument_token"])
            if tick and float(tick.get("last_price") or 0) > 0:
                return float(tick["last_price"])
        fut = self.catalog.get_current_month_future(sym)
        if fut:
            exch = fut.get("exchange", "NFO")
            tick, _ = self._get_live_quote(exch, fut["tradingsymbol"], fut["instrument_token"])
            if tick and float(tick.get("last_price") or 0) > 0:
                return float(tick["last_price"])
        return None

    def _execute_leg_order(
        self,
        contract: dict,
        side: str,
        qty: int,
        tag: str,
        emit_marker: bool = True,
        is_exit: bool = False,
    ) -> tuple[bool, float, str]:
        exch = contract["exchange"]
        tsym = contract["tradingsymbol"]
        token = int(contract["instrument_token"])
        block_reason = self._live_broker_block_reason()
        if block_reason:
            log.warning(f"Blocked LIVE order {side} {tsym} ({tag}): {block_reason}")
            return False, 0.0, block_reason
        cat_tick = self.catalog.get_tick_size(token=token) if token in self.catalog.by_token else 0.0
        tick_sz = cat_tick if cat_tick > 0 else float(contract.get("tick_size") or 0.05)

        tick, src = self._get_live_quote(exch, tsym, token)
        if not tick:
            return False, 0.0, f"Quote guard blocked {tsym}: {src}"

        # Urgent exits use escalating IOC -> wider IOC -> DAY marketable-limit ladder;
        # normal entries keep configured mode then MARKETABLE_IOC fallback.
        if is_exit:
            attempts = [
                ("MARKETABLE_IOC", "IOC", 0.005),
                ("MARKETABLE_IOC", "IOC", 0.015),
                ("MARKETABLE_IOC", "DAY", 0.025),
            ]
        else:
            mkt_buf = min(max(self.max_spread_pct / 100.0, 0.005), 0.02)
            attempts = [(self.order_price_type, self.order_validity, 0.005)]
            if str(self.order_price_type).upper() == "BEST_BID":
                attempts.append(("MARKETABLE_IOC", self.order_validity, mkt_buf))

        def _submit(t_step: float, pmode: str, val_mode: str, buf_pct: float, ord_qty: int):
            px = extract_execution_price(
                tick=tick,
                side=side,
                order_price_type=pmode,
                tick_size=t_step,
                fallback_buffer_pct=buf_pct,
            )
            return place_strategy_order(
                mconnect=self.mconnect,
                tradingsymbol=tsym,
                exchange=exch,
                transaction_type=side,
                quantity=ord_qty,
                price=px,
                product_type=self.product_type,
                order_type=self.order_type,
                validity=val_mode,
                tag=tag,
                paper_trading=self.paper_trading,
            )

        remaining_qty = int(qty)
        total_filled = 0
        filled_value = 0.0
        last_oid = ""
        last_msg = ""

        for idx, (pmode, val_mode, buf_pct) in enumerate(attempts):
            if remaining_qty <= 0:
                break
            if idx > 0:
                tick, _ = self._get_live_quote(exch, tsym, token)
                if not tick:
                    break
            ok, oid, fill_px, msg = _submit(tick_sz, pmode, val_mode, buf_pct, remaining_qty)
            if not ok and "multiple of" in msg.lower():
                m_tick = re.search(r"multiple of\s+([0-9]+(?:\.[0-9]+)?)", msg, re.I)
                if m_tick:
                    tick_sz = float(m_tick.group(1))
                    ok, oid, fill_px, msg = _submit(tick_sz, pmode, val_mode, buf_pct, remaining_qty)
            last_msg = msg
            if oid:
                last_oid = str(oid)
            if ok:
                m_part = re.search(r"PARTIAL_FILLED:(\d+):", msg)
                if m_part:
                    fqty = min(remaining_qty, max(0, int(m_part.group(1))))
                    total_filled += fqty
                    filled_value += float(fill_px) * fqty
                    remaining_qty -= fqty
                    log.warning(
                        f"[PARTIAL FILL] {side} {tsym}: filled {fqty}, total={total_filled}/{qty}, remaining={remaining_qty} ({val_mode}/{pmode})"
                    )
                    if remaining_qty > 0:
                        continue
                else:
                    total_filled += remaining_qty
                    filled_value += float(fill_px) * remaining_qty
                    remaining_qty = 0
                break
            if "ioc unfilled" not in msg.lower() and "cancelled" not in msg.lower():
                break

        if total_filled > 0 and remaining_qty == 0:
            avg_fill_px = round(filled_value / total_filled, 2)
            with self.lock:
                now_iso = self._now_fn().isoformat()
                self.recent_orders_log.insert(0, {
                    "id": str(last_oid or f"ord-{int(self._time_fn() * 1000)}"),
                    "symbolName": tsym,
                    "side": side,
                    "type": self.order_type,
                    "quantity": int(total_filled),
                    "price": float(avg_fill_px),
                    "status": "FILLED",
                    "filledQuantity": int(total_filled),
                    "avgFillPrice": float(avg_fill_px),
                    "comment": tag,
                    "createdAt": now_iso,
                    "updatedAt": now_iso,
                })
                self.recent_orders_log = self.recent_orders_log[:100]
            if emit_marker:
                self._record_trade_marker(tsym, side, int(total_filled), float(avg_fill_px), tag, order_id=last_oid)
            self._subscribe_tokens([token])
            return True, avg_fill_px, last_msg

        if total_filled > 0:
            avg_fill_px = round(filled_value / total_filled, 2)
            return False, avg_fill_px, f"PARTIAL_FILLED:{total_filled}:{remaining_qty}:{last_msg}"
        return False, 0.0, last_msg

    def _partial_close_leg(self, leg: dict, close_qty: int, reason: str, tag: str) -> tuple[bool, float, float, str]:
        """Close a partial quantity of an open leg and return (ok, fill_px, realized_pnl, msg)."""
        if close_qty <= 0 or int(leg.get("qty", 0)) < close_qty:
            return False, 0.0, 0.0, f"Invalid partial close qty {close_qty}"
        close_side = "SELL" if leg["side"] == "BUY" else "BUY"
        contract = {
            "exchange": leg["exchange"],
            "tradingsymbol": leg["tradingsymbol"],
            "instrument_token": leg["token"],
            "tick_size": leg.get("tick_size", 0.05),
        }
        ok, exit_px, msg = self._execute_leg_order(contract, close_side, int(close_qty), tag, emit_marker=False, is_exit=True)
        if not ok:
            m_part = re.match(r"PARTIAL_FILLED:(\d+):(\d+):", msg)
            if m_part:
                fqty = int(m_part.group(1))
                pnl = (exit_px - leg["entry_price"]) * fqty if leg["side"] == "BUY" else (leg["entry_price"] - exit_px) * fqty
                with self.lock:
                    leg["qty"] = max(0, int(leg["qty"]) - fqty)
                    self._save_state()
                self._record_trade_marker(leg["tradingsymbol"], close_side, fqty, float(exit_px), tag, realized_pnl=pnl)
                return False, exit_px, round(pnl, 2), msg
            return False, 0.0, 0.0, msg
        if leg["side"] == "BUY":
            pnl = (exit_px - leg["entry_price"]) * int(close_qty)
        else:
            pnl = (leg["entry_price"] - exit_px) * int(close_qty)
        self._record_trade_marker(leg["tradingsymbol"], close_side, int(close_qty), float(exit_px), tag, realized_pnl=pnl)
        with self.lock:
            now_iso = self._now_fn().isoformat()
            self.closed_trades_log.insert(0, {
                "id": f"closed-{int(self._time_fn() * 1000)}-{len(self.closed_trades_log)}",
                "symbolName": leg["tradingsymbol"],
                "side": "LONG" if leg["side"] == "BUY" else "SHORT",
                "quantity": int(close_qty),
                "entryPrice": float(leg["entry_price"]),
                "exitPrice": float(exit_px),
                "realizedPnl": round(pnl, 2),
                "openedAt": now_iso,
                "closedAt": now_iso,
                "isPartialClose": True,
            })
            self.closed_trades_log = self.closed_trades_log[:100]
        log.info(f"Partial close {leg['tradingsymbol']} x{close_qty} ({reason}): P&L = Rs.{pnl:+,.2f}")
        return True, exit_px, round(pnl, 2), msg

    def _close_leg(self, leg: dict, reason: str, tag: str) -> tuple[bool, float, float, str]:
        close_side = "SELL" if leg["side"] == "BUY" else "BUY"
        contract = {
            "exchange": leg["exchange"],
            "tradingsymbol": leg["tradingsymbol"],
            "instrument_token": leg["token"],
            "tick_size": leg.get("tick_size", 0.05),
        }
        orig_qty = int(leg["qty"])
        ok, exit_px, msg = self._execute_leg_order(contract, close_side, orig_qty, tag, emit_marker=False, is_exit=True)
        if not ok:
            m_part = re.match(r"PARTIAL_FILLED:(\d+):(\d+):", msg)
            if m_part:
                fqty = int(m_part.group(1))
                pnl = (exit_px - leg["entry_price"]) * fqty if leg["side"] == "BUY" else (leg["entry_price"] - exit_px) * fqty
                with self.lock:
                    leg["qty"] = max(0, int(leg["qty"]) - fqty)
                    self._save_state()
                self._record_trade_marker(leg["tradingsymbol"], close_side, fqty, float(exit_px), tag, realized_pnl=pnl)
                return False, exit_px, round(pnl, 2), msg
            return False, 0.0, 0.0, msg
        if leg["side"] == "BUY":
            pnl = (exit_px - leg["entry_price"]) * orig_qty
        else:
            pnl = (leg["entry_price"] - exit_px) * orig_qty
        self._record_trade_marker(leg["tradingsymbol"], close_side, orig_qty, float(exit_px), tag, realized_pnl=pnl)
        with self.lock:
            now_iso = self._now_fn().isoformat()
            self.closed_trades_log.insert(0, {
                "id": f"closed-{int(self._time_fn() * 1000)}-{len(self.closed_trades_log)}",
                "symbolName": leg["tradingsymbol"],
                "side": "LONG" if leg["side"] == "BUY" else "SHORT",
                "quantity": int(leg["qty"]),
                "entryPrice": float(leg["entry_price"]),
                "exitPrice": float(exit_px),
                "realizedPnl": round(pnl, 2),
                "openedAt": now_iso,
                "closedAt": now_iso,
                "isPartialClose": False,
            })
            self.closed_trades_log = self.closed_trades_log[:100]
        log.info(f"Closed {leg['tradingsymbol']} ({reason}): P&L = Rs.{pnl:+,.2f}")
        return True, exit_px, round(pnl, 2), msg

    def _refresh_all_positions_mtm(self) -> dict[str, tuple[float, float]]:
        """
        Lock-free quote fetch for all active position legs (parallelized for REST fallbacks),
        then update leg last_ltp and compute (unrealized_pnl, capital_deployed) under brief lock.
        """
        with self.lock:
            leg_refs: list[tuple[str, str, str, str, int]] = []
            for pid, pos in self.positions.items():
                for key in ("main_leg", "hedge_leg", "future_leg"):
                    leg = pos.get(key)
                    if leg:
                        leg_refs.append((pid, key, leg["exchange"], leg["tradingsymbol"], int(leg["token"])))

        if not leg_refs:
            return {}

        fetched: dict[tuple[str, str], float] = {}
        if len(leg_refs) == 1:
            pid, key, exch, tsym, tok = leg_refs[0]
            tick, _ = self._get_live_quote(exch, tsym, tok)
            if tick and float(tick.get("last_price") or 0) > 0:
                fetched[(pid, key)] = float(tick["last_price"])
        else:
            futures = {
                self._quote_executor.submit(self._get_live_quote, exch, tsym, tok): (pid, key)
                for pid, key, exch, tsym, tok in leg_refs
            }
            for fut_res, (pid, key) in futures.items():
                try:
                    tick, _ = fut_res.result(timeout=10.0)
                    if tick and float(tick.get("last_price") or 0) > 0:
                        fetched[(pid, key)] = float(tick["last_price"])
                except Exception:
                    pass

        mtms: dict[str, tuple[float, float]] = {}
        with self.lock:
            for pid, pos in self.positions.items():
                unreal = 0.0
                for key in ("main_leg", "hedge_leg", "future_leg"):
                    leg = pos.get(key)
                    if not leg:
                        continue
                    ltp = fetched.get((pid, key), float(leg.get("last_ltp") or leg["entry_price"]))
                    leg["last_ltp"] = ltp
                    qty = int(leg["qty"])
                    if leg["side"] == "BUY":
                        unreal += (ltp - float(leg["entry_price"])) * qty
                    else:
                        unreal += (float(leg["entry_price"]) - ltp) * qty
                cap = float(pos.get("capital_deployed") or 1.0)
                mtms[pid] = (round(unreal, 2), cap)
        return mtms

    def _compute_position_mtm(self, pos: dict) -> tuple[float, float]:
        """Return (unrealized_pnl, current_capital_basis) without holding self.lock across REST I/O."""
        leg_refs = []
        with self.lock:
            for key in ("main_leg", "hedge_leg", "future_leg"):
                leg = pos.get(key)
                if leg:
                    leg_refs.append((key, leg["exchange"], leg["tradingsymbol"], int(leg["token"])))
        fetched: dict[str, float] = {}
        for key, exch, tsym, tok in leg_refs:
            tick, _ = self._get_live_quote(exch, tsym, tok)
            if tick and float(tick.get("last_price") or 0) > 0:
                fetched[key] = float(tick["last_price"])
        unreal = 0.0
        with self.lock:
            for key in ("main_leg", "hedge_leg", "future_leg"):
                leg = pos.get(key)
                if not leg:
                    continue
                ltp = fetched.get(key, float(leg.get("last_ltp") or leg["entry_price"]))
                leg["last_ltp"] = ltp
                qty = int(leg["qty"])
                if leg["side"] == "BUY":
                    unreal += (ltp - float(leg["entry_price"])) * qty
                else:
                    unreal += (float(leg["entry_price"]) - ltp) * qty
            cap = float(pos.get("capital_deployed") or 1.0)
        return round(unreal, 2), cap

    # ------------------------------------------------------------------
    # Strategy 1: Auto Call / Put From Dual Scan Links (NIFTY 5m EMA)
    # ------------------------------------------------------------------

    def _get_index_ema_regime(
        self,
        index_sym: str,
        fast_p: int,
        slow_p: int,
        bear_buf: float = 0.0,
        store_attr: str | None = None,
    ) -> tuple[str | None, str]:
        """Compute 5m EMA(Close, fast) vs EMA(Close, slow) direction ('CE'/'PE'/None) for an index."""
        sym_up = str(index_sym or "NIFTY").strip().upper()
        fut = self.catalog.get_current_month_future(sym_up)
        if not fut:
            return None, f"No active {sym_up} future contract for 5m EMA regime check."

        df = self._fetch_5m_candles("NFO", int(fut["instrument_token"]))
        direction, ema_f, ema_s, bar_ts = evaluate_ema_regime(
            df, fast_period=fast_p, slow_period=slow_p, bearish_buffer_pct=bear_buf
        )
        nf_metrics = extract_latest_adx_atr(df)
        nf_adx = round(nf_metrics["adx14"], 2) if nf_metrics else 0.0
        nf_atr_pct = round(nf_metrics["atr14_pct"], 4) if nf_metrics else 0.0
        opt_type = "CE" if direction == "BULLISH" else ("PE" if direction == "BEARISH" else None)
        if store_attr:
            with self.lock:
                setattr(self, store_attr, {
                    "symbol": sym_up,
                    "opt_type": opt_type,
                    "ema_fast": round(ema_f, 2),
                    "ema_slow": round(ema_s, 2),
                    "bearish_buffer_pct": bear_buf,
                    "adx14": nf_adx,
                    "atr14_pct": nf_atr_pct,
                    "bar_ts": bar_ts,
                })
        adx_tag = f" | ADX={nf_adx:.1f}, ATR={nf_atr_pct:.2f}%" if nf_metrics else ""
        if opt_type == "CE":
            return "CE", f"{sym_up} 5m EMA({fast_p})={ema_f:.2f} > EMA({slow_p})={ema_s:.2f}{adx_tag} -> CALL"
        if opt_type == "PE":
            return "PE", f"{sym_up} 5m EMA({fast_p})={ema_f:.2f} < EMA({slow_p})*{1 - bear_buf/100:.4f} ({ema_s:.2f}){adx_tag} -> PUT"
        return None, f"{sym_up} 5m EMA({fast_p})={ema_f:.2f} vs EMA({slow_p})={ema_s:.2f} inside neutral/buffer zone ({bear_buf:.2f}%){adx_tag}."

    def _get_s1_nifty_regime(self) -> tuple[str | None, str]:
        """
        Check NIFTY 5m EMA(Close, fast) vs EMA(Close, slow):
          - EMA(5) > EMA(20) -> 'CE' (activate Call scan link & buy Calls)
          - EMA(5) < EMA(20) -> 'PE' (activate Put scan link & buy Puts)
        """
        if not bool(self.s1_cfg.get("nifty_regime_filter_enabled", False)):
            fallback_opt = str(self.s1_cfg.get("initial_option_type", "CE")).strip().upper()
            return ("PE" if fallback_opt in ("PE", "PUT") else "CE"), "NIFTY regime filter disabled"

        return self._get_index_ema_regime(
            index_sym=str(self.s1_cfg.get("nifty_regime_symbol", "NIFTY")),
            fast_p=int(self.s1_cfg.get("nifty_fast_ema_period", 5)),
            slow_p=int(self.s1_cfg.get("nifty_slow_ema_period", 20)),
            bear_buf=float(self.s1_cfg.get("nifty_bearish_buffer_pct", 0.0) or 0.0),
            store_attr="s1_nifty_regime",
        )

    def _get_s1_scan_links(self, opt_type: str) -> list[str]:
        """Return Chartink scanner URLs for the active Strategy 1 direction ('CE' or 'PE')."""
        scanner_cfg = self.defaults.get("scanner", {})
        if str(opt_type).upper() == "PE":
            raw = self.s1_cfg.get("put_links") or scanner_cfg.get("put_links") or []
        else:
            raw = self.s1_cfg.get("call_links") or scanner_cfg.get("call_links") or scanner_cfg.get("links") or []
        return [str(u).strip() for u in (raw or []) if str(u).strip()]

    def _enter_strategy_1_call(
        self,
        sym: str,
        fut: dict,
        reentries_done: int = 0,
        tag: str = "S1_AUTO_CALL",
    ) -> tuple[bool, str]:
        return self._enter_strategy_1_option(sym, fut, opt_type="CE", reentries_done=reentries_done, tag=tag)

    def _evaluate_s1_adx_atr_entry(
        self,
        sym: str,
        fut: dict,
        reentries_done: int = 0,
    ) -> tuple[bool, int, str, dict | None]:
        """
        Apply Strategy 1 C2 (D2_ADX_RISING + D6_ADX_ATR_LOT_SCALING):
          - Gate fresh entries unless 5m Stock ADX(14) slope > 0
          - Scale position lots (2 / 3 / 4 lots) using Stock & Nifty ADX/ATR%
        """
        base_lots = max(1, int(self.s1_cfg.get("lots_per_position", 1)))
        req_rising = bool(self.s1_cfg.get("require_rising_adx", False))
        lot_scaling = bool(self.s1_cfg.get("adx_lot_scaling", False))
        max_entry_adx_raw = self.s1_cfg.get("max_entry_adx")
        max_entry_adx = float(max_entry_adx_raw) if max_entry_adx_raw is not None and float(max_entry_adx_raw) > 0 else None
        min_entry_atr_raw = self.s1_cfg.get("min_entry_atr_pct")
        min_entry_atr_pct = (
            float(min_entry_atr_raw)
            if min_entry_atr_raw is not None and float(min_entry_atr_raw) > 0
            else None
        )
        if not req_rising and not lot_scaling and max_entry_adx is None and min_entry_atr_pct is None:
            return True, base_lots, "fixed", None

        slope_bars = max(1, int(self.s1_cfg.get("adx_slope_bars", 3)))
        stock_df = self._fetch_5m_candles("NFO", int(fut["instrument_token"]))
        metrics = extract_latest_adx_atr(stock_df, period=14, slope_bars=slope_bars)
        if metrics is None:
            return True, base_lots, "candles_unavailable", None

        st_adx = float(metrics["adx14"])
        st_slope = float(metrics["adx14_slope"])
        st_atr_pct = float(metrics["atr14_pct"])

        if req_rising and reentries_done == 0 and st_slope <= 0.0:
            return (
                False,
                0,
                f"5m ADX(14) not rising (ADX={st_adx:.2f}, slope{slope_bars}={st_slope:+.2f})",
                metrics,
            )

        if max_entry_adx is not None and reentries_done == 0 and st_adx >= max_entry_adx:
            return (
                False,
                0,
                f"5m ADX(14) exhausted (ADX={st_adx:.2f} >= {max_entry_adx:.1f})",
                metrics,
            )

        if min_entry_atr_pct is not None and reentries_done == 0 and st_atr_pct < min_entry_atr_pct:
            return (
                False,
                0,
                f"5m ATR% too low (ATR={st_atr_pct:.2f}% < {min_entry_atr_pct:.2f}%)",
                metrics,
            )

        lots = base_lots
        tier = f"BASE_{base_lots}L"
        if lot_scaling:
            min_lots = max(1, int(self.s1_cfg.get("adx_lot_min_lots", 2)))
            max_lots = max(base_lots, int(self.s1_cfg.get("adx_lot_max_lots", 4)))
            high_atr = float(self.s1_cfg.get("lot_scale_high_atr_pct", 0.25))
            low_atr = float(self.s1_cfg.get("lot_scale_low_atr_pct", 0.20))
            max_st_adx = float(self.s1_cfg.get("lot_scale_max_stock_adx", 38.0))
            nf_min_adx = float(self.s1_cfg.get("lot_scale_nifty_adx", 28.0))
            nf_min_atr = float(self.s1_cfg.get("lot_scale_nifty_atr_pct", 0.14))
            nf_downgrade_raw = self.s1_cfg.get("lot_scale_min_nifty_adx")
            nf_downgrade_adx = (
                float(nf_downgrade_raw)
                if nf_downgrade_raw is not None and float(nf_downgrade_raw) > 0
                else None
            )

            with self.lock:
                nf_adx = float(self.s1_nifty_regime.get("adx14") or 0.0)
                nf_atr_pct = float(self.s1_nifty_regime.get("atr14_pct") or 0.0)

            low_nf_trend = nf_downgrade_adx is not None and nf_adx > 0.0 and nf_adx < nf_downgrade_adx
            if st_atr_pct >= high_atr and st_adx < max_st_adx and (nf_adx >= nf_min_adx or nf_atr_pct >= nf_min_atr):
                lots = max_lots
                tier = f"HIGH_{lots}L"
            elif st_atr_pct < low_atr or st_adx >= max_st_adx or low_nf_trend:
                lots = min_lots
                tier = f"LOW_{lots}L"
            else:
                lots = base_lots
                tier = f"BASE_{lots}L"

        lots_cap_raw = self.s1_cfg.get("max_lots_per_position")
        if lots_cap_raw is None:
            lots_cap_raw = self.defaults.get("max_lots_per_position")
        if lots_cap_raw is not None and int(lots_cap_raw) > 0:
            lots = min(lots, int(lots_cap_raw))

        note = f"{tier} (stADX={st_adx:.1f} [{st_slope:+.2f}], stATR={st_atr_pct:.2f}%, nfADX={nf_adx:.1f})" if lot_scaling else f"{tier} (stADX={st_adx:.1f} [{st_slope:+.2f}], stATR={st_atr_pct:.2f}%)"
        return True, lots, note, metrics

    def _s1_excluded_symbols(self) -> set[str]:
        """Return uppercase symbols excluded from Strategy 1 (index futures reserved for S4)."""
        raw = self.s1_cfg.get("exclude_symbols")
        if raw is None:
            raw = ["NIFTY", "BANKNIFTY", "FINNIFTY", "MIDCPNIFTY", "NIFTYNXT50", "SENSEX"]
        return {str(x).strip().upper() for x in raw if str(x).strip()}

    def _pick_s1_contract_for_expiry(
        self,
        sym: str,
        opt_type: str,
        spot: float,
        strike_order: list[str],
        lots: int,
        rem_budget: float | None,
        per_lot_limit: float,
        autofit_budget: bool,
        expiry: str | None,
    ) -> tuple[dict | None, dict | None, str | None, int]:
        """Select highest-priority S1 strike matching expiry, quote, lot autofit, and capital cap."""
        for smode in strike_order:
            c = self.catalog.pick_option_contract(sym, opt_type, spot, smode, expiry=expiry)
            if not c:
                continue
            q, _ = self._get_live_quote("NFO", c["tradingsymbol"], int(c["instrument_token"]))
            if not q:
                continue
            px = extract_execution_price(q, "BUY", self.order_price_type, float(c["tick_size"]))
            unit_cap = px * int(c["lot_size"])
            lots_use = lots

            # Optional ATP option scaler (e.g., 3 lots when <= +10% of option ATP, 2 lots when > +10%)
            if bool(self.s1_cfg.get("atp_lot_scaling", False)) and px > 0:
                opt_atp = extract_option_atp(q)
                if opt_atp > 0:
                    atp_ext_pct = ((px - opt_atp) / opt_atp) * 100.0
                    max_ext = float(self.s1_cfg.get("atp_scale_max_ext_pct", 10.0))
                    near_lots = max(1, int(self.s1_cfg.get("atp_scale_near_lots", 3)))
                    ext_lots = max(1, int(self.s1_cfg.get("atp_scale_extended_lots", 2)))
                    lots_use = near_lots if atp_ext_pct <= max_ext else ext_lots
                    lots_cap_raw = self.s1_cfg.get("max_lots_per_position")
                    if lots_cap_raw is None:
                        lots_cap_raw = self.defaults.get("max_lots_per_position")
                    if lots_cap_raw is not None and int(lots_cap_raw) > 0:
                        lots_use = min(lots_use, int(lots_cap_raw))
                    log.info(
                        f"[S1 {opt_type}] ATP scaler {sym} ({c['tradingsymbol']}): "
                        f"px={px:.2f} vs ATP={opt_atp:.2f} ({atp_ext_pct:+.1f}%) -> {lots_use}L"
                    )

            if rem_budget is not None and (unit_cap * lots_use) > rem_budget:
                lots_use = int(rem_budget // unit_cap) if (autofit_budget and unit_cap > 0) else 0
            if lots_use < 1:
                continue
            cap = unit_cap * lots_use
            if cap <= (per_lot_limit * lots_use):
                if lots_use < lots:
                    log.info(
                        f"[S1 {opt_type}] Autofit {sym} ({c.get('expiry')}): {lots}L -> {lots_use}L "
                        f"to fit free capital Rs.{rem_budget:,.0f}" if rem_budget is not None else
                        f"[S1 {opt_type}] Lot scale {sym} ({c.get('expiry')}): {lots}L -> {lots_use}L"
                    )
                return c, q, smode, lots_use
        return None, None, None, lots

    def _fit_hedge_qty(
        self,
        contract: dict,
        target_qty: int,
        fallback_lot_sz: int,
        rem_budget: float | None,
    ) -> tuple[int, int]:
        """Compute budget-fitted hedge lot quantity for contract."""
        h_lot_sz = int(contract.get("lot_size") or fallback_lot_sz or 1)
        h_qty = int(target_qty)
        h_tick, _ = self._get_live_quote("NFO", contract["tradingsymbol"], int(contract["instrument_token"]))
        if h_tick and rem_budget is not None:
            h_est_px = extract_execution_price(h_tick, "BUY", self.order_price_type, float(contract["tick_size"]))
            h_unit = h_est_px * h_lot_sz
            if h_unit > 0 and (h_est_px * h_qty) > rem_budget:
                h_qty = int(rem_budget // h_unit) * h_lot_sz
        return h_lot_sz, h_qty

    def _enter_strategy_1_option(
        self,
        sym: str,
        fut: dict,
        opt_type: str = "CE",
        reentries_done: int = 0,
        tag: str | None = None,
    ) -> tuple[bool, str]:
        """Select best CE/PE strike within max_capital_per_lot * lots and open Strategy 1 position."""
        sym_up = str(sym or "").strip().upper()
        if sym_up in self._s1_excluded_symbols():
            return False, f"{sym_up} excluded from Strategy 1 (index/reserved symbol)."
        opt_type = "PE" if str(opt_type).upper() in ("PE", "PUT") else "CE"
        order_tag = tag or ("S1_AUTO_CALL" if opt_type == "CE" else "S1_AUTO_PUT")

        ok_adx, lots, adx_note, adx_metrics = self._evaluate_s1_adx_atr_entry(sym, fut, reentries_done)
        if not ok_adx:
            log.info(f"[S1 {opt_type}] Skipped {sym}: {adx_note}")
            return False, adx_note

        per_lot_cap = self.s1_cfg.get("max_capital_per_lot")
        if per_lot_cap is not None and float(per_lot_cap) > 0:
            per_lot_limit = float(per_lot_cap)
        else:
            per_lot_limit = float(self.s1_cfg.get("max_capital_per_trade", 25000.0))
        max_cap = per_lot_limit * lots
        rem_budget = self._available_budget_for_strategy(self.s1_cfg, "S1")
        autofit_budget = bool(self.s1_cfg.get("autofit_lots_to_budget", True))
        if rem_budget is not None and rem_budget <= 0:
            log.info(f"[S1 {opt_type}] Skipped {sym}: S1/total capital budget exhausted (free Rs.{rem_budget:,.0f}).")
            return False, f"No free capital budget (Rs.{rem_budget:,.0f})"

        strike_order = self.s1_cfg.get("option_strike_order", ["ITM1", "ATM", "OTM1"])
        spot = self._get_spot_price(sym)
        if not spot:
            return False, f"Spot unavailable for {sym}"

        expiries = self.catalog.get_option_expiries(sym)
        primary_exp = expiries[0] if expiries else None
        chosen_contract, chosen_quote, chosen_mode, chosen_lots = self._pick_s1_contract_for_expiry(
            sym, opt_type, spot, strike_order, lots, rem_budget, per_lot_limit, autofit_budget, primary_exp
        )

        if not chosen_contract:
            if rem_budget is not None and rem_budget < max_cap:
                log.info(f"[S1 {opt_type}] Skipped {sym}: no strike fits within free budget Rs.{rem_budget:,.0f}")
                return False, f"Exceeds free capital budget (Rs.{rem_budget:,.0f})"
            log.info(
                f"[S1 {opt_type}] Skipped {sym}: no strike in {strike_order} fits "
                f"<= Rs.{max_cap:,.0f} ({lots} lot(s) @ Rs.{per_lot_limit:,.0f}/lot)"
            )
            return False, f"No {opt_type} strike <= Rs.{max_cap:,.0f}"

        lots = chosen_lots
        lot_sz = int(chosen_contract["lot_size"])
        qty = lot_sz * lots
        ok, entry_px, msg = self._execute_leg_order(chosen_contract, "BUY", qty, order_tag)
        if not ok:
            fallback_next = bool(self.s1_cfg.get("next_month_fallback_on_reject", True))
            cur_exp = str(chosen_contract.get("expiry") or primary_exp or "")
            later_month_exps = [e for e in expiries if e[:7] > cur_exp[:7]] if cur_exp else []
            next_exp = later_month_exps[0] if later_month_exps else (expiries[1] if len(expiries) >= 2 else None)
            if fallback_next and next_exp and next_exp != cur_exp and not self._live_broker_block_reason():
                log.warning(
                    f"[S1 {opt_type}] Current month {chosen_contract.get('exchange', 'NFO')}:{chosen_contract['tradingsymbol']} "
                    f"({cur_exp}) rejected ({msg}); trying next month expiry {next_exp} for {sym}."
                )
                nc, nq, nmode, nlots = self._pick_s1_contract_for_expiry(
                    sym, opt_type, spot, strike_order, chosen_lots, rem_budget, per_lot_limit, autofit_budget, next_exp
                )
                if nc:
                    nlot_sz = int(nc["lot_size"])
                    nqty = nlot_sz * nlots
                    ok2, entry_px2, msg2 = self._execute_leg_order(nc, "BUY", nqty, order_tag)
                    if ok2:
                        chosen_contract, chosen_quote, chosen_mode, lots = nc, nq, nmode, nlots
                        lot_sz, qty, ok, entry_px, msg = nlot_sz, nqty, True, entry_px2, msg2
                    else:
                        msg = (
                            f"{msg} | Next-month ({nc.get('exchange', 'NFO')}:{nc['tradingsymbol']} "
                            f"{nc.get('expiry', next_exp)}) rejected: {msg2}"
                        )
                else:
                    msg = f"{msg} | Next-month ({next_exp}) unavailable/over budget"
            if not ok:
                log.warning(f"[S1 {opt_type}] Entry failed for {sym}: {msg}")
                return False, msg

        cap_deployed = round(entry_px * qty, 2)
        hm = self._now_fn().strftime("%H:%M")
        with self.lock:
            self.positions[f"S1:{sym}"] = {
                "id": f"S1:{sym}",
                "strategy": "S1",
                "symbol": sym,
                "opt_type": opt_type,
                "fut_token": int(fut["instrument_token"]),
                "fut_symbol": fut["tradingsymbol"],
                "lots": lots,
                "lot_size": lot_sz,
                "multi_lot_stage": 0,
                "runner_sl_price": None,
                "reentries_done": reentries_done,
                "capital_deployed": cap_deployed,
                "realized_pnl": 0.0,
                "entry_ts": self._time_fn(),
                "entry_time": hm,
                "entry_adx_atr": adx_metrics,
                "adx_sizing_note": adx_note,
                "main_leg": {
                    "exchange": str(chosen_contract.get("exchange") or "NFO"),
                    "tradingsymbol": chosen_contract["tradingsymbol"],
                    "token": int(chosen_contract["instrument_token"]),
                    "tick_size": float(chosen_contract["tick_size"]),
                    "opt_type": opt_type,
                    "expiry": str(chosen_contract.get("expiry") or ""),
                    "strike_mode": chosen_mode,
                    "strike": float(chosen_contract["strike"]),
                    "side": "BUY",
                    "lot_size": lot_sz,
                    "qty": qty,
                    "entry_price": entry_px,
                    "last_ltp": float(chosen_quote["last_price"]),
                },
                "hedge_leg": None,
            }
            self.s1_entered_today.add(f"{sym}:{opt_type}")
            self.s1_reentry_watch.pop(sym, None)
            self.peak_capital_deployed += cap_deployed
            self._save_state()
        self._subscribe_tokens([int(fut["instrument_token"]), int(chosen_contract["instrument_token"])])
        if adx_metrics is not None:
            log.info(f"[S1 {opt_type}] Entered {sym}[{chosen_mode}] -> {adx_note}")
        return True, f"{sym}[{chosen_mode}]"

    def run_strategy_1_scan(self, force: bool = False) -> tuple[bool, str]:
        with self._s1_scan_lock:
            return self._run_strategy_1_scan_locked(force=force)

    def _fetch_sorted_scan_candidates(
        self,
        links: list[str],
        opt_type: str,
        excluded: set[str],
        sort_by_pct: bool,
    ) -> list[dict]:
        """Fetch Chartink screener links, filter excluded symbols, deduplicate, and optionally sort by %Change."""
        is_pe = str(opt_type).upper() == "PE"
        best_by_sym: dict[str, dict] = {}
        ordered_syms: list[str] = []
        for url in links:
            res = self.chartink.fetch_screener_candidates(url)
            for item in res or []:
                if not isinstance(item, dict):
                    continue
                sym = str(item.get("nsecode", "")).strip().upper()
                if not sym or sym in excluded:
                    continue
                row = dict(item, nsecode=sym)
                if sym not in best_by_sym:
                    best_by_sym[sym] = row
                    ordered_syms.append(sym)
                elif sort_by_pct:
                    new_pct = parse_pct_change(row)
                    old_pct = parse_pct_change(best_by_sym[sym])
                    if new_pct is not None and (
                        old_pct is None or (new_pct < old_pct if is_pe else new_pct > old_pct)
                    ):
                        best_by_sym[sym] = row
        collected_items = [best_by_sym[s] for s in ordered_syms]
        if sort_by_pct:
            collected_items = sort_candidates_by_pct_change(collected_items, opt_type=opt_type)
        return collected_items

    def _run_strategy_1_scan_locked(self, force: bool = False) -> tuple[bool, str]:
        if not self.s1_cfg.get("enabled", True):
            return False, "Strategy 1 is disabled in config."
        can_trade, gate_msg = self._can_open_new_trade()
        if not can_trade:
            return False, gate_msg
        if self.paused and not force:
            return False, "Bot is paused."

        now = self._now_fn()
        hm = now.strftime("%H:%M")
        start_hm = str(self.s1_cfg.get("fresh_entry_start_time", "09:30"))
        fallback_cutoff = str(self.s1_cfg.get("fresh_entry_cutoff_time", "11:30"))
        ce_cutoff = str(self.s1_cfg.get("ce_fresh_entry_cutoff_time") or fallback_cutoff)
        pe_cutoff = str(self.s1_cfg.get("pe_fresh_entry_cutoff_time") or fallback_cutoff)
        max_cutoff = max(ce_cutoff, pe_cutoff)
        if not force and not (start_hm <= hm <= max_cutoff):
            return False, f"Outside Strategy 1 entry window ({start_hm}-{max_cutoff}, now {hm})."

        with self.lock:
            s1_open = [p for p in self.positions.values() if p.get("strategy") == "S1"]
            max_open = int(self.s1_cfg.get("max_open_positions", 2))
            if len(s1_open) >= max_open:
                return False, f"Strategy 1 already at max positions ({len(s1_open)}/{max_open})."

        both_sides = bool(self.s1_cfg.get("both_sides_enabled", False))
        regime_enabled = bool(self.s1_cfg.get("nifty_regime_filter_enabled", False))
        reg_opt, regime_msg = self._get_s1_nifty_regime()
        if not both_sides and not reg_opt:
            return False, f"Strategy 1 paused: {regime_msg}"

        scanner_cfg = self.defaults.get("scanner", {}) or {}
        raw_top_n = self.s1_cfg.get("look_top_n")
        if raw_top_n is None:
            raw_top_n = scanner_cfg.get("pick_fresh_top_n", 3)
        look_top_n = int(raw_top_n)
        sort_by_pct = bool(
            self.s1_cfg.get("sort_by_pct_change", scanner_cfg.get("sort_by_pct_change", True))
        )
        excluded = self._s1_excluded_symbols()

        if both_sides:
            ce_req_reg = bool(self.s1_cfg.get("ce_require_nifty_regime", regime_enabled))
            pe_req_reg = bool(self.s1_cfg.get("pe_require_nifty_regime", False))
            side_specs = [
                ("CE", ce_cutoff, ce_req_reg, int(self.s1_cfg.get("ce_max_open_positions", 2))),
                ("PE", pe_cutoff, pe_req_reg, int(self.s1_cfg.get("pe_max_open_positions", 2))),
            ]
        else:
            side_specs = [(reg_opt, pe_cutoff if reg_opt == "PE" else ce_cutoff, False, max_open)]

        entered = []
        notes = []
        all_scan_candidates: list[str] = []
        for opt_type, dir_cutoff, req_regime, side_max_open in side_specs:
            if not force and not (start_hm <= hm <= dir_cutoff):
                notes.append(f"{opt_type}: outside window ({start_hm}-{dir_cutoff})")
                continue
            if req_regime and reg_opt != opt_type:
                notes.append(f"{opt_type}: gated by NIFTY regime ({regime_msg})")
                continue

            links = self._get_s1_scan_links(opt_type)
            if not links:
                lbl = "Call (CE)" if opt_type == "CE" else "Put (PE)"
                if not both_sides:
                    return False, f"No Chartink {lbl} scan links configured ({regime_msg})."
                notes.append(f"{opt_type}: no scan links")
                continue

            collected_items = self._fetch_sorted_scan_candidates(links, opt_type, excluded, sort_by_pct)
            candidates = [it["nsecode"] for it in collected_items]
            for s in candidates[:max(look_top_n, 10)]:
                if s not in all_scan_candidates:
                    all_scan_candidates.append(s)

            top_preview = ", ".join(
                f"{it['nsecode']}({pct:+.2f}%)" if (pct := parse_pct_change(it)) is not None else it["nsecode"]
                for it in collected_items[:look_top_n]
            )
            if top_preview:
                log.info(
                    f"[S1 SCAN] {opt_type} Top-{look_top_n}"
                    f"{' (%Change sorted)' if sort_by_pct else ''}: {top_preview}"
                )

            side_entered = []
            for sym in candidates[:look_top_n]:
                with self.lock:
                    s1_open_list = [p for p in self.positions.values() if p.get("strategy") == "S1"]
                    side_open_cnt = sum(
                        1
                        for p in s1_open_list
                        if str((p.get("main_leg") or {}).get("opt_type") or p.get("opt_type") or "").upper() == opt_type
                    )
                    if len(s1_open_list) >= max_open or side_open_cnt >= side_max_open:
                        break
                    if (
                        f"{sym}:{opt_type}" in self.s1_entered_today
                        or sym in self.s1_entered_today
                        or f"S1:{sym}" in self.positions
                    ):
                        continue

                fut = self.catalog.get_current_month_future(sym)
                if not fut:
                    continue
                ok, label = self._enter_strategy_1_option(sym, fut, opt_type=opt_type, reentries_done=0)
                if ok:
                    side_entered.append(f"{opt_type}:{label}" if both_sides else label)
            entered.extend(side_entered)
            if not side_entered:
                notes.append(f"{opt_type}: checked {min(look_top_n, len(candidates))}")

        with self.lock:
            self.s1_last_scan_candidates = list(all_scan_candidates[:max(look_top_n, 10)])
            self.s1_last_scan_time = now.strftime("%H:%M:%S")

        if entered:
            mode_lbl = "BOTH_SIDES" if both_sides else side_specs[0][0]
            return True, f"Strategy 1 ({mode_lbl} | {regime_msg}) entered: {', '.join(entered)}"
        detail = "; ".join(notes) if notes else "no eligible candidates"
        return False, f"Scan completed ({detail} | {regime_msg}); no new entries."

    # ------------------------------------------------------------------
    # Strategy 2: Manual Call / Put Rotation
    # ------------------------------------------------------------------

    def enter_manual_option(self, symbol: str, opt_type: str, lots: int | None = None) -> tuple[bool, str]:
        if not self.s2_cfg.get("enabled", True):
            return False, "Strategy 2 is disabled. Run 'enable 2' or 'enable all' to activate."
        can_trade, gate_msg = self._can_open_new_trade()
        if not can_trade:
            return False, gate_msg
        sym = symbol.strip().upper()
        opt_type = opt_type.strip().upper()
        if opt_type in ("CALL", "CE"):
            opt_type = "CE"
        elif opt_type in ("PUT", "PE"):
            opt_type = "PE"
        else:
            return False, f"Invalid option type '{opt_type}'. Use CALL/CE or PUT/PE."

        pos_id = f"S2:{sym}"
        with self.lock:
            if pos_id in self.positions:
                return False, f"Strategy 2 position already open for {sym}. Exit first before new manual entry."

        fut = self.catalog.get_current_month_future(sym)
        spot = self._get_spot_price(sym)
        if not fut or not spot:
            return False, f"Symbol '{sym}' not found in active NFO futures/quotes."

        strike_mode = str(self.s2_cfg.get("option_strike", "ATM"))
        lots_val = int(lots or self.s2_cfg.get("lots") or self.defaults.get("quantity_naked_lots", 2))
        contract = self.catalog.pick_option_contract(sym, opt_type, spot, strike_mode)
        if not contract:
            return False, f"No {strike_mode} {opt_type} contract found for {sym}."

        qty = int(contract["lot_size"]) * lots_val
        ok, entry_px, msg = self._execute_leg_order(contract, "BUY", qty, "S2_MANUAL_OPT")
        if not ok:
            return False, msg

        cap_deployed = round(entry_px * qty, 2)
        now_hm = self._now_fn().strftime("%H:%M")
        with self.lock:
            self.positions[pos_id] = {
                "id": pos_id,
                "strategy": "S2",
                "symbol": sym,
                "fut_token": int(fut["instrument_token"]),
                "fut_symbol": fut["tradingsymbol"],
                "lots": lots_val,
                "capital_deployed": cap_deployed,
                "realized_pnl": 0.0,
                "entry_ts": self._time_fn(),
                "entry_time": now_hm,
                "main_leg": {
                    "exchange": "NFO",
                    "tradingsymbol": contract["tradingsymbol"],
                    "token": int(contract["instrument_token"]),
                    "tick_size": float(contract["tick_size"]),
                    "opt_type": opt_type,
                    "strike_mode": strike_mode,
                    "strike": float(contract["strike"]),
                    "side": "BUY",
                    "qty": qty,
                    "entry_price": entry_px,
                    "last_ltp": entry_px,
                },
            }
            self.peak_capital_deployed += cap_deployed
            self._save_state()
        self._subscribe_tokens([int(fut["instrument_token"]), int(contract["instrument_token"])])
        return True, f"[S2] Entered {contract['tradingsymbol']} x {qty} @ Rs.{entry_px:.2f} | {msg}"

    # ------------------------------------------------------------------
    # Strategy 3: Hedge Position (Manual Long/Short + Future Rotation)
    # ------------------------------------------------------------------

    def _s3_btst_cfg(self) -> dict:
        raw = self.s3_cfg.get("btst")
        return raw if isinstance(raw, dict) else {}

    def _s3_auto_enabled(self) -> bool:
        btst_cfg = self._s3_btst_cfg()
        if not bool(self.s3_cfg.get("enabled", True)) or not bool(btst_cfg.get("enabled", False)):
            return False
        mode = str(self.s3_cfg.get("entry_mode", "MANUAL")).strip().upper()
        return bool(btst_cfg.get("auto_enabled", False)) or mode in ("AUTO", "AUTO_BTST", "HYBRID")

    def _s3_profit_lock_cfg(self) -> dict:
        raw = self.s3_cfg.get("profit_lock")
        return raw if isinstance(raw, dict) else {}

    def _contract_dte_days(self, expiry_str: str | None, today_str: str) -> int | None:
        exp = str(expiry_str or "").strip()
        if not exp:
            return None
        try:
            return (datetime.strptime(exp, "%Y-%m-%d").date() - datetime.strptime(today_str, "%Y-%m-%d").date()).days
        except Exception:
            return None

    def _s3_overnight_days(self, pos: dict, today_str: str) -> int:
        entry_date_str = str(pos.get("entry_date") or "").strip()
        if not entry_date_str:
            return 0
        try:
            d_entry = datetime.strptime(entry_date_str, "%Y-%m-%d").date()
            d_today = datetime.strptime(today_str, "%Y-%m-%d").date()
            return max(0, (d_today - d_entry).days)
        except Exception:
            return 1 if entry_date_str < today_str else 0

    def _should_carry_s3_btst_eod(self, pos: dict, today_str: str, net_pct: float | None = None) -> bool:
        if pos.get("strategy") != "S3" or not bool(pos.get("btst", False)):
            return False
        btst_cfg = self._s3_btst_cfg()
        max_days = max(0, int(btst_cfg.get("max_overnight_days", 1)))
        if self._s3_overnight_days(pos, today_str) >= max_days:
            return False
        min_carry_pct = btst_cfg.get("carry_only_if_mtm_above_pct")
        if min_carry_pct is not None and net_pct is not None and float(net_pct) < float(min_carry_pct):
            return False
        return True

    def _is_s3_btst_exit_due(self, pos: dict, today_str: str) -> bool:
        if pos.get("strategy") != "S3" or not bool(pos.get("btst", False)):
            return False
        return self._s3_overnight_days(pos, today_str) >= 1

    def _s3_btst_exit_reason_if_due(
        self,
        pos: dict,
        today_str: str,
        hm: str,
        net_pct: float | None = None,
    ) -> str | None:
        if not self._is_s3_btst_exit_due(pos, today_str):
            return None
        btst_cfg = self._s3_btst_cfg()
        base_exit_hm = str(btst_cfg.get("next_day_exit_time") or "09:40").strip()
        if not base_exit_hm or hm < base_exit_hm:
            return None

        ext_above = float(btst_cfg.get("allow_0940_trail_extension_above_pct") or 0.0)
        ext_max_hm = str(btst_cfg.get("trail_extension_max_exit_time") or "10:00").strip()
        if ext_above > 0 and ext_max_hm and hm < ext_max_hm and net_pct is not None:
            if float(net_pct) >= ext_above and pos.get("profit_lock_floor_pct") is not None:
                min_s1_free = float(btst_cfg.get("trail_extension_min_s1_free_budget") or 0.0)
                s1_free = self._available_budget_for_strategy(self.s1_cfg, "S1")
                if s1_free is None or s1_free >= min_s1_free:
                    if not pos.get("_btst_ext_logged"):
                        pos["_btst_ext_logged"] = True
                        log.info(
                            f"[S3 BTST {base_exit_hm} EXTENDED] {pos['id']} at {net_pct:+.2f}% (>= +{ext_above:.0f}%), "
                            f"S1 free Rs.{s1_free if s1_free is not None else 0:,.0f}; trailing up to {ext_max_hm}."
                        )
                    return None
        if pos.get("_btst_ext_logged") and ext_max_hm and hm >= ext_max_hm:
            return f"S3_BTST_EXT_EXIT_{ext_max_hm}"
        return f"S3_BTST_EXIT_{base_exit_hm}"

    def _get_index_intraday_change_pct(self, index_sym: str, today_str: str) -> float | None:
        """Compute index intraday % change from today_str's first 5m candle open."""
        fut = self.catalog.get_current_month_future(str(index_sym or "NIFTY").strip().upper())
        if not fut:
            return None
        df = self._fetch_5m_candles("NFO", int(fut["instrument_token"]))
        if df is None or df.empty or "dt" not in df.columns:
            return None
        try:
            dt_dates = df["dt"].dt.strftime("%Y-%m-%d")
        except Exception:
            dt_dates = df["dt"].astype(str).str.slice(0, 10)
        today_rows = df[dt_dates == today_str]
        if today_rows.empty:
            return None
        day_open = float(today_rows.iloc[0]["open"])
        cur_px = float(today_rows.iloc[-1]["close"])
        if day_open <= 0:
            return None
        return ((cur_px - day_open) / day_open) * 100.0

    def _resolve_s3_contracts(
        self,
        sym: str,
        direction: str,
        spot: float,
        today_str: str,
        is_btst: bool,
        min_dte_days: int = 0,
        allow_next_month_roll: bool = True,
    ) -> tuple[dict | None, dict | None, str, str | None]:
        """Select Future + ITM-Hedge Option contracts respecting 0DTE/near-expiry roll guards."""
        itm_depth = int(self.s3_cfg.get("hedge_itm_depth", 1))
        hedge_opt_type = (
            str(self.s3_cfg.get("long_hedge_option_type", "PE"))
            if direction == "LONG"
            else str(self.s3_cfg.get("short_hedge_option_type", "CE"))
        )

        fut = self.catalog.get_current_month_future(sym)
        if not fut:
            return None, None, hedge_opt_type, f"No active {sym} NFO future contract."

        eff_min_dte = max(0, int(min_dte_days)) if is_btst else -1
        if is_btst:
            fut_dte = self._contract_dte_days(fut.get("expiry"), today_str)
            if fut_dte is not None and fut_dte <= eff_min_dte:
                rolled_fut = None
                if allow_next_month_roll:
                    for alt_fut in self.catalog.futures_by_name.get(sym, []):
                        alt_dte = self._contract_dte_days(alt_fut.get("expiry"), today_str)
                        if alt_dte is not None and alt_dte > eff_min_dte:
                            rolled_fut = alt_fut
                            break
                if rolled_fut is None and eff_min_dte == 0:
                    # Manual BTST fallback when test CSV has only a single future row
                    for alt_fut in self.catalog.futures_by_name.get(sym, []):
                        if str(alt_fut.get("expiry") or "") > today_str:
                            rolled_fut = alt_fut
                            break
                if rolled_fut is not None:
                    fut = rolled_fut
                elif eff_min_dte > 0:
                    return None, None, hedge_opt_type, f"{sym} future expires in {fut_dte}d (<= {eff_min_dte} DTE guard)"

        hedge_exp = None
        if is_btst:
            exps = self.catalog.get_option_expiries(sym)
            safe_exps = []
            for e in exps:
                e_dte = self._contract_dte_days(e, today_str)
                if e_dte is not None and e_dte > eff_min_dte:
                    safe_exps.append(e)
            if safe_exps:
                fut_exp = str(fut.get("expiry") or "")
                hedge_exp = fut_exp if fut_exp in safe_exps else safe_exps[0]
            elif eff_min_dte > 0:
                return None, None, hedge_opt_type, f"{sym} option expiry within <= {eff_min_dte} DTE guard"

        hedge_contract = self.catalog.pick_option_contract(sym, hedge_opt_type, spot, f"ITM{itm_depth}", expiry=hedge_exp)
        if not hedge_contract:
            return fut, None, hedge_opt_type, f"No ITM-{itm_depth} {hedge_opt_type} option found for {sym}."
        return fut, hedge_contract, hedge_opt_type, None

    def _preflight_s3_auto_candidate(
        self,
        sym: str,
        direction: str,
        pct_chg: float | None,
        btst_cfg: dict,
        today_str: str,
        lots_val: int,
        rem_budget: float | None,
    ) -> tuple[bool, dict | None, dict | None, str]:
        """Run all Option-3 Auto-BTST guards (%Change, DTE, EMA, ADX/ATR, Quotes/Spread, Budget) before placing Leg 1."""
        sym_up = str(sym or "").strip().upper()
        if sym_up in self._s1_excluded_symbols():
            return False, None, None, f"{sym_up}: excluded symbol"

        with self.lock:
            if f"S3:{sym_up}" in self.positions:
                return False, None, None, f"{sym_up}: S3 already open"
            if sym_up in self.s3_entered_today:
                return False, None, None, f"{sym_up}: already attempted S3 today"
            if bool(btst_cfg.get("avoid_duplicate_s1_s2_symbol", True)):
                if f"S1:{sym_up}" in self.positions or f"S2:{sym_up}" in self.positions:
                    return False, None, None, f"{sym_up}: active in S1/S2"

        # 1) %Change exhaustion / flatness guard
        min_pct = btst_cfg.get("min_pct_change")
        max_pct = btst_cfg.get("max_pct_change")
        if pct_chg is not None:
            abs_pct = abs(float(pct_chg))
            if direction == "LONG" and float(pct_chg) < 0:
                return False, None, None, f"{sym_up}: negative %Change ({pct_chg:+.2f}%) for LONG"
            if direction == "SHORT" and float(pct_chg) > 0:
                return False, None, None, f"{sym_up}: positive %Change ({pct_chg:+.2f}%) for SHORT"
            if min_pct is not None and abs_pct < float(min_pct):
                return False, None, None, f"{sym_up}: |%Chg| {abs_pct:.2f}% < min {float(min_pct):.2f}%"
            if max_pct is not None and abs_pct > float(max_pct):
                return False, None, None, f"{sym_up}: |%Chg| {abs_pct:.2f}% > max {float(max_pct):.2f}% (overextended)"

        # 2) Spot & near-expiry / 0DTE roll guard
        spot = self._get_spot_price(sym_up)
        if not spot:
            return False, None, None, f"{sym_up}: spot price unavailable"

        min_dte = int(btst_cfg.get("skip_within_dte_days", 2))
        allow_roll = bool(btst_cfg.get("auto_roll_near_expiry_next_month", True))
        fut, hedge_contract, _, res_err = self._resolve_s3_contracts(
            sym_up, direction, spot, today_str, is_btst=True, min_dte_days=min_dte, allow_next_month_roll=allow_roll
        )
        if res_err or not fut or not hedge_contract:
            return False, None, None, res_err or f"{sym_up}: contract selection failed"

        # 3) Stock 5m EMA alignment + ADX(14) + ATR% overnight quality guards
        df = self._fetch_5m_candles("NFO", int(fut["instrument_token"]))
        if bool(btst_cfg.get("require_stock_ema_alignment", True)):
            fast_p = int(btst_cfg.get("nifty_fast_ema_period", 5))
            slow_p = int(btst_cfg.get("nifty_slow_ema_period", 20))
            st_dir, ema_f, ema_s, _ = evaluate_ema_regime(df, fast_period=fast_p, slow_period=slow_p)
            want_dir = "BULLISH" if direction == "LONG" else "BEARISH"
            if st_dir != want_dir:
                return False, None, None, f"{sym_up}: 5m EMA({fast_p}/{slow_p})={st_dir or 'NEUTRAL'} ({ema_f:.1f}/{ema_s:.1f}) != {want_dir}"

        slope_bars = max(1, int(btst_cfg.get("adx_slope_bars", 3)))
        metrics = extract_latest_adx_atr(df, period=14, slope_bars=slope_bars)
        if metrics is not None:
            adx14 = float(metrics["adx14"])
            adx_sl = float(metrics["adx14_slope"])
            atr_pct = float(metrics["atr14_pct"])
            if bool(btst_cfg.get("require_rising_adx", True)) and adx_sl <= 0.0:
                return False, None, None, f"{sym_up}: 5m ADX(14) slope {adx_sl:+.2f} <= 0"
            min_adx = btst_cfg.get("min_entry_adx")
            if min_adx is not None and float(min_adx) > 0 and adx14 < float(min_adx):
                return False, None, None, f"{sym_up}: ADX {adx14:.1f} < min {float(min_adx):.1f}"
            max_adx = btst_cfg.get("max_entry_adx")
            if max_adx is not None and float(max_adx) > 0 and adx14 >= float(max_adx):
                return False, None, None, f"{sym_up}: ADX {adx14:.1f} >= max {float(max_adx):.1f} (exhausted)"
            min_atr = btst_cfg.get("min_entry_atr_pct")
            if min_atr is not None and float(min_atr) > 0 and atr_pct < float(min_atr):
                return False, None, None, f"{sym_up}: ATR {atr_pct:.2f}% < min {float(min_atr):.2f}%"
            max_atr = btst_cfg.get("max_entry_atr_pct")
            if max_atr is not None and float(max_atr) > 0 and atr_pct > float(max_atr):
                return False, None, None, f"{sym_up}: ATR {atr_pct:.2f}% > max {float(max_atr):.2f}% (too volatile)"

        # 4) Pre-flight BOTH Leg-1 Option AND Leg-2 Future quotes (freshness + spread + budget cap) BEFORE buying Leg 1
        hq, h_err = self._get_live_quote("NFO", hedge_contract["tradingsymbol"], int(hedge_contract["instrument_token"]))
        if not hq:
            return False, None, None, f"{sym_up}: hedge quote error ({h_err})"
        ok_hq, hq_why = validate_quote_guard(hq, max_spread_pct=self.max_spread_pct, max_ltp_age_seconds=self.max_ltp_age)
        if not ok_hq:
            return False, None, None, f"{sym_up}: hedge quote guard ({hq_why})"

        fq, f_err = self._get_live_quote("NFO", fut["tradingsymbol"], int(fut["instrument_token"]))
        if not fq:
            return False, None, None, f"{sym_up}: future quote error ({f_err})"
        ok_fq, fq_why = validate_quote_guard(fq, max_spread_pct=self.max_spread_pct, max_ltp_age_seconds=self.max_ltp_age)
        if not ok_fq:
            return False, None, None, f"{sym_up}: future quote guard ({fq_why})"

        est_hedge_px = extract_execution_price(hq, "BUY", self.order_price_type, float(hedge_contract["tick_size"]))
        est_hedge_cap = est_hedge_px * int(hedge_contract["lot_size"]) * lots_val
        min_hedge_cap = float(btst_cfg.get("min_hedge_capital_per_trade") or 0.0)
        if min_hedge_cap > 0 and est_hedge_cap < min_hedge_cap:
            return False, None, None, f"{sym_up}: hedge cost Rs.{est_hedge_cap:,.0f} < min Rs.{min_hedge_cap:,.0f}"
        max_hedge_cap = float(btst_cfg.get("max_hedge_capital_per_trade") or 0.0)
        if max_hedge_cap > 0 and est_hedge_cap > max_hedge_cap:
            return False, None, None, f"{sym_up}: hedge cost Rs.{est_hedge_cap:,.0f} > cap Rs.{max_hedge_cap:,.0f}"
        if rem_budget is not None and est_hedge_cap > rem_budget:
            return False, None, None, f"{sym_up}: hedge cost Rs.{est_hedge_cap:,.0f} > free budget Rs.{rem_budget:,.0f}"

        max_lev = float(btst_cfg.get("max_fut_to_hedge_leverage_ratio") or 0.0)
        if max_lev > 0 and est_hedge_cap > 0:
            fut_px = extract_execution_price(
                fq, "BUY" if direction == "LONG" else "SELL", self.order_price_type, float(fut["tick_size"])
            )
            fut_notional = fut_px * int(fut["lot_size"]) * lots_val
            lev_ratio = fut_notional / est_hedge_cap
            if lev_ratio > max_lev:
                return False, None, None, f"{sym_up}: fut/hedge leverage {lev_ratio:.1f}x > max {max_lev:.1f}x (gap risk)"

        return True, fut, hedge_contract, "OK"

    def run_strategy_3_scan(self, force: bool = False) -> tuple[bool, str]:
        """Run Option-3 Strategy 3 Auto-BTST late-day scan & hedged pair entry with full safety guards."""
        with self._s3_scan_lock:
            return self._run_strategy_3_scan_locked(force=force)

    def _run_strategy_3_scan_locked(self, force: bool = False) -> tuple[bool, str]:
        if not self.s3_cfg.get("enabled", True):
            return False, "Strategy 3 is disabled."
        btst_cfg = self._s3_btst_cfg()
        if not bool(btst_cfg.get("enabled", False)):
            return False, "Strategy 3 BTST is disabled."
        if not force and not self._s3_auto_enabled():
            return False, "Strategy 3 Auto-BTST mode is disabled."
        can_trade, gate_msg = self._can_open_new_trade()
        if not can_trade:
            return False, gate_msg
        if self.paused and not force:
            return False, "Bot is paused."

        now = self._now_fn()
        today_str = now.strftime("%Y-%m-%d")
        hm = now.strftime("%H:%M")
        start_hm = str(btst_cfg.get("auto_entry_start_time", "14:55")).strip()
        cutoff_hm = str(btst_cfg.get("auto_entry_cutoff_time", "15:10")).strip()
        if not force and not (start_hm <= hm <= cutoff_hm):
            return False, f"Outside Strategy 3 Auto-BTST window ({start_hm}-{cutoff_hm}, now {hm})."

        max_open = max(1, int(btst_cfg.get("max_open_positions", 1)))
        max_auto_day = max(1, int(btst_cfg.get("max_auto_entries_per_day", 1)))
        halt_on_sl = bool(btst_cfg.get("halt_on_intraday_sl", False))
        with self.lock:
            if halt_on_sl and self.s3_sl_hit_today:
                return False, "Strategy 3 Auto-BTST halted for today after stop-loss hit."
            s3_open = [p for p in self.positions.values() if p.get("strategy") == "S3"]
            if len(s3_open) >= max_open:
                return False, f"Strategy 3 already at max open positions ({len(s3_open)}/{max_open})."
            if self.s3_auto_entries_today >= max_auto_day:
                return False, f"Strategy 3 Auto-BTST daily limit reached ({self.s3_auto_entries_today}/{max_auto_day})."

        # Guard: Do not open fresh overnight risk if net day loss already breaches threshold
        max_day_loss_pct = float(btst_cfg.get("max_day_loss_to_enter_pct", 10.0) or 0.0)
        tot_limit = float(self.defaults.get("total_capital_limit") or 0.0)
        if tot_limit > 0 and max_day_loss_pct > 0:
            mtms = self._refresh_all_positions_mtm()
            with self.lock:
                net_day = self.daily_realized_pnl + sum(u for u, _ in mtms.values())
            day_floor = -(tot_limit * (max_day_loss_pct / 100.0))
            if net_day <= day_floor:
                return False, f"S3 Auto-BTST blocked: net day P&L Rs.{net_day:,.2f} <= -{max_day_loss_pct:.1f}% guard (Rs.{day_floor:,.0f})."

        rem_budget = self._available_budget_for_strategy(self.s3_cfg, "S3")
        if rem_budget is not None and rem_budget <= 0:
            return False, f"S3 Auto-BTST blocked: no free capital budget (Rs.{rem_budget:,.0f})."

        # Determine BTST direction via NIFTY regime + Rec #1/#5 Intraday Move & Friday Theta Gate
        if bool(btst_cfg.get("nifty_regime_filter_enabled", True)):
            nf_sym = str(btst_cfg.get("nifty_regime_symbol", "NIFTY"))
            reg_opt, regime_msg = self._get_index_ema_regime(
                index_sym=nf_sym,
                fast_p=int(btst_cfg.get("nifty_fast_ema_period", 5)),
                slow_p=int(btst_cfg.get("nifty_slow_ema_period", 20)),
                bear_buf=float(btst_cfg.get("nifty_bearish_buffer_pct", 0.05) or 0.0),
                store_attr="s3_nifty_regime",
            )
            if not reg_opt:
                return False, f"S3 Auto-BTST skipped: neutral NIFTY regime ({regime_msg})."
            if reg_opt == "PE" and not bool(btst_cfg.get("allow_short_btst", True)):
                return False, f"S3 Auto-BTST skipped: bearish NIFTY ({regime_msg}) and allow_short_btst=false."
            direction = "LONG" if reg_opt == "CE" else "SHORT"
            scan_opt = reg_opt

            min_nf_move = float(btst_cfg.get("min_nifty_day_move_pct") or 0.0)
            fri_nf_move = float(btst_cfg.get("friday_min_nifty_move_pct") or 0.0)
            req_nf_move = max(min_nf_move, fri_nf_move) if (now.weekday() == 4 and fri_nf_move > 0) else min_nf_move
            if req_nf_move > 0:
                nf_day_pct = self._get_index_intraday_change_pct(nf_sym, today_str)
                if nf_day_pct is not None:
                    if (direction == "LONG" and nf_day_pct < req_nf_move) or (direction == "SHORT" and nf_day_pct > -req_nf_move):
                        fri_tag = " [Friday theta guard]" if now.weekday() == 4 else ""
                        return False, (
                            f"S3 Auto-BTST skipped{fri_tag}: {nf_sym} day move {nf_day_pct:+.2f}% "
                            f"below {'+' if direction == 'LONG' else '-'}{req_nf_move:.2f}% requirement."
                        )
        else:
            direction = "LONG"
            scan_opt = "CE"
            regime_msg = "NIFTY regime filter disabled -> LONG"

        scanner_cfg = self.defaults.get("scanner", {}) or {}
        if scan_opt == "PE":
            raw_links = btst_cfg.get("put_links") or self.s1_cfg.get("put_links") or scanner_cfg.get("put_links") or []
        else:
            raw_links = btst_cfg.get("call_links") or self.s1_cfg.get("call_links") or scanner_cfg.get("call_links") or scanner_cfg.get("links") or []
        links = [str(u).strip() for u in (raw_links or []) if str(u).strip()]
        if not links:
            return False, f"No Chartink scan links configured for S3 Auto-BTST ({scan_opt})."

        sort_by_pct = bool(btst_cfg.get("sort_by_pct_change", scanner_cfg.get("sort_by_pct_change", True)))
        look_top_n = max(1, int(btst_cfg.get("look_top_n", 5)))
        excluded = self._s1_excluded_symbols()
        collected = self._fetch_sorted_scan_candidates(links, scan_opt, excluded, sort_by_pct)
        if not collected:
            return False, f"S3 Auto-BTST ({direction}): no Chartink candidates ({regime_msg})."

        lots_val = int(btst_cfg.get("lots") or self.s3_cfg.get("lots") or self.defaults.get("quantity_with_hedge_lots", 1))
        entered = []
        notes = []
        for item in collected[:look_top_n]:
            with self.lock:
                s3_open_cnt = sum(1 for p in self.positions.values() if p.get("strategy") == "S3")
                if s3_open_cnt >= max_open or self.s3_auto_entries_today >= max_auto_day:
                    break
                if halt_on_sl and self.s3_sl_hit_today:
                    break
            cur_rem = self._available_budget_for_strategy(self.s3_cfg, "S3")
            if cur_rem is not None and cur_rem <= 0:
                notes.append(f"free budget exhausted (Rs.{cur_rem:,.0f})")
                break

            sym = item["nsecode"]
            pct_chg = parse_pct_change(item)
            ok_pre, fut, hedge_contract, why = self._preflight_s3_auto_candidate(
                sym, direction, pct_chg, btst_cfg, today_str, lots_val, cur_rem
            )
            if not ok_pre:
                notes.append(why)
                continue

            ok_ent, ent_msg = self.enter_hedge_position(
                sym,
                direction,
                lots=lots_val,
                btst=True,
                fut_override=fut,
                hedge_contract_override=hedge_contract,
                auto_entry=True,
            )
            if ok_ent:
                log.info(f"[S3 AUTO-BTST] Entered {ent_msg} ({regime_msg})")
                entered.append(sym)
            else:
                notes.append(f"{sym}: {ent_msg}")

        if entered:
            return True, f"Strategy 3 Auto-BTST ({direction} | {regime_msg}) entered: {', '.join(entered)}"
        return False, f"S3 Auto-BTST ({direction}): no candidate passed guards ({'; '.join(notes[:4])})."

    def enter_hedge_position(
        self,
        symbol: str,
        direction: str,
        lots: int | None = None,
        btst: bool | None = None,
        fut_override: dict | None = None,
        hedge_contract_override: dict | None = None,
        auto_entry: bool = False,
    ) -> tuple[bool, str]:
        if not self.s3_cfg.get("enabled", True):
            return False, "Strategy 3 is disabled. Run 'enable 3' or 'enable all' to activate."
        can_trade, gate_msg = self._can_open_new_trade()
        if not can_trade:
            return False, gate_msg
        sym = symbol.strip().upper()
        direction = direction.strip().upper()
        if direction not in ("LONG", "SHORT"):
            return False, "Direction must be LONG or SHORT."

        pos_id = f"S3:{sym}"
        with self.lock:
            if pos_id in self.positions:
                return False, f"Strategy 3 hedge position already active for {sym}."

        btst_cfg = self._s3_btst_cfg()
        is_btst = bool(btst_cfg.get("enabled", False)) if btst is None else bool(btst)
        now_dt = self._now_fn()
        today_str = now_dt.strftime("%Y-%m-%d")

        spot = self._get_spot_price(sym)
        if not spot:
            return False, f"Symbol '{sym}' not found in active NFO futures/quotes."

        if fut_override is not None and hedge_contract_override is not None:
            fut = fut_override
            hedge_contract = hedge_contract_override
            hedge_opt_type = str(hedge_contract.get("instrument_type") or (
                self.s3_cfg.get("long_hedge_option_type", "PE") if direction == "LONG" else self.s3_cfg.get("short_hedge_option_type", "CE")
            ))
        else:
            fut, hedge_contract, hedge_opt_type, res_err = self._resolve_s3_contracts(
                sym, direction, spot, today_str, is_btst=is_btst, min_dte_days=0, allow_next_month_roll=True
            )
            if res_err or not fut or not hedge_contract:
                return False, res_err or f"Symbol '{sym}' contracts unavailable."

        itm_depth = int(self.s3_cfg.get("hedge_itm_depth", 1))
        lots_val = int(lots or self.s3_cfg.get("lots") or self.defaults.get("quantity_with_hedge_lots", 1))

        hedge_qty = int(hedge_contract["lot_size"]) * lots_val
        fut_qty = int(fut["lot_size"]) * lots_val
        fut_side = "BUY" if direction == "LONG" else "SELL"

        # Leg 1: Buy Protective Option Hedge
        ok1, hedge_px, msg1 = self._execute_leg_order(hedge_contract, "BUY", hedge_qty, "S3_HEDGE_OPT")
        if not ok1:
            return False, f"Leg 1 Hedge failed: {msg1}"

        # Mandatory Multi-Order Placement Gap (5s default)
        gap = float(self.s3_cfg.get("multi_order_gap_seconds", self.multi_order_gap))
        if gap > 0:
            log.info(f"[S3] Leg 1 filled ({hedge_contract['tradingsymbol']} @ {hedge_px}). Waiting {gap:.0f}s before Future leg...")
            time.sleep(gap)

        # Leg 2: Buy/Sell Current Month Future
        ok2, fut_px, msg2 = self._execute_leg_order(fut, fut_side, fut_qty, "S3_FUT_LEG")
        if not ok2:
            # Rollback Leg 1 immediately so no naked unrequested option remains
            log.warning(f"[S3] Leg 2 Future failed ({msg2}); rolling back Leg 1 hedge {hedge_contract['tradingsymbol']}...")
            self._execute_leg_order(hedge_contract, "SELL", hedge_qty, "S3_ROLLBACK")
            return False, f"Leg 2 Future failed ({msg2}); rolled back Leg 1 hedge."

        hedge_cap = round(hedge_px * hedge_qty, 2)
        now_hm = now_dt.strftime("%H:%M")
        with self.lock:
            self.s3_entered_today.add(sym)
            if auto_entry:
                self.s3_auto_entries_today += 1
            self.positions[pos_id] = {
                "id": pos_id,
                "strategy": "S3",
                "symbol": sym,
                "fut_token": int(fut["instrument_token"]),
                "fut_symbol": fut["tradingsymbol"],
                "lots": lots_val,
                "capital_deployed": hedge_cap,
                "realized_pnl": 0.0,
                "entry_ts": self._time_fn(),
                "entry_date": today_str,
                "entry_time": now_hm,
                "btst": is_btst,
                "auto_btst": bool(auto_entry),
                "hedge_leg": {
                    "exchange": "NFO",
                    "tradingsymbol": hedge_contract["tradingsymbol"],
                    "token": int(hedge_contract["instrument_token"]),
                    "tick_size": float(hedge_contract["tick_size"]),
                    "opt_type": hedge_opt_type,
                    "strike_mode": f"ITM{itm_depth}",
                    "strike": float(hedge_contract["strike"]),
                    "side": "BUY",
                    "qty": hedge_qty,
                    "entry_price": hedge_px,
                    "last_ltp": hedge_px,
                },
                "future_leg": {
                    "exchange": "NFO",
                    "tradingsymbol": fut["tradingsymbol"],
                    "token": int(fut["instrument_token"]),
                    "tick_size": float(fut["tick_size"]),
                    "side": fut_side,
                    "qty": fut_qty,
                    "entry_price": fut_px,
                    "last_ltp": fut_px,
                },
            }
            self.peak_capital_deployed += hedge_cap
            self._save_state()
        self._subscribe_tokens([int(hedge_contract["instrument_token"]), int(fut["instrument_token"])])
        btst_tag = f" [BTST exit T+1 {btst_cfg.get('next_day_exit_time', '09:40')}]" if is_btst else ""
        return True, (
            f"[S3] {direction} {sym}{btst_tag}: Leg1 {hedge_contract['tradingsymbol']} @ {hedge_px:.2f} | "
            f"Leg2 {fut_side} {fut['tradingsymbol']} @ {fut_px:.2f}"
        )

    # ------------------------------------------------------------------
    # Manual Exit & Shutdown
    # ------------------------------------------------------------------

    def exit_position(self, target: str = "ALL", reason: str = "MANUAL_EXIT", manual: bool = True) -> tuple[bool, str]:
        target_up = target.strip().upper()
        with self.lock:
            keys = list(self.positions.keys())

        if target_up in ("ALL", ""):
            matched = keys
        else:
            matched = [k for k in keys if k == target_up or self.positions[k]["symbol"] == target_up]

        if not matched:
            return False, f"No active position matching '{target}'."

        summaries = []
        errors = []
        for pos_id in matched:
            if not manual:
                skip, skip_why = self._is_auto_retry_blocked(self._auto_exit_failures, pos_id)
                if skip:
                    errors.append(f"{pos_id}: auto-exit paused ({skip_why})")
                    continue
            with self.lock:
                pos = self.positions.get(pos_id)
            if not pos:
                continue

            total_closed_pnl = 0.0
            failed_legs = []
            for key in ("future_leg", "main_leg", "hedge_leg"):
                leg = pos.get(key)
                if not leg:
                    continue
                ok, _, leg_pnl, msg = self._close_leg(leg, reason, f"{pos['strategy']}_EXIT")
                if ok:
                    total_closed_pnl += leg_pnl
                    with self.lock:
                        pos[key] = None
                else:
                    if str(msg).startswith("PARTIAL_FILLED:"):
                        total_closed_pnl += leg_pnl
                        with self.lock:
                            if pos.get("strategy") in ("S1", "S4"):
                                pos["realized_pnl"] = float(pos.get("realized_pnl", 0.0)) + leg_pnl
                    log.error(f"Failed closing {leg['tradingsymbol']}: {msg}")
                    failed_legs.append(f"{leg['tradingsymbol']} ({msg})")

            with self.lock:
                prior_realized = float(pos.get("realized_pnl", 0.0)) if pos.get("strategy") in ("S1", "S4") else 0.0
                if not failed_legs:
                    if pos.get("strategy") == "S3" and "MAX_LOSS" in str(reason).upper():
                        self.s3_sl_hit_today = True
                    self.positions.pop(pos_id, None)
                    self._record_closed_trade_pnl(
                        total_closed_pnl,
                        context=pos_id,
                        prior_realized_pnl=prior_realized,
                    )
                else:
                    self.daily_realized_pnl += total_closed_pnl
                    self._save_state()

            if failed_legs:
                err_txt = ", ".join(failed_legs)
                if not manual:
                    self._record_auto_failure(self._auto_exit_failures, pos_id, "exit", err_txt)
                errors.append(f"{pos_id}: {err_txt}")
            else:
                self._clear_auto_failures(pos_id)
                summaries.append(f"{pos_id} (P&L Rs.{prior_realized + total_closed_pnl:+,.2f})")

        if errors and not summaries:
            return False, "Exit failed: " + " | ".join(errors)
        if errors:
            return False, f"Exited: {', '.join(summaries)} | Failed: {' | '.join(errors)}"
        return True, "Exited: " + ", ".join(summaries)

    def drop_position(self, target: str = "ALL") -> tuple[bool, str]:
        """Remove local tracked state entry without sending broker exit orders."""
        target_up = target.strip().upper()
        with self.lock:
            keys = list(self.positions.keys())
            matched = keys if target_up in ("ALL", "") else [
                k for k in keys if k == target_up or self.positions[k]["symbol"] == target_up
            ]
            for k in matched:
                self.positions.pop(k, None)
                self._auto_exit_failures.pop(k, None)
                self._auto_hedge_failures.pop(k, None)
            if matched:
                self._save_state()
        if not matched:
            return False, f"No tracked state matching '{target}'."
        return True, "Cleared local tracking for: " + ", ".join(matched)

    # ------------------------------------------------------------------
    # Background Monitor Step (Crossovers, Targets, Hedges, Hold, EOD)
    # ------------------------------------------------------------------

    def _rollover_ist_day_if_needed(self, now: datetime) -> None:
        """Reset daily counters and EOD/entry gates when a new IST trading day begins."""
        today_str = now.strftime("%Y-%m-%d")
        with self.lock:
            if today_str == self.active_ist_date:
                return
            log.info(f"[DAY ROLLOVER] {self.active_ist_date} -> {today_str}: resetting daily P&L, loss cap, and EOD flags.")
            self.active_ist_date = today_str
            self.daily_realized_pnl = 0.0
            self.daily_losses_count = 0
            self.daily_loss_cap_reached = False
            self.shutdown_triggered = False
            self.eod_done_today = False
            self.s1_entered_today.clear()
            self.s1_reentry_watch.clear()
            self.s3_entered_today.clear()
            self.s3_auto_entries_today = 0
            self.s3_sl_hit_today = False
            self.last_candle_ts.clear()
            self.last_scan_ts = 0.0
            self._auto_exit_failures.clear()
            self._auto_hedge_failures.clear()
            self.peak_capital_deployed = sum(float(p.get("capital_deployed") or 0.0) for p in self.positions.values())
            if getattr(self.catalog, "today", None) != now.date() and hasattr(self.catalog, "reload"):
                self.catalog.today = now.date()
                self.catalog.reload()
                log.info(f"[DAY ROLLOVER] Reloaded InstrumentCatalog for {now.date()}.")
            self._save_state()

    def notify_auth_required(self, reason: str = "mStock session expired; OTP required") -> None:
        with self.lock:
            self.broker_auth_state = "AWAITING_OTP"
            self.broker_auth_error = reason
        self._push_sse_payload("auth.required", {"reason": reason}, persist=True)

    def evaluate_once(self) -> None:
        now = self._now_fn()
        self._rollover_ist_day_if_needed(now)
        hm = now.strftime("%H:%M")

        # Do not run live evaluations or place live orders while still on offline OTP stub
        if self._live_broker_block_reason() is not None:
            return

        # Refresh all open position MTM quotes OUTSIDE self.lock (parallelized for REST fallback)
        mtms = self._refresh_all_positions_mtm()

        # Periodic read-only broker position reconciliation (~5m default)
        if not self.paper_trading and self.reconcile_interval_seconds > 0:
            if (self._time_fn() - self._last_reconcile_ts) >= self.reconcile_interval_seconds:
                self.reconcile_broker_positions()

        # When paused, keep MTM fresh for dashboards/charts but halt ALL automated entries, exits, hedges, and rotations
        if self.paused:
            return

        # Global capital loss shutdown guard (uses configured total_capital_limit when set so sequential S1+S4 rollover doesn't inflate limit)
        tot_limit = float(self.defaults.get("total_capital_limit") or 0.0)
        loss_cap_base = tot_limit if tot_limit > 0 else self.peak_capital_deployed
        if self.shutdown_on_loss and self.peak_capital_deployed > 0 and loss_cap_base > 0 and not self.shutdown_triggered:
            with self.lock:
                unreal_sum = sum(u for u, _ in mtms.values())
                net_day = self.daily_realized_pnl + unreal_sum
                loss_limit = -(loss_cap_base * (self.max_capital_loss_pct / 100.0))
            if net_day <= loss_limit:
                pct_lbl = int(round(self.max_capital_loss_pct))
                log.critical(f"[CIRCUIT BREAKER] Net day P&L Rs.{net_day:,.2f} breached -{pct_lbl}% limit (Rs.{loss_limit:,.2f}). Closing ALL & shutting down.")
                self.shutdown_triggered = True
                self.exit_position("ALL", reason=f"MAX_CAPITAL_LOSS_{pct_lbl}PCT", manual=False)
                return

        # Optional morning-session square-off for Strategy 1 before Strategy 4 afternoon session starts
        s1_session_end = str(self.s1_cfg.get("session_square_off_time") or "").strip()
        if s1_session_end and hm >= s1_session_end:
            with self.lock:
                s1_ids = [k for k, p in self.positions.items() if p.get("strategy") == "S1"]
                if self.s1_reentry_watch:
                    self.s1_reentry_watch.clear()
                    self._save_state()
            for pid in s1_ids:
                log.info(f"[S1 SESSION END {s1_session_end}] Squaring off {pid} to release capital for afternoon session.")
                self.exit_position(pid, reason=f"S1_SESSION_END_{s1_session_end}", manual=False)

        today_str = now.strftime("%Y-%m-%d")

        # Next-day BTST square-off for carried Strategy 3 positions (default 09:40; extends +35%+ winners to max 10:00 if S1 budget free)
        btst_exit_hm = str(self._s3_btst_cfg().get("next_day_exit_time") or "09:40").strip()
        if btst_exit_hm and hm >= btst_exit_hm:
            with self.lock:
                s3_btst_due = []
                for k, p in self.positions.items():
                    unr_p, cap_p = mtms.get(k) or (0.0, float(p.get("capital_deployed") or 1.0))
                    net_pct_p = ((float(p.get("realized_pnl", 0.0)) + unr_p) / cap_p) * 100.0 if cap_p > 0 else 0.0
                    rsn_due = self._s3_btst_exit_reason_if_due(p, today_str, hm, net_pct=net_pct_p)
                    if rsn_due:
                        s3_btst_due.append((k, rsn_due))
            for pid, rsn_due in s3_btst_due:
                log.info(f"[S3 BTST {rsn_due}] Squaring off carried {pid} so margin is free for S1.")
                self.exit_position(pid, reason=rsn_due, manual=False)

        # Hard EOD square-off at 15:15 (carries eligible S3 BTST positions overnight)
        if hm >= self.eod_time and not self.eod_done_today:
            with self.lock:
                eod_close_ids = []
                eod_carry_ids = []
                for k, p in self.positions.items():
                    unr_k, cap_k = mtms.get(k) or (0.0, float(p.get("capital_deployed") or 1.0))
                    net_pct_k = ((float(p.get("realized_pnl", 0.0)) + unr_k) / cap_k) * 100.0 if cap_k > 0 else 0.0
                    if self._should_carry_s3_btst_eod(p, today_str, net_pct=net_pct_k):
                        eod_carry_ids.append(k)
                    else:
                        eod_close_ids.append(k)
            self.eod_done_today = True
            for pid in eod_close_ids:
                log.info(f"[EOD {self.eod_time}] Squaring off active position {pid}.")
                self.exit_position(pid, reason=f"EOD_{self.eod_time}", manual=False)
            if eod_carry_ids:
                log.info(f"[EOD {self.eod_time}] Carrying S3 BTST overnight until T+1 {btst_exit_hm}: {', '.join(eod_carry_ids)}")
            if not eod_carry_ids:
                return

        # Periodic Strategy 1, Strategy 3 Auto-BTST & Strategy 4 Scanners
        now_t = self._time_fn()
        if hm < self.eod_time and (now_t - self.last_scan_ts) >= self.scan_refresh_sec:
            self.last_scan_ts = now_t
            if self.running:
                self._trigger_async_s1_scan()
            else:
                self.run_strategy_1_scan(force=False)
            if self._s3_auto_enabled():
                self.run_strategy_3_scan(force=False)
            self.run_strategy_4_scan(force=False)

        with self.lock:
            pos_ids = list(self.positions.keys())

        for pos_id in pos_ids:
            with self.lock:
                pos = self.positions.get(pos_id)
            if not pos:
                continue

            strat = pos["strategy"]
            unreal, cap = mtms.get(pos_id) or self._compute_position_mtm(pos)
            net_pos_pnl = float(pos.get("realized_pnl", 0.0)) + unreal
            net_pct = (net_pos_pnl / cap) * 100.0 if cap > 0 else 0.0

            # Per-position capital loss safety exit (uses strategy override max_loss_pct or defaults.max_capital_loss_pct)
            pos_cfg = self._strategy_cfg_for(strat)
            raw_pos_sl = pos_cfg.get("max_loss_pct")
            pos_sl_pct = float(raw_pos_sl) if raw_pos_sl is not None else (self.max_capital_loss_pct if strat != "S4" else 0.0)
            if pos_sl_pct > 0 and net_pct <= -pos_sl_pct:
                self.exit_position(pos_id, reason=f"MAX_LOSS_{int(round(pos_sl_pct))}PCT", manual=False)
                continue

            if strat == "S1" and not self.paused:
                self._monitor_strategy_1(pos, net_pct)
            elif strat == "S2" and not self.paused:
                self._monitor_strategy_2(pos, net_pct)
            elif strat == "S3" and not self.paused:
                self._monitor_strategy_3(pos, net_pct)
            elif strat == "S4" and not self.paused:
                self._monitor_strategy_4(pos, hm, unreal)

        if self.s1_cfg.get("enabled", True) and not self.paused and not self.shutdown_triggered:
            self._check_strategy_1_reentries(hm)

    def _trigger_async_s1_scan(self) -> None:
        with self.lock:
            if self._scan_in_flight:
                return
            self._scan_in_flight = True

        def _worker():
            try:
                self.run_strategy_1_scan(force=False)
            except Exception as exc:
                log.warning(f"Async S1 scan error: {exc}")
            finally:
                with self.lock:
                    self._scan_in_flight = False

        self._scan_executor.submit(_worker)

    def _s1_rotation_flags(self) -> tuple[bool, bool]:
        """Return (reentry_on_crossover, exit_on_first_rotation) flags for Strategy 1."""
        rot_mode = str(self.s1_cfg.get("rotation_mode", "")).strip().upper()
        if rot_mode == "REENTRY_WITH_CROSSOVER":
            return True, False
        if rot_mode == "EXIT_ON_FIRST_ROTATION":
            return False, True
        return bool(self.s1_cfg.get("reentry_on_crossover", False)), bool(self.s1_cfg.get("exit_on_first_rotation", False))

    def _check_strategy_1_reentries(self, hm: str) -> None:
        """Re-enter fresh Strategy 1 Call on bullish 5m EMA crossover for watched scrips."""
        can_trade, _ = self._can_open_new_trade()
        if not can_trade:
            return
        reentry_mode, _ = self._s1_rotation_flags()
        if not reentry_mode:
            return
        start_hm = str(self.s1_cfg.get("reentry_start_time") or "").strip()
        cutoff_hm = str(self.s1_cfg.get("reentry_cutoff_time") or self.defaults.get("entry_cutoff_time", "14:30")).strip()
        if (start_hm and hm < start_hm) or hm > cutoff_hm:
            return
        blk_start = str(self.s1_cfg.get("reentry_blackout_start_time") or "").strip()
        blk_end = str(self.s1_cfg.get("reentry_blackout_end_time") or "").strip()
        if blk_start and blk_end and blk_start <= hm <= blk_end:
            return

        max_open = int(self.s1_cfg.get("max_open_positions", 2))
        cooldown_sec = float(self.s1_cfg.get("reentry_cooldown_minutes", 10)) * 60.0
        with self.lock:
            watch_items = list(self.s1_reentry_watch.items())
        if not watch_items:
            return

        active_regime_opt = None
        if bool(self.s1_cfg.get("nifty_regime_filter_enabled", False)):
            active_regime_opt, _ = self._get_s1_nifty_regime()
            if not active_regime_opt:
                return

        for sym, w in watch_items:
            want_opt = str(w.get("opt_type", "CE")).upper()
            if active_regime_opt and want_opt != active_regime_opt:
                continue
            want_cross = "BULLISH" if want_opt == "CE" else "BEARISH"

            with self.lock:
                s1_open = [k for k, p in self.positions.items() if p["strategy"] == "S1"]
                if len(s1_open) >= max_open:
                    break
                if f"S1:{sym}" in self.positions:
                    continue
            if (self._time_fn() - float(w.get("exit_ts", 0.0))) < cooldown_sec:
                continue

            df = self._fetch_5m_candles("NFO", int(w["fut_token"]))
            cross_dir, cross_rsn, bar_ts = evaluate_ema_crossover(df)
            if cross_dir != want_cross or bar_ts == w.get("exit_bar_ts"):
                continue
            re_key = f"S1_RE:{sym}"
            if self.last_candle_ts.get(re_key) == bar_ts:
                continue

            fut = self.catalog.get_current_month_future(sym)
            if not fut:
                continue
            self.last_candle_ts[re_key] = bar_ts
            new_cnt = int(w.get("reentries_done", 0)) + 1
            ok, label = self._enter_strategy_1_option(
                sym, fut, opt_type=want_opt, reentries_done=new_cnt, tag=f"S1_RE_{want_opt}"
            )
            if ok:
                log.info(f"[S1 RE-ENTRY #{new_cnt}] Re-entered {label} on {cross_rsn}")

    def _multi_lot_ladder(self) -> list[tuple[float, float | None]]:
        """Return ordered [(book_profit_pct, runner_sl_multiplier), ...] from defaults.multi_lot_trailing."""
        cfg_ml = self.defaults.get("multi_lot_trailing") or {}
        if isinstance(cfg_ml, dict) and cfg_ml:
            def _leg_order(item):
                k = str(item[0])
                digits = "".join(ch for ch in k if ch.isdigit())
                return (int(digits) if digits else 999, k)

            stages = []
            for _, spec in sorted(cfg_ml.items(), key=_leg_order):
                if not isinstance(spec, dict) or "book_profit_pct" not in spec:
                    continue
                bp = float(spec["book_profit_pct"])
                mult = spec.get("runner_sl_multiplier")
                stages.append((bp, float(mult) if mult is not None else None))
            if stages:
                return stages
        return [(20.0, 1.05), (40.0, 1.10), (50.0, None)]

    def _update_and_check_profit_lock(self, pos: dict) -> bool:
        """
        Ratchet profit lock stop and exit immediately if breached:
          - S1-only FIXED_RS mode (when strategy_1_auto_call.profit_lock.mode == 'FIXED_RS'):
            triggers at trigger_rs (e.g. Rs. 2,000 combined net P&L) and locks lock_floor_rs (e.g. Rs. 500).
          - Default / S4 percentage mode (defaults.profit_lock):
            ratchets runner_sl_price on +12% BE and +15%+ peak-keep trail.
        """
        s1_pl = (self.s1_cfg.get("profit_lock") or {}) if str(pos.get("strategy") or "").upper() == "S1" else {}
        if bool(s1_pl.get("enabled", False)) and str(s1_pl.get("mode", "")).strip().upper() == "FIXED_RS":
            main_leg = pos.get("main_leg")
            if not main_leg:
                return False
            unreal_rs = 0.0
            for key in ("main_leg", "hedge_leg"):
                leg = pos.get(key)
                if not leg:
                    continue
                epx = float(leg.get("entry_price") or 0.0)
                ltp = float(leg.get("last_ltp") or epx)
                qty = int(leg.get("qty") or 0)
                if leg.get("side") == "BUY":
                    unreal_rs += (ltp - epx) * qty
                else:
                    unreal_rs += (epx - ltp) * qty
            net_pnl_rs = float(pos.get("realized_pnl", 0.0)) + unreal_rs
            trig_rs = float(s1_pl.get("trigger_rs", 2000.0))
            floor_rs = float(s1_pl.get("lock_floor_rs", 500.0))
            prev_peak_rs = float(pos.get("peak_profit_rs") or 0.0)
            peak_rs = max(prev_peak_rs, net_pnl_rs)
            prev_floor = pos.get("profit_lock_floor_rs")
            new_floor = float(prev_floor) if prev_floor is not None else None
            if trig_rs > 0 and peak_rs >= trig_rs:
                new_floor = max(new_floor, floor_rs) if new_floor is not None else floor_rs
            with self.lock:
                changed = (round(peak_rs, 2) != round(prev_peak_rs, 2)) or (new_floor != prev_floor)
                pos["peak_profit_rs"] = round(peak_rs, 2)
                if new_floor is not None:
                    pos["profit_lock_floor_rs"] = round(new_floor, 2)
                if changed:
                    self._save_state()
            if new_floor is not None and net_pnl_rs <= new_floor:
                self.exit_position(pos["id"], reason=f"S1_PROFIT_LOCK_RS_{int(round(new_floor))}", manual=False)
                return True
            return False

        pl_cfg = self.defaults.get("profit_lock") or {}
        if not bool(pl_cfg.get("enabled", False)):
            return False
        main_leg = pos.get("main_leg")
        if not main_leg:
            return False
        entry_px = float(main_leg.get("entry_price") or 0.0)
        if entry_px <= 0:
            return False
        cur_ltp = float(main_leg.get("last_ltp") or entry_px)
        leg_pct = ((cur_ltp - entry_px) / entry_px) * 100.0
        prev_peak = float(pos.get("peak_profit_pct") or 0.0)
        peak_pct = max(prev_peak, leg_pct)

        be_trig = float(pl_cfg.get("breakeven_trigger_pct", 12.0))
        be_mult = float(pl_cfg.get("breakeven_sl_multiplier", 1.02))
        pk_trig = float(pl_cfg.get("peak_trail_trigger_pct", 15.0))
        pk_keep = float(pl_cfg.get("peak_trail_keep_frac", 0.55))

        new_sl = float(pos["runner_sl_price"]) if pos.get("runner_sl_price") is not None else None
        if be_trig > 0 and peak_pct >= be_trig:
            be_sl = round(entry_px * be_mult, 2)
            new_sl = max(new_sl, be_sl) if new_sl is not None else be_sl
        if pk_trig > 0 and pk_keep > 0 and peak_pct >= pk_trig:
            pk_sl = round(entry_px * (1.0 + (peak_pct * pk_keep) / 100.0), 2)
            new_sl = max(new_sl, pk_sl) if new_sl is not None else pk_sl

        with self.lock:
            changed = (round(peak_pct, 4) != prev_peak) or (new_sl != pos.get("runner_sl_price"))
            pos["peak_profit_pct"] = round(peak_pct, 4)
            if new_sl is not None:
                pos["runner_sl_price"] = new_sl
            if changed:
                self._save_state()

        if new_sl is not None and cur_ltp <= new_sl:
            self.exit_position(pos["id"], reason=f"PROFIT_LOCK_SL_{new_sl:.2f}", manual=False)
            return True
        return False

    def _process_multi_lot_trailing(self, pos: dict, tag_prefix: str = "S1_ML", tp_pct: float = 60.0) -> bool:
        """
        Execute multi-lot trailing profit booking & runner SL ratcheting on pos['main_leg'].
        Returns True if the position was closed completely (runner SL hit or final lot exited).
        """
        if self._update_and_check_profit_lock(pos):
            return True
        pos_id = pos["id"]
        main_leg = pos.get("main_leg")
        if not main_leg:
            return False

        lot_size = int(main_leg.get("lot_size") or pos.get("lot_size") or 0)
        if lot_size <= 0 and hasattr(self.catalog, "get_lot_size"):
            lot_size = int(self.catalog.get_lot_size(pos["symbol"]))
        if lot_size <= 0:
            return False

        entry_px = float(main_leg["entry_price"])
        cur_ltp = float(main_leg.get("last_ltp") or entry_px)
        leg_pct = ((cur_ltp - entry_px) / entry_px) * 100.0 if entry_px > 0 else 0.0

        runner_sl = pos.get("runner_sl_price")
        if runner_sl is not None and cur_ltp <= float(runner_sl):
            self.exit_position(pos_id, reason=f"MULTI_LOT_TRAIL_SL_{float(runner_sl):.2f}", manual=False)
            return True

        skip_auto, _ = self._is_auto_retry_blocked(self._auto_exit_failures, pos_id)
        if skip_auto:
            return False

        ladder = self._multi_lot_ladder()
        stage = int(pos.get("multi_lot_stage", 0))
        strat_lbl = pos.get("strategy", "ML")
        while main_leg:
            open_lots = int(main_leg["qty"]) // lot_size
            if open_lots <= 0:
                break
            if stage < len(ladder):
                book_pct, sl_mult = ladder[stage]
            else:
                book_pct, sl_mult = tp_pct, None
            if leg_pct < book_pct:
                break
            if open_lots <= 1 or sl_mult is None:
                self.exit_position(pos_id, reason=f"MULTI_LOT_FINAL_TARGET_{int(book_pct)}PCT", manual=False)
                return True

            ok_p, fill_px, part_pnl, err_p = self._partial_close_leg(
                main_leg, lot_size, f"MULTI_LOT_LEG_{stage + 1}_{int(book_pct)}PCT", f"{tag_prefix}_L{stage + 1}"
            )
            if not ok_p:
                self._record_auto_failure(self._auto_exit_failures, pos_id, "partial_close", err_p)
                break
            self._clear_auto_failures(pos_id)

            hedge = pos.get("hedge_leg")
            ok_hp, h_close_qty, h_part_pnl = False, 0, 0.0
            if hedge and int(hedge["qty"]) > (int(main_leg["qty"]) - lot_size):
                h_close_qty = min(lot_size, int(hedge["qty"]))
                ok_hp, _, h_part_pnl, _ = self._partial_close_leg(
                    hedge, h_close_qty, f"MULTI_LOT_HEDGE_{stage + 1}", f"{tag_prefix}_H{stage + 1}"
                )

            new_sl = round(entry_px * float(sl_mult), 2) if sl_mult else pos.get("runner_sl_price")
            with self.lock:
                main_leg["qty"] = int(main_leg["qty"]) - lot_size
                if hedge and ok_hp and h_close_qty > 0:
                    hedge["qty"] = int(hedge["qty"]) - h_close_qty
                    if hedge["qty"] <= 0:
                        pos["hedge_leg"] = None
                pos["realized_pnl"] = float(pos.get("realized_pnl", 0.0)) + part_pnl + h_part_pnl
                self.daily_realized_pnl += part_pnl + h_part_pnl
                stage += 1
                pos["multi_lot_stage"] = stage
                if new_sl is not None:
                    prev_sl = pos.get("runner_sl_price")
                    pos["runner_sl_price"] = max(float(prev_sl), float(new_sl)) if prev_sl is not None else float(new_sl)
                self._save_state()
            log.info(
                f"[{strat_lbl} MULTI-LOT L{stage}] {pos['symbol']} booked 1 lot (+{book_pct:.0f}% rule @ {fill_px:.2f}, "
                f"P&L Rs.{part_pnl:+,.2f}); remaining={int(main_leg['qty']) // lot_size} lot(s), Runner SL={pos.get('runner_sl_price')}"
            )
        return False

    def _check_max_hold_exit(self, pos: dict, net_pct: float) -> bool:
        """Exit open positions held >= max_hold_minutes when MTM% is below min_hold_profit_pct (e.g., < 0% at 60m)."""
        pos_cfg = self._strategy_cfg_for(pos.get("strategy"))
        if not bool(pos_cfg.get("apply_max_hold_rule", True)):
            return False
        if pos.get("strategy") == "S3" and bool(pos.get("btst", False)):
            if bool(self._s3_btst_cfg().get("disable_max_hold_rule", True)):
                return False
        if int(pos.get("multi_lot_stage", 0)) > 0:
            return False
        mins_held = (self._time_fn() - float(pos.get("entry_ts", self._time_fn()))) / 60.0
        if mins_held >= self.max_hold_minutes and net_pct < self.min_hold_profit_pct:
            pct_lbl = int(round(self.min_hold_profit_pct))
            self.exit_position(
                pos["id"],
                reason=f"HOLD_{int(round(self.max_hold_minutes))}M_BELOW_{pct_lbl}PCT",
                manual=False,
            )
            return True
        return False

    def _monitor_strategy_1(self, pos: dict, net_pct: float) -> None:
        pos_id = pos["id"]
        tp_pct = float(self.s1_cfg.get("profit_target_pct", 50.0))
        main_leg = pos.get("main_leg")
        lot_size = int((main_leg or {}).get("lot_size") or pos.get("lot_size") or 0)
        if main_leg and lot_size <= 0:
            lot_size = int(self.catalog.get_lot_size(pos["symbol"])) if hasattr(self.catalog, "get_lot_size") else int(main_leg["qty"])
        entry_lots = int(pos.get("lots") or (int(main_leg["qty"]) // lot_size if main_leg and lot_size > 0 else 1))
        is_multi_lot = entry_lots > 1 or int(pos.get("multi_lot_stage", 0)) > 0

        if is_multi_lot and main_leg and lot_size > 0:
            if self._process_multi_lot_trailing(pos, tag_prefix="S1_ML", tp_pct=tp_pct):
                return
        else:
            if self._update_and_check_profit_lock(pos):
                return
            if net_pct >= tp_pct:
                self.exit_position(pos_id, reason=f"TARGET_{int(tp_pct)}PCT", manual=False)
                return

        if self._check_max_hold_exit(pos, net_pct):
            return

        main_leg = pos.get("main_leg")
        main_opt = str((main_leg or {}).get("opt_type") or pos.get("opt_type") or "CE").upper()
        if main_leg and self.s1_cfg.get("hedge_enabled", True) and pos.get("hedge_leg") is None and not self.paused:
            skip_h, _ = self._is_auto_retry_blocked(self._auto_hedge_failures, pos_id)
            drop_pct = float(self.s1_cfg.get("hedge_trigger_drop_pct", 12.5))
            cur_ltp = float(main_leg.get("last_ltp") or main_leg["entry_price"])
            leg_pct = ((cur_ltp - float(main_leg["entry_price"])) / float(main_leg["entry_price"])) * 100.0
            if not skip_h and (leg_pct <= -drop_pct or net_pct <= -drop_pct):
                spot = self._get_spot_price(pos["symbol"])
                otm_depth = int(self.s1_cfg.get("hedge_otm_depth", 1))
                # Mirror hedge on any side: OTM-1 PE for CE, OTM-1 CE for PE
                cfg_h_type = str(self.s1_cfg.get("hedge_option_type", "MIRROR")).strip().upper()
                if cfg_h_type in ("", "AUTO", "MIRROR", "OPPOSITE"):
                    h_type = "CE" if main_opt == "PE" else "PE"
                else:
                    h_type = "CE" if main_opt == "PE" else cfg_h_type
                h_pref_exp = main_leg.get("expiry") or None
                h_contract = self.catalog.pick_option_contract(pos["symbol"], h_type, spot or main_leg["strike"], f"OTM{otm_depth}", expiry=h_pref_exp)
                if h_contract:
                    rem_budget = self._available_budget_for_strategy(self.s1_cfg, "S1")
                    h_lot_sz, h_qty = self._fit_hedge_qty(h_contract, int(main_leg["qty"]), lot_size, rem_budget)
                    if h_qty > 0:
                        ok, h_px, h_msg = self._execute_leg_order(h_contract, "BUY", h_qty, f"S1_OTM{otm_depth}_HEDGE")
                        if not ok and bool(self.s1_cfg.get("next_month_fallback_on_reject", True)) and not self._live_broker_block_reason():
                            exps_h = self.catalog.get_option_expiries(pos["symbol"])
                            cur_h_exp = str(h_contract.get("expiry") or "")
                            later_h_exps = [e for e in exps_h if e[:7] > cur_h_exp[:7]] if cur_h_exp else []
                            next_h_exp = later_h_exps[0] if later_h_exps else (exps_h[1] if len(exps_h) >= 2 and cur_h_exp == exps_h[0] else None)
                            if next_h_exp and next_h_exp != cur_h_exp:
                                nh_contract = self.catalog.pick_option_contract(pos["symbol"], h_type, spot or main_leg["strike"], f"OTM{otm_depth}", expiry=next_h_exp)
                                if nh_contract:
                                    nh_lot_sz, nh_qty = self._fit_hedge_qty(nh_contract, int(main_leg["qty"]), lot_size, rem_budget)
                                    if nh_qty > 0:
                                        nh_ok, nh_px, nh_msg = self._execute_leg_order(nh_contract, "BUY", nh_qty, f"S1_OTM{otm_depth}_HEDGE")
                                        if nh_ok:
                                            h_contract, h_lot_sz, h_qty, ok, h_px, h_msg = nh_contract, nh_lot_sz, nh_qty, True, nh_px, nh_msg
                        if not ok:
                            self._record_auto_failure(self._auto_hedge_failures, pos_id, "hedge", h_msg)
                        else:
                            with self.lock:
                                self._auto_hedge_failures.pop(pos_id, None)
                            h_cap = round(h_px * h_qty, 2)
                            with self.lock:
                                pos["hedge_leg"] = {
                                    "exchange": str(h_contract.get("exchange") or "NFO"),
                                    "tradingsymbol": h_contract["tradingsymbol"],
                                    "token": int(h_contract["instrument_token"]),
                                    "tick_size": float(h_contract["tick_size"]),
                                    "opt_type": h_type,
                                    "expiry": str(h_contract.get("expiry") or ""),
                                    "strike_mode": f"OTM{otm_depth}",
                                    "strike": float(h_contract["strike"]),
                                    "side": "BUY",
                                    "lot_size": h_lot_sz,
                                    "qty": h_qty,
                                    "entry_price": h_px,
                                    "last_ltp": h_px,
                                }
                                pos["capital_deployed"] = round(float(pos.get("capital_deployed") or 0.0) + h_cap, 2)
                                self.peak_capital_deployed += h_cap
                                self._save_state()
                            self._subscribe_tokens([int(h_contract["instrument_token"])])
                            log.info(
                                f"[S1 {main_opt}] Activated {drop_pct:.0f}% mirror hedge on {pos['symbol']}: "
                                f"BUY {h_contract['tradingsymbol']} x{h_qty} @ Rs.{h_px:.2f}"
                            )

        reentry_mode, exit_first_mode = self._s1_rotation_flags()
        if (reentry_mode or exit_first_mode) and not self.paused:
            df = self._fetch_5m_candles("NFO", int(pos["fut_token"]))
            exit_mode_cfg = str(self.s1_cfg.get("exit_trigger_mode") or "FIRST_MET").strip().upper()
            if exit_mode_cfg == "DYNAMIC_PHASE":
                phase_mins = float(self.s1_cfg.get("exit_tighten_after_minutes", self.max_hold_minutes))
                mins_held = (self._time_fn() - float(pos.get("entry_ts", self._time_fn()))) / 60.0
                if mins_held < phase_mins or net_pct <= 0.0:
                    exit_confirm = "L14_ONLY" if main_opt == "CE" else "H14_ONLY"
                else:
                    exit_confirm = "FIRST_MET"
            else:
                exit_confirm = exit_mode_cfg
            cross_dir, cross_rsn, bar_ts = evaluate_ema_crossover(df, confirm_mode=exit_confirm)
            exit_cross = "BEARISH" if main_opt == "CE" else "BULLISH"
            if cross_dir == exit_cross and self.last_candle_ts.get(pos_id) != bar_ts:
                self.last_candle_ts[pos_id] = bar_ts
                rsn_prefix = ("BEAR_EXIT" if main_opt == "CE" else "BULL_EXIT") if reentry_mode else "FIRST_ROT"
                ok, _ = self.exit_position(pos_id, reason=f"{rsn_prefix}_{cross_rsn}", manual=False)
                if ok and reentry_mode:
                    re_done = int(pos.get("reentries_done", 0))
                    max_re = int(self.s1_cfg.get("max_reentries_per_symbol", 1))
                    if re_done < max_re:
                        with self.lock:
                            self.s1_reentry_watch[pos["symbol"]] = {
                                "symbol": pos["symbol"],
                                "opt_type": main_opt,
                                "fut_token": int(pos["fut_token"]),
                                "fut_symbol": pos["fut_symbol"],
                                "exit_ts": self._time_fn(),
                                "exit_bar_ts": bar_ts,
                                "reentries_done": re_done,
                            }
                            self._save_state()
                        log.info(f"[S1 {main_opt}] {pos['symbol']} exited on {cross_rsn}; queued for crossover re-entry.")

    def _monitor_strategy_2(self, pos: dict, net_pct: float | None = None) -> None:
        if net_pct is None:
            unr, cap = self._compute_position_mtm(pos)
            net_pct = ((float(pos.get("realized_pnl", 0.0)) + unr) / cap) * 100.0 if cap > 0 else 0.0
        if self._check_max_hold_exit(pos, net_pct):
            return
        if not bool(self.s2_cfg.get("rotation_enabled", True)):
            return
        pos_id = pos["id"]
        df = self._fetch_5m_candles("NFO", int(pos["fut_token"]))
        cross_dir, cross_rsn, bar_ts = evaluate_ema_crossover(df)
        if not cross_dir or self.last_candle_ts.get(pos_id) == bar_ts:
            return

        main_leg = pos["main_leg"]
        want_opt = "PE" if (cross_dir == "BEARISH" and main_leg["opt_type"] == "CE") else (
            "CE" if (cross_dir == "BULLISH" and main_leg["opt_type"] == "PE") else None
        )
        if not want_opt:
            return

        self.last_candle_ts[pos_id] = bar_ts
        ok, _, leg_pnl, _ = self._close_leg(main_leg, f"ROTATE_{cross_rsn}", "S2_ROT_EXIT")
        if not ok:
            return

        with self.lock:
            pos["main_leg"] = None
            pos["realized_pnl"] = float(pos.get("realized_pnl", 0.0)) + leg_pnl
            cap_hit = self._record_closed_trade_pnl(leg_pnl, context=f"{pos_id} S2_ROT")
            if cap_hit:
                self.positions.pop(pos_id, None)
                self._save_state()
                return

        spot = self._get_spot_price(pos["symbol"])
        strike_mode = str(self.s2_cfg.get("option_strike", "ATM"))
        new_contract = self.catalog.pick_option_contract(pos["symbol"], want_opt, spot or main_leg["strike"], strike_mode)
        if not new_contract:
            with self.lock:
                self.positions.pop(pos_id, None)
                self._save_state()
            return
        ok2, new_px, _ = self._execute_leg_order(new_contract, "BUY", int(main_leg["qty"]), "S2_ROT_ENTRY")
        with self.lock:
            if ok2:
                pos["main_leg"] = {
                    "exchange": "NFO",
                    "tradingsymbol": new_contract["tradingsymbol"],
                    "token": int(new_contract["instrument_token"]),
                    "tick_size": float(new_contract["tick_size"]),
                    "opt_type": want_opt,
                    "strike_mode": strike_mode,
                    "strike": float(new_contract["strike"]),
                    "side": "BUY",
                    "qty": int(main_leg["qty"]),
                    "entry_price": new_px,
                    "last_ltp": new_px,
                }
            else:
                # Never leave old closed main_leg attached if re-entry fails
                self.positions.pop(pos_id, None)
            self._save_state()

    def _update_and_check_s3_profit_lock(self, pos: dict, net_pct: float) -> bool:
        """Ratchet S3 profit-lock floor % on combined net MTM% (+12% -> +2% BE, +15%+ -> 55% peak keep) and book exit on breach."""
        pl_cfg = self._s3_profit_lock_cfg()
        if not bool(pl_cfg.get("enabled", False)):
            return False

        prev_peak = float(pos.get("peak_profit_pct") or 0.0)
        peak_pct = max(prev_peak, float(net_pct))
        be_trig = float(pl_cfg.get("breakeven_trigger_pct", 12.0))
        be_floor = float(
            pl_cfg.get(
                "breakeven_floor_pct",
                (float(pl_cfg.get("breakeven_sl_multiplier", 1.02)) - 1.0) * 100.0,
            )
        )
        pk_trig = float(pl_cfg.get("peak_trail_trigger_pct", 15.0))
        pk_keep = float(pl_cfg.get("peak_trail_keep_frac", 0.55))

        prev_floor = pos.get("profit_lock_floor_pct")
        new_floor = float(prev_floor) if prev_floor is not None else None
        if be_trig > 0 and peak_pct >= be_trig:
            new_floor = max(new_floor, be_floor) if new_floor is not None else round(be_floor, 2)
        if pk_trig > 0 and pk_keep > 0 and peak_pct >= pk_trig:
            pk_floor = round(peak_pct * pk_keep, 2)
            new_floor = max(new_floor, pk_floor) if new_floor is not None else pk_floor

        with self.lock:
            changed = (round(peak_pct, 4) != prev_peak) or (new_floor != prev_floor)
            pos["peak_profit_pct"] = round(peak_pct, 4)
            if new_floor is not None:
                pos["profit_lock_floor_pct"] = new_floor
            if changed:
                self._save_state()

        if new_floor is not None and float(net_pct) <= new_floor:
            log.info(
                f"[S3 PROFIT LOCK] {pos['id']} MTM {net_pct:.2f}% <= locked floor {new_floor:.2f}% "
                f"(peak {peak_pct:.2f}%); booking exit."
            )
            self.exit_position(pos["id"], reason=f"S3_PROFIT_LOCK_{new_floor:.2f}PCT", manual=False)
            return True
        return False

    def _monitor_strategy_3(self, pos: dict, net_pct: float | None = None) -> None:
        if net_pct is None:
            unr, cap = self._compute_position_mtm(pos)
            net_pct = ((float(pos.get("realized_pnl", 0.0)) + unr) / cap) * 100.0 if cap > 0 else 0.0
        if self._update_and_check_s3_profit_lock(pos, net_pct):
            return
        if self._check_max_hold_exit(pos, net_pct):
            return
        if not bool(self.s3_cfg.get("rotation_enabled", True)):
            return
        pos_id = pos["id"]
        df = self._fetch_5m_candles("NFO", int(pos["fut_token"]))
        cross_dir, cross_rsn, bar_ts = evaluate_ema_crossover(df)
        if not cross_dir or self.last_candle_ts.get(pos_id) == bar_ts:
            return

        fut_leg = pos.get("future_leg")
        if not fut_leg:
            return
        want_side = "SELL" if (cross_dir == "BEARISH" and fut_leg["side"] == "BUY") else (
            "BUY" if (cross_dir == "BULLISH" and fut_leg["side"] == "SELL") else None
        )
        if not want_side:
            return

        self.last_candle_ts[pos_id] = bar_ts
        ok, _, fut_pnl, _ = self._close_leg(fut_leg, f"ROTATE_{cross_rsn}", "S3_FUT_EXIT")
        if not ok:
            return

        with self.lock:
            pos["future_leg"] = None
            pos["realized_pnl"] = float(pos.get("realized_pnl", 0.0)) + fut_pnl
            cap_hit = self._record_closed_trade_pnl(fut_pnl, context=f"{pos_id} S3_FUT_ROT")
            hedge_leg = pos.get("hedge_leg") if cap_hit else None
        if cap_hit:
            ok_h = True
            h_pnl = 0.0
            if hedge_leg:
                ok_h, _, h_pnl, _ = self._close_leg(hedge_leg, "DAILY_LOSS_CAP", "S3_CAP_EXIT")
            with self.lock:
                if hedge_leg and ok_h:
                    self.daily_realized_pnl += h_pnl
                if not hedge_leg or ok_h:
                    self.positions.pop(pos_id, None)
                else:
                    pos["future_leg"] = None
                self._save_state()
            return

        gap = float(self.s3_cfg.get("multi_order_gap_seconds", self.multi_order_gap))
        if gap > 0:
            time.sleep(min(gap, 2.0))

        fut_contract = {
            "exchange": fut_leg["exchange"],
            "tradingsymbol": fut_leg["tradingsymbol"],
            "instrument_token": fut_leg["token"],
            "tick_size": fut_leg.get("tick_size", 0.05),
        }
        ok2, new_px, _ = self._execute_leg_order(fut_contract, want_side, int(fut_leg["qty"]), "S3_FUT_REV")
        if ok2:
            with self.lock:
                pos["future_leg"] = {
                    "exchange": fut_leg["exchange"],
                    "tradingsymbol": fut_leg["tradingsymbol"],
                    "token": int(fut_leg["token"]),
                    "tick_size": float(fut_leg.get("tick_size", 0.05)),
                    "side": want_side,
                    "qty": int(fut_leg["qty"]),
                    "entry_price": new_px,
                    "last_ltp": new_px,
                }
                self._save_state()

    # ------------------------------------------------------------------
    # Strategy 4: Multi-Index 30m Base Breakout 3-Lot Trailing (12:15 - 15:15)
    # ------------------------------------------------------------------

    def _fetch_s4_index_candles(self, sym: str):
        """Fetch 5m candles for an index underlying using its active future contract."""
        sym_up = str(sym).strip().upper()
        fut = self.catalog.get_current_month_future(sym_up)
        if not fut:
            return None, None, None
        exch = fut.get("exchange", "NFO")
        tok = int(fut["instrument_token"])
        df = fetch_5m_candles(self.mconnect, exch, tok)
        return df, fut, exch

    def _evaluate_s4_index_signal(self, sym: str) -> tuple[dict | None, str]:
        """Evaluate index's own 30m consolidation base + 5m breakout above (H+C)/2 (CE) or below (L+O)/2 (PE)."""
        df, fut, _ = self._fetch_s4_index_candles(sym)
        if fut is None:
            return None, f"{sym}: missing active future contract."
        if df is None:
            return None, f"{sym}: missing 5m candles."

        max_bp = self.s4_cfg.get("max_base_range_pct", 0.35)
        min_bars = int(self.s4_cfg.get("min_bars_in_30m", 4))
        info = evaluate_30m_base_breakout(df, max_base_range_pct=max_bp, min_bars_in_30m=min_bars)
        if not info:
            return None, f"{sym}: insufficient 30m/5m history."

        if sym == str(self.s4_cfg.get("regime_symbol", "NIFTY")).strip().upper() or not self.s4_nifty_regime:
            with self.lock:
                self.s4_nifty_regime = {
                    "symbol": sym,
                    "opt_type": info["signal"],
                    "close_5m": round(info["close_5m"], 2),
                    "bull_level": info["bull_level"],
                    "bear_level": info["bear_level"],
                    "base_range_pct": info["base_range_pct"],
                    "is_base": info["is_base"],
                    "bar_ts": info["bar_ts"],
                }
        return info, f"{sym}: {info['reason']}"

    def _enter_strategy_4_option(
        self,
        sym: str,
        opt_type: str,
        signal_info: dict,
        entry_num: int = 1,
        tag: str = "S4_BASE_BREAKOUT",
    ) -> tuple[bool, str]:
        """Buy directional ATM CE/PE (3 lots default) with 30m Low/High 5m-close SL and multi-lot trailing."""
        spot = self._get_spot_price(sym)
        if not spot:
            return False, f"[S4] Spot unavailable for {sym}"

        strike_mode = str(self.s4_cfg.get("strike_mode", "ATM")).strip().upper()
        lots = max(1, int(self.s4_cfg.get("lots", 4)))
        max_lots_cap = self.s4_cfg.get("max_lots_per_position")
        if max_lots_cap is None:
            max_lots_cap = self.defaults.get("max_lots_per_position")
        if max_lots_cap is not None and int(max_lots_cap) > 0:
            lots = min(lots, int(max_lots_cap))
        sl_mode = str(self.s4_cfg.get("sl_mode", "NONE")).strip().upper()
        rem_budget = self._available_budget_for_strategy(self.s4_cfg, "S4")
        autofit_budget = bool(self.s4_cfg.get("autofit_lots_to_budget", True))
        if rem_budget is not None and rem_budget <= 0:
            return False, f"[S4] {sym} skipped: no free capital budget (Rs.{rem_budget:,.0f})"

        contract = self.catalog.pick_option_contract(sym, opt_type, spot, strike_mode)
        if not contract:
            return False, f"[S4] Missing {opt_type} {strike_mode} contract for {sym}"

        lot_size = int(contract["lot_size"])
        if rem_budget is not None:
            q, _ = self._get_live_quote(contract.get("exchange", "NFO"), contract["tradingsymbol"], int(contract["instrument_token"]))
            if q:
                est_px = extract_execution_price(q, "BUY", self.order_price_type, float(contract["tick_size"]))
                unit_cap = est_px * lot_size
                if (unit_cap * lots) > rem_budget:
                    lots = int(rem_budget // unit_cap) if (autofit_budget and unit_cap > 0) else 0
                if lots < 1:
                    return False, f"[S4] {sym} skipped: 1 lot (Rs.{unit_cap:,.0f}) exceeds free capital (Rs.{rem_budget:,.0f})"

        qty = lot_size * lots
        ok, buy_px, msg = self._execute_leg_order(contract, "BUY", qty, tag)
        if not ok:
            return False, f"[S4] Buy {strike_mode} {opt_type} failed for {sym}: {msg}"

        fut = self.catalog.get_current_month_future(sym)
        fut_exch = fut.get("exchange", "NFO") if fut else contract.get("exchange", "NFO")
        cap_deployed = round(buy_px * qty, 2)
        sl_disabled = sl_mode in ("NONE", "DISABLED", "OFF", "")
        sl_lvl = None if sl_disabled else round(float(signal_info["last_30m_low"]) if opt_type == "CE" else float(signal_info["last_30m_high"]), 2)
        hm = self._now_fn().strftime("%H:%M")

        with self.lock:
            self.positions[f"S4:{sym}"] = {
                "id": f"S4:{sym}",
                "strategy": "S4",
                "symbol": sym,
                "opt_type": opt_type,
                "lots": lots,
                "lot_size": lot_size,
                "multi_lot_stage": 0,
                "runner_sl_price": None,
                "fut_token": int(fut["instrument_token"]) if fut else None,
                "fut_symbol": fut["tradingsymbol"] if fut else sym,
                "fut_exchange": fut_exch,
                "capital_deployed": cap_deployed,
                "realized_pnl": 0.0,
                "entry_ts": self._time_fn(),
                "entry_time": hm,
                "entry_num": int(entry_num),
                "s4_entry_base_bucket": signal_info.get("base_bucket_ts"),
                "s4_sl_nifty_level": sl_lvl,
                "s4_sl_mode": sl_mode,
                "s4_last_exit_check_bar": signal_info.get("bar_ts"),
                "main_leg": {
                    "exchange": contract.get("exchange", "NFO"),
                    "tradingsymbol": contract["tradingsymbol"],
                    "token": int(contract["instrument_token"]),
                    "tick_size": float(contract["tick_size"]),
                    "opt_type": opt_type,
                    "strike_mode": strike_mode,
                    "strike": float(contract["strike"]),
                    "side": "BUY",
                    "qty": qty,
                    "lot_size": lot_size,
                    "entry_price": buy_px,
                    "last_ltp": buy_px,
                },
            }
            self.s4_entered_today.add(sym)
            self.s4_entries_count[sym] = int(self.s4_entries_count.get(sym, 0)) + 1
            if signal_info.get("base_bucket_ts"):
                buckets = self.s4_used_buckets.setdefault(sym, [])
                if signal_info["base_bucket_ts"] not in buckets:
                    buckets.append(signal_info["base_bucket_ts"])
            self.s4_reentry_watch.pop(sym, None)
            self.peak_capital_deployed += cap_deployed
            self._save_state()

        sub_tokens = [int(contract["instrument_token"])]
        if fut:
            sub_tokens.append(int(fut["instrument_token"]))
        self._subscribe_tokens(sub_tokens)
        sl_txt = "DISABLED" if sl_lvl is None else f"{sl_lvl:.2f}"
        return True, (
            f"[S4 {sym} {opt_type}] BUY {lots}L {contract['tradingsymbol']}@{buy_px:.2f} | "
            f"SL_30M={sl_txt} ({sl_mode}) | {signal_info.get('reason', '')}"
        )

    def run_strategy_4_scan(self, force: bool = False) -> tuple[bool, str]:
        """Run Strategy 4 afternoon multi-index 30m base-breakout scan (whichever 2 meet first)."""
        if not self.s4_cfg.get("enabled", True):
            return False, "Strategy 4 is disabled in config."
        can_trade, gate_msg = self._can_open_new_trade()
        if not can_trade:
            return False, gate_msg
        if self.paused and not force:
            return False, "Bot is paused."

        now = self._now_fn()
        hm = now.strftime("%H:%M")
        today_str = now.strftime("%Y-%m-%d")
        start_hm = str(self.s4_cfg.get("entry_start_time", "12:15"))
        cutoff_hm = str(self.s4_cfg.get("entry_cutoff_time", "14:45"))
        if not force and not (start_hm <= hm <= cutoff_hm):
            return False, f"Outside Strategy 4 window ({start_hm}-{cutoff_hm}, now {hm})."

        underlyings = [
            str(u).strip().upper()
            for u in (self.s4_cfg.get("underlyings") or ["BANKNIFTY"])
        ]
        skip_0dte = bool(self.s4_cfg.get("skip_0dte", False))
        max_entries = max(1, int(self.s4_cfg.get("max_entries_per_day", 1)))
        max_open = max(1, int(self.s4_cfg.get("max_open_positions", 2)))
        max_total_entries = int(self.s4_cfg.get("max_total_entries_per_day", 2))
        raw_excl = self.s4_cfg.get("exclusive_groups") or []
        excl_groups = [[str(x).strip().upper() for x in grp if str(x).strip()] for grp in raw_excl if isinstance(grp, (list, tuple))]

        entered = []
        notes = []
        for sym in underlyings:
            with self.lock:
                total_s4_entries = sum(int(v) for v in self.s4_entries_count.values())
                if max_total_entries > 0 and total_s4_entries >= max_total_entries:
                    notes.append(f"Hard max total Strategy 4 entries reached ({total_s4_entries}/{max_total_entries})")
                    break
                open_s4_cnt = sum(1 for p in self.positions.values() if p.get("strategy") == "S4")
                if open_s4_cnt >= max_open:
                    notes.append(f"Max open Strategy 4 positions reached ({open_s4_cnt}/{max_open})")
                    break
                if f"S4:{sym}" in self.positions:
                    continue
                excl_conflict = next(
                    (
                        peer
                        for grp in excl_groups
                        if sym in grp
                        for peer in grp
                        if peer != sym and (int(self.s4_entries_count.get(peer, 0)) > 0 or f"S4:{peer}" in self.positions)
                    ),
                    None,
                )
                done_cnt = int(self.s4_entries_count.get(sym, 0))
                used_b = list(self.s4_used_buckets.get(sym) or [])

            if excl_conflict:
                notes.append(f"{sym}: exclusive group conflict ({excl_conflict} already entered/open today)")
                continue

            if done_cnt >= max_entries:
                notes.append(f"{sym}: max daily entries reached ({done_cnt}/{max_entries})")
                continue

            if skip_0dte:
                act_exp = self.catalog.get_active_option_expiry(sym)
                if act_exp == today_str:
                    notes.append(f"{sym}: skipped 0DTE ({act_exp})")
                    continue

            sig_info, sig_msg = self._evaluate_s4_index_signal(sym)
            opt_type = sig_info.get("signal") if sig_info else None
            if not opt_type:
                notes.append(sig_msg)
                continue

            base_bucket = sig_info.get("base_bucket_ts")
            if base_bucket and base_bucket in used_b:
                notes.append(f"{sym}: base {base_bucket} already traded")
                continue

            ok, msg = self._enter_strategy_4_option(
                sym,
                opt_type,
                sig_info,
                entry_num=done_cnt + 1,
                tag="S4_INITIAL" if done_cnt == 0 else "S4_BASE_REENTRY",
            )
            (entered if ok else notes).append(msg)

        if entered:
            return True, "Strategy 4: " + " ; ".join(entered)
        return False, "; ".join(notes) if notes else "Strategy 4: no new entries."

    def _monitor_strategy_4(self, pos: dict, hm: str, unreal: float) -> None:
        """
        Enforce Strategy 4 exit rules:
          1. EOD square-off at exit_time (15:15)
          2. Optional early +pts target (disabled when target_option_points <= 0)
          3. Multi-lot trailing (+20%->1.10x, +40%->1.20x, +60% final) when multi_lot_trailing_enabled=True
          4. On completed 5m bar of underlying future: rolling 30m Low/High SL
          5. After 30m: EMA(C,5) vs H14/L14 exit, bypassed once L1 (+20%) hits when bypass_ema_after_l1=True
        """
        pos_id = pos["id"]
        exit_hm = str(self.s4_cfg.get("exit_time", "15:15"))
        if hm >= exit_hm:
            self.exit_position(pos_id, reason=f"S4_EOD_{exit_hm}", manual=False)
            return

        target_pts = float(self.s4_cfg.get("target_option_points", 0.0))
        early_mins = float(self.s4_cfg.get("early_target_window_minutes", 30.0))
        early_only = bool(self.s4_cfg.get("early_target_window_only", True))
        mins_held = (self._time_fn() - float(pos.get("entry_ts", self._time_fn()))) / 60.0

        main_leg = pos.get("main_leg") or {}
        entry_px = float(main_leg.get("entry_price") or 0.0)
        last_ltp = float(main_leg.get("last_ltp", entry_px))
        opt_pts = last_ltp - entry_px
        if target_pts > 0 and opt_pts >= target_pts and (mins_held < early_mins or not early_only):
            self.exit_position(pos_id, reason=f"S4_TP_{int(target_pts)}PTS", manual=False)
            return

        ml_enabled = bool(self.s4_cfg.get("multi_lot_trailing_enabled", True))
        tp_pct = float(self.s4_cfg.get("profit_target_pct", 60.0))
        if ml_enabled and self._process_multi_lot_trailing(pos, tag_prefix="S4_ML", tp_pct=tp_pct):
            return
        if not ml_enabled and self._update_and_check_profit_lock(pos):
            return

        cap_s4 = float(pos.get("capital_deployed") or 1.0)
        net_pct_s4 = ((float(pos.get("realized_pnl", 0.0)) + float(unreal)) / cap_s4) * 100.0 if cap_s4 > 0 else 0.0
        if self._check_max_hold_exit(pos, net_pct_s4):
            return

        fut_tok = pos.get("fut_token")
        if not fut_tok:
            return
        fut_exch = str(pos.get("fut_exchange") or "NFO")
        df = fetch_5m_candles(self.mconnect, fut_exch, int(fut_tok))
        min_bars = int(self.s4_cfg.get("min_bars_in_30m", 4))
        binfo = evaluate_30m_base_breakout(df, max_base_range_pct=None, min_bars_in_30m=min_bars)
        if not binfo or binfo["bar_ts"] == pos.get("s4_last_exit_check_bar"):
            return

        opt_type = pos["opt_type"]
        sl_mode = str(pos.get("s4_sl_mode") or self.s4_cfg.get("sl_mode", "NONE")).strip().upper()
        sl_enabled = sl_mode not in ("NONE", "DISABLED", "OFF", "")
        with self.lock:
            pos["s4_last_exit_check_bar"] = binfo["bar_ts"]
            cur_sl = None
            if sl_enabled:
                cur_sl = float(pos.get("s4_sl_nifty_level") or (binfo["last_30m_low"] if opt_type == "CE" else binfo["last_30m_high"]))
                if sl_mode == "ROLLING_30M":
                    if opt_type == "CE":
                        cur_sl = max(cur_sl, float(binfo["last_30m_low"]))
                    else:
                        cur_sl = min(cur_sl, float(binfo["last_30m_high"]))
                    pos["s4_sl_nifty_level"] = round(cur_sl, 2)
            self._save_state()

        close_5m = float(binfo["close_5m"])
        if sl_enabled and cur_sl is not None:
            if opt_type == "CE" and close_5m <= cur_sl:
                self.exit_position(pos_id, reason=f"S4_SL_30M_LOW_{cur_sl:.1f}", manual=False)
                return
            if opt_type == "PE" and close_5m >= cur_sl:
                self.exit_position(pos_id, reason=f"S4_SL_30M_HIGH_{cur_sl:.1f}", manual=False)
                return

        bypass_ema = bool(self.s4_cfg.get("bypass_ema_after_l1", True))
        if bypass_ema and int(pos.get("multi_lot_stage", 0)) > 0:
            return

        imm_underwater = bool(self.s4_cfg.get("ema_immediate_if_underwater", False))
        leg_pct = ((last_ltp - entry_px) / entry_px) * 100.0 if entry_px > 0 else 0.0
        if mins_held >= early_mins or (imm_underwater and leg_pct < 0.0):
            exit_mode = str(self.s4_cfg.get("exit_after_30m_ema_mode", "H14_OR_L14")).strip().upper()
            cross_dir, cross_rsn, _ = evaluate_ema_crossover(df, confirm_mode=exit_mode)
            want_exit = "BEARISH" if opt_type == "CE" else "BULLISH"
            if cross_dir == want_exit:
                self.exit_position(pos_id, reason=f"S4_EMA_{cross_rsn}", manual=False)

    # ------------------------------------------------------------------
    # Lifecycle & Status Dashboard
    # ------------------------------------------------------------------

    def get_strategy_states(self) -> dict[str, bool]:
        return {
            "S1": bool(self.s1_cfg.get("enabled", True)),
            "S2": bool(self.s2_cfg.get("enabled", True)),
            "S3": bool(self.s3_cfg.get("enabled", True)),
            "S4": bool(self.s4_cfg.get("enabled", True)),
        }

    def set_strategy_enabled(self, target: str, enabled: bool) -> tuple[bool, str]:
        """Enable or disable one, multiple ('1,3'), or 'all' strategies dynamically."""
        cfg_map = {
            "1": ("strategy_1_auto_call", self.s1_cfg),
            "S1": ("strategy_1_auto_call", self.s1_cfg),
            "2": ("strategy_2_manual_option", self.s2_cfg),
            "S2": ("strategy_2_manual_option", self.s2_cfg),
            "3": ("strategy_3_hedge_position", self.s3_cfg),
            "S3": ("strategy_3_hedge_position", self.s3_cfg),
            "4": ("strategy_4_afternoon_ratio", self.s4_cfg),
            "S4": ("strategy_4_afternoon_ratio", self.s4_cfg),
        }
        toks = [t.strip().upper() for t in str(target).replace("+", ",").split(",") if t.strip()]
        if not toks or "ALL" in toks:
            toks = ["S1", "S2", "S3", "S4"]

        changed = []
        changed_sections: dict[str, bool] = {}
        with self.lock:
            for tok in toks:
                if tok in cfg_map:
                    sec_name, sec_dict = cfg_map[tok]
                    sec_dict["enabled"] = bool(enabled)
                    changed_sections[sec_name] = bool(enabled)
                    label = tok if tok.startswith("S") else f"S{tok}"
                    if label not in changed:
                        changed.append(label)
            if not changed:
                return False, f"Unknown strategy selector '{target}'. Use 1, 2, 3, 4, 1,2,3,4, or all."
            if self.config_local_path and changed_sections:
                try:
                    existing = {}
                    if os.path.exists(self.config_local_path):
                        with open(self.config_local_path, "r", encoding="utf-8") as f:
                            existing = yaml.safe_load(f) or {}
                    for sec_name, flag in changed_sections.items():
                        existing.setdefault(sec_name, {})["enabled"] = flag
                    with open(self.config_local_path, "w", encoding="utf-8") as f:
                        yaml.safe_dump(existing, f, sort_keys=False)
                except Exception as exc:
                    log.warning(f"Failed persisting strategy toggle to {self.config_local_path}: {exc}")
            states = self.get_strategy_states()
        self._push_sse_payload("health.updated", {"strategies": states}, persist=False)
        state_word = "ENABLED" if enabled else "DISABLED"
        return True, f"{', '.join(changed)} {state_word}. Active: {states}"

    def attach_broker_session(self, mconnect, ticker=None, instrument_csv: str | None = None) -> None:
        """Upgrade from AWAITING_OTP / offline mode to a live authenticated mStock session."""
        with self.lock:
            self.mconnect = mconnect
            if instrument_csv:
                self.catalog = InstrumentCatalog(instrument_csv, today=self._now_fn().date())
            self._candle_cache.clear()
            self.broker_auth_state = "CONNECTED"
            self.broker_auth_error = None
            self._auto_exit_failures.clear()
            self._auto_hedge_failures.clear()
        if ticker is not None:
            self.set_ticker(ticker)
        self._push_sse_payload("health.updated", {"broker_auth_state": self.broker_auth_state}, persist=False)

    def get_editable_config(self) -> dict:
        """Return non-secret strategy parameters editable via API / Android app."""
        with self.lock:
            return {
                "defaults": {
                    "paper_trading": bool(self.paper_trading),
                    "max_losses_per_day": int(self.max_losses_per_day),
                    "max_capital_loss_pct": float(self.max_capital_loss_pct),
                    "max_hold_minutes": float(self.max_hold_minutes),
                    "min_hold_continue_profit_pct": float(self.min_hold_profit_pct),
                    "scan_refresh_seconds": float(self.scan_refresh_sec),
                    "multi_order_gap_seconds": float(self.multi_order_gap),
                    "max_ask_bid_diff_pct": float(self.max_spread_pct),
                    "max_ltp_age_seconds": float(self.max_ltp_age),
                },
                "strategy_1_auto_call": {
                    "enabled": bool(self.s1_cfg.get("enabled", True)),
                    "look_top_n": int(self.s1_cfg.get("look_top_n", 3)),
                    "max_open_positions": int(self.s1_cfg.get("max_open_positions", 3)),
                    "lots_per_position": int(self.s1_cfg.get("lots_per_position", 3)),
                    "max_capital_per_lot": float(self.s1_cfg.get("max_capital_per_lot", 25000.0)),
                    "fresh_entry_start_time": str(self.s1_cfg.get("fresh_entry_start_time", "09:45")),
                    "ce_fresh_entry_cutoff_time": str(self.s1_cfg.get("ce_fresh_entry_cutoff_time", "12:00")),
                    "pe_fresh_entry_cutoff_time": str(self.s1_cfg.get("pe_fresh_entry_cutoff_time", "10:30")),
                    "require_rising_adx": bool(self.s1_cfg.get("require_rising_adx", True)),
                    "max_entry_adx": float(self.s1_cfg.get("max_entry_adx", 40.0)),
                    "min_entry_atr_pct": float(self.s1_cfg.get("min_entry_atr_pct", 0.25)),
                    "adx_lot_scaling": bool(self.s1_cfg.get("adx_lot_scaling", True)),
                    "adx_lot_min_lots": int(self.s1_cfg.get("adx_lot_min_lots", 2)),
                    "adx_lot_max_lots": int(self.s1_cfg.get("adx_lot_max_lots", 4)),
                    "hedge_enabled": bool(self.s1_cfg.get("hedge_enabled", True)),
                    "hedge_trigger_drop_pct": float(self.s1_cfg.get("hedge_trigger_drop_pct", 10.0)),
                    "profit_target_pct": float(self.s1_cfg.get("profit_target_pct", 60.0)),
                    "exit_trigger_mode": str(self.s1_cfg.get("exit_trigger_mode", "DYNAMIC_PHASE")),
                    "exit_tighten_after_minutes": int(self.s1_cfg.get("exit_tighten_after_minutes", 75)),
                    "apply_max_hold_rule": bool(self.s1_cfg.get("apply_max_hold_rule", True)),
                },
                "strategy_2_manual_option": {
                    "enabled": bool(self.s2_cfg.get("enabled", True)),
                    "option_strike": str(self.s2_cfg.get("option_strike", "ATM")),
                    "lots": int(self.s2_cfg.get("lots", 2)),
                    "rotation_enabled": bool(self.s2_cfg.get("rotation_enabled", True)),
                },
                "strategy_3_hedge_position": {
                    "enabled": bool(self.s3_cfg.get("enabled", True)),
                    "lots": int(self.s3_cfg.get("lots", 1)),
                    "hedge_itm_depth": int(self.s3_cfg.get("hedge_itm_depth", 1)),
                    "multi_order_gap_seconds": float(self.s3_cfg.get("multi_order_gap_seconds", self.multi_order_gap)),
                    "rotation_enabled": bool(self.s3_cfg.get("rotation_enabled", True)),
                    "max_loss_pct": float(self.s3_cfg.get("max_loss_pct", 15.0)),
                    "profit_lock_enabled": bool(self._s3_profit_lock_cfg().get("enabled", False)),
                    "btst_enabled": bool(self._s3_btst_cfg().get("enabled", False)),
                    "btst_auto_enabled": bool(self._s3_btst_cfg().get("auto_enabled", False)),
                    "btst_auto_entry_start_time": str(self._s3_btst_cfg().get("auto_entry_start_time", "14:55")),
                    "btst_auto_entry_cutoff_time": str(self._s3_btst_cfg().get("auto_entry_cutoff_time", "15:10")),
                    "btst_next_day_exit_time": str(self._s3_btst_cfg().get("next_day_exit_time", "09:40")),
                },
            }

    def update_editable_config(self, patch: dict) -> tuple[bool, str, dict]:
        """Validate & apply partial config updates live and persist overrides if config_local_path is set."""
        if not isinstance(patch, dict):
            return False, "Invalid config payload.", self.get_editable_config()
        with self.lock:
            d_patch = patch.get("defaults") or {}
            if isinstance(d_patch, dict):
                if "paper_trading" in d_patch and bool(d_patch["paper_trading"]) != self.paper_trading:
                    self.set_paper_trading(bool(d_patch["paper_trading"]))
                if "max_losses_per_day" in d_patch:
                    self.max_losses_per_day = max(0, int(d_patch["max_losses_per_day"]))
                    self.defaults["max_losses_per_day"] = self.max_losses_per_day
                    self.daily_loss_cap_reached = self.max_losses_per_day > 0 and self.daily_losses_count >= self.max_losses_per_day
                if "max_capital_loss_pct" in d_patch:
                    self.max_capital_loss_pct = max(1.0, min(100.0, float(d_patch["max_capital_loss_pct"])))
                    self.defaults["max_capital_loss_pct"] = self.max_capital_loss_pct
                if "max_hold_minutes" in d_patch:
                    self.max_hold_minutes = max(5.0, float(d_patch["max_hold_minutes"]))
                    self.defaults["max_hold_minutes"] = self.max_hold_minutes
                if "min_hold_continue_profit_pct" in d_patch:
                    self.min_hold_profit_pct = float(d_patch["min_hold_continue_profit_pct"])
                    self.defaults["min_hold_continue_profit_pct"] = self.min_hold_profit_pct
                if "scan_refresh_seconds" in d_patch:
                    self.scan_refresh_sec = max(15.0, float(d_patch["scan_refresh_seconds"]))
                    self.defaults["scan_refresh_seconds"] = self.scan_refresh_sec
                if "multi_order_gap_seconds" in d_patch:
                    self.multi_order_gap = max(0.0, min(30.0, float(d_patch["multi_order_gap_seconds"])))
                    self.defaults["multi_order_gap_seconds"] = self.multi_order_gap
                if "max_ask_bid_diff_pct" in d_patch:
                    self.max_spread_pct = max(0.1, min(20.0, float(d_patch["max_ask_bid_diff_pct"])))
                    self.defaults["max_ask_bid_diff_pct"] = self.max_spread_pct
                if "max_ltp_age_seconds" in d_patch:
                    self.max_ltp_age = max(5.0, float(d_patch["max_ltp_age_seconds"]))
                    self.defaults["max_ltp_age_seconds"] = self.max_ltp_age

            s1_patch = patch.get("strategy_1_auto_call") or {}
            if isinstance(s1_patch, dict):
                allowed_s1 = {
                    "enabled": bool,
                    "look_top_n": lambda v: max(1, min(15, int(v))),
                    "max_open_positions": lambda v: max(1, min(10, int(v))),
                    "lots_per_position": lambda v: max(1, min(20, int(v))),
                    "max_capital_per_lot": lambda v: max(1000.0, float(v)),
                    "fresh_entry_start_time": str,
                    "ce_fresh_entry_cutoff_time": str,
                    "pe_fresh_entry_cutoff_time": str,
                    "require_rising_adx": bool,
                    "max_entry_adx": lambda v: max(10.0, min(90.0, float(v))),
                    "min_entry_atr_pct": lambda v: max(0.0, min(10.0, float(v))),
                    "adx_lot_scaling": bool,
                    "adx_lot_min_lots": lambda v: max(1, min(10, int(v))),
                    "adx_lot_max_lots": lambda v: max(1, min(20, int(v))),
                    "hedge_enabled": bool,
                    "hedge_trigger_drop_pct": lambda v: max(1.0, min(50.0, float(v))),
                    "profit_target_pct": lambda v: max(5.0, min(500.0, float(v))),
                    "exit_trigger_mode": lambda v: str(v).strip().upper(),
                    "exit_tighten_after_minutes": lambda v: max(5, int(v)),
                    "apply_max_hold_rule": bool,
                }
                for k, conv in allowed_s1.items():
                    if k in s1_patch:
                        self.s1_cfg[k] = conv(s1_patch[k])

            s2_patch = patch.get("strategy_2_manual_option") or {}
            if isinstance(s2_patch, dict):
                if "enabled" in s2_patch:
                    self.s2_cfg["enabled"] = bool(s2_patch["enabled"])
                if "option_strike" in s2_patch:
                    self.s2_cfg["option_strike"] = str(s2_patch["option_strike"]).strip().upper()
                if "lots" in s2_patch:
                    self.s2_cfg["lots"] = max(1, min(20, int(s2_patch["lots"])))
                if "rotation_enabled" in s2_patch:
                    self.s2_cfg["rotation_enabled"] = bool(s2_patch["rotation_enabled"])

            s3_patch = patch.get("strategy_3_hedge_position") or {}
            if isinstance(s3_patch, dict):
                if "enabled" in s3_patch:
                    self.s3_cfg["enabled"] = bool(s3_patch["enabled"])
                if "lots" in s3_patch:
                    self.s3_cfg["lots"] = max(1, min(20, int(s3_patch["lots"])))
                if "hedge_itm_depth" in s3_patch:
                    self.s3_cfg["hedge_itm_depth"] = max(1, min(3, int(s3_patch["hedge_itm_depth"])))
                if "multi_order_gap_seconds" in s3_patch:
                    self.s3_cfg["multi_order_gap_seconds"] = max(0.0, min(30.0, float(s3_patch["multi_order_gap_seconds"])))
                if "rotation_enabled" in s3_patch:
                    self.s3_cfg["rotation_enabled"] = bool(s3_patch["rotation_enabled"])
                if "max_loss_pct" in s3_patch:
                    self.s3_cfg["max_loss_pct"] = max(1.0, min(100.0, float(s3_patch["max_loss_pct"])))
                if "profit_lock_enabled" in s3_patch:
                    self.s3_cfg.setdefault("profit_lock", {})["enabled"] = bool(s3_patch["profit_lock_enabled"])
                if "btst_enabled" in s3_patch:
                    self.s3_cfg.setdefault("btst", {})["enabled"] = bool(s3_patch["btst_enabled"])
                if "btst_auto_enabled" in s3_patch:
                    self.s3_cfg.setdefault("btst", {})["auto_enabled"] = bool(s3_patch["btst_auto_enabled"])
                if "btst_auto_entry_start_time" in s3_patch:
                    self.s3_cfg.setdefault("btst", {})["auto_entry_start_time"] = str(s3_patch["btst_auto_entry_start_time"]).strip()
                if "btst_auto_entry_cutoff_time" in s3_patch:
                    self.s3_cfg.setdefault("btst", {})["auto_entry_cutoff_time"] = str(s3_patch["btst_auto_entry_cutoff_time"]).strip()
                if "btst_next_day_exit_time" in s3_patch:
                    self.s3_cfg.setdefault("btst", {})["next_day_exit_time"] = str(s3_patch["btst_next_day_exit_time"]).strip()

            snapshot = self.get_editable_config()
            if self.config_local_path:
                try:
                    existing = {}
                    if os.path.exists(self.config_local_path):
                        with open(self.config_local_path, "r", encoding="utf-8") as f:
                            existing = yaml.safe_load(f) or {}
                    for sec in ("defaults", "strategy_1_auto_call", "strategy_2_manual_option", "strategy_3_hedge_position"):
                        existing.setdefault(sec, {}).update(snapshot[sec])
                    with open(self.config_local_path, "w", encoding="utf-8") as f:
                        yaml.safe_dump(existing, f, sort_keys=False)
                except Exception as exc:
                    log.warning(f"Failed persisting config overrides to {self.config_local_path}: {exc}")

        self._push_sse_payload("health.updated", {"config_updated": True}, persist=False)
        return True, "Configuration updated.", snapshot

    def reconcile_broker_positions(self) -> dict:
        """
        Read-only reconciliation comparing local open legs against broker net positions
        (mConnect.get_net_position). Logs & emits SSE alerts on mismatches without mutating state.
        """
        now_ts = self._time_fn()
        self._last_reconcile_ts = now_ts
        now_iso = self._now_fn().isoformat()

        if self.paper_trading:
            rec = {"ok": True, "skipped": "PAPER_MODE", "checked_at": now_iso, "mismatches": []}
            self.last_reconciliation = rec
            return rec
        if self._live_broker_block_reason() is not None:
            rec = {"ok": True, "skipped": "BROKER_NOT_READY", "checked_at": now_iso, "mismatches": []}
            self.last_reconciliation = rec
            return rec
        if not hasattr(self.mconnect, "get_net_position"):
            rec = {"ok": True, "skipped": "NO_GET_NET_POSITION", "checked_at": now_iso, "mismatches": []}
            self.last_reconciliation = rec
            return rec

        try:
            resp = self.mconnect.get_net_position()
            js = resp.json() if hasattr(resp, "json") else resp
        except Exception as e:
            msg = f"Broker reconciliation fetch error: {e}"
            log.warning(f"[RECONCILE] {msg}")
            rec = {"ok": False, "error": msg, "checked_at": now_iso, "mismatches": []}
            self.last_reconciliation = rec
            return rec

        raw_data = (js or {}).get("data") if isinstance(js, dict) else js
        rows = []
        if isinstance(raw_data, dict):
            rows = raw_data.get("net") or raw_data.get("day") or []
        elif isinstance(raw_data, list):
            rows = raw_data

        broker_qty: dict[tuple[str, str], int] = {}
        for row in rows or []:
            if not isinstance(row, dict):
                continue
            tsym = str(row.get("tradingsymbol") or "").strip().upper()
            exch = str(row.get("exchange") or "NFO").strip().upper()
            if not tsym:
                continue
            q_raw = row.get("net_quantity")
            if q_raw is None:
                q_raw = row.get("quantity")
            try:
                q = int(float(q_raw or 0))
            except (TypeError, ValueError):
                q = 0
            if q != 0:
                key = (exch, tsym)
                broker_qty[key] = broker_qty.get(key, 0) + q

        local_qty: dict[tuple[str, str], int] = {}
        with self.lock:
            for pos in self.positions.values():
                for lkey in ("main_leg", "hedge_leg", "future_leg"):
                    leg = pos.get(lkey)
                    if not leg:
                        continue
                    tsym = str(leg.get("tradingsymbol") or "").strip().upper()
                    exch = str(leg.get("exchange") or "NFO").strip().upper()
                    if not tsym:
                        continue
                    q = int(leg.get("qty") or 0)
                    signed_q = q if str(leg.get("side") or "BUY").upper() == "BUY" else -q
                    if signed_q != 0:
                        k = (exch, tsym)
                        local_qty[k] = local_qty.get(k, 0) + signed_q

        mismatches = []
        all_keys = sorted(set(local_qty.keys()) | set(broker_qty.keys()))
        for k in all_keys:
            lq = local_qty.get(k, 0)
            bq = broker_qty.get(k, 0)
            if lq != bq:
                kind = "MISSING_AT_BROKER" if (lq != 0 and bq == 0) else (
                    "UNTRACKED_AT_BROKER" if (lq == 0 and bq != 0) else "QTY_MISMATCH"
                )
                mismatches.append({
                    "exchange": k[0],
                    "tradingsymbol": k[1],
                    "local_qty": lq,
                    "broker_qty": bq,
                    "type": kind,
                })

        rec = {
            "ok": len(mismatches) == 0,
            "checked_at": now_iso,
            "local_count": len(local_qty),
            "broker_count": len(broker_qty),
            "mismatches": mismatches,
        }
        with self.lock:
            self.last_reconciliation = rec
        if mismatches:
            summary = "; ".join(
                f"{m['exchange']}:{m['tradingsymbol']} local={m['local_qty']} broker={m['broker_qty']} ({m['type']})"
                for m in mismatches
            )
            log.warning(f"[RECONCILE] Position mismatch detected: {summary}")
            self._push_sse_payload("reconciliation.alert", {"checked_at": now_iso, "mismatches": mismatches}, persist=True)
        else:
            log.debug(f"[RECONCILE] Positions match broker ({len(local_qty)} open leg(s)).")
        return rec

    def start(self) -> None:
        if self.running:
            return
        self.running = True
        self._stop_event.clear()

        if not self.paper_trading and self._live_broker_block_reason() is None:
            try:
                self.reconcile_broker_positions()
            except Exception as e:
                log.warning(f"Startup broker reconciliation error: {e}")

        def _loop():
            log.info("Laxmi Strategy Monitor started.")
            next_tick = time.monotonic()
            while self.running and not self._stop_event.is_set():
                try:
                    self.evaluate_once()
                except Exception as e:
                    log.error(f"Monitor loop error: {e}", exc_info=True)
                next_tick += 5.0
                now_mono = time.monotonic()
                if next_tick < now_mono:
                    next_tick = now_mono + 5.0
                self._stop_event.wait(timeout=max(0.05, next_tick - now_mono))

        self._monitor_thread = threading.Thread(target=_loop, daemon=True, name="LaxmiMonitor")
        self._monitor_thread.start()

    def stop(self) -> None:
        self.running = False
        self._stop_event.set()
        self._save_state()

    def get_status(self) -> dict:
        # Refresh MTM quotes OUTSIDE self.lock so slow REST fallbacks never stall WebSocket/HTTP threads
        mtms = self._refresh_all_positions_mtm()
        with self.lock:
            pos_rows = []
            unreal_total = 0.0
            for pid, pos in self.positions.items():
                unreal, _ = mtms.get(pid, (0.0, 1.0))
                unreal_total += unreal
                legs = []
                for key in ("main_leg", "hedge_leg", "future_leg"):
                    leg = pos.get(key)
                    if leg:
                        legs.append(f"{leg['side']} {leg['tradingsymbol']} x{leg['qty']} @ {leg['entry_price']:.2f} (LTP {leg.get('last_ltp', leg['entry_price']):.2f})")
                pos_rows.append({
                    "id": pid,
                    "strategy": pos["strategy"],
                    "symbol": pos["symbol"],
                    "entry_date": pos.get("entry_date"),
                    "entry_time": pos.get("entry_time"),
                    "btst": bool(pos.get("btst", False)),
                    "unrealized_pnl": unreal,
                    "realized_pnl": round(float(pos.get("realized_pnl", 0.0)), 2),
                    "runner_sl_price": pos.get("runner_sl_price"),
                    "peak_profit_pct": pos.get("peak_profit_pct"),
                    "peak_profit_rs": pos.get("peak_profit_rs"),
                    "profit_lock_floor_pct": pos.get("profit_lock_floor_pct"),
                    "profit_lock_floor_rs": pos.get("profit_lock_floor_rs"),
                    "multi_lot_stage": int(pos.get("multi_lot_stage", 0)),
                    "lots": int(pos.get("lots") or 1),
                    "legs": legs,
                })
            return {
                "mode": "PAPER" if self.paper_trading else "LIVE",
                "broker_auth_state": self.broker_auth_state,
                "broker_auth_error": self.broker_auth_error,
                "strategies": self.get_strategy_states(),
                "paused": self.paused,
                "shutdown": self.shutdown_triggered,
                "daily_losses_count": int(self.daily_losses_count),
                "max_losses_per_day": int(self.max_losses_per_day),
                "daily_loss_cap_reached": bool(self.daily_loss_cap_reached),
                "open_count": len(pos_rows),
                "s1_reentry_watch": sorted(self.s1_reentry_watch.keys()),
                "s1_nifty_regime": dict(self.s1_nifty_regime),
                "s1_last_scan_candidates": list(self.s1_last_scan_candidates),
                "s1_last_scan_time": self.s1_last_scan_time,
                "daily_realized_pnl": round(self.daily_realized_pnl, 2),
                "unrealized_pnl": round(unreal_total, 2),
                "net_day_pnl": round(self.daily_realized_pnl + unreal_total, 2),
                "positions": pos_rows,
                "closed_trades": list(self.closed_trades_log),
                "recent_orders": list(self.recent_orders_log),
                "last_reconciliation": dict(self.last_reconciliation),
                "latest_event_id": int(self._event_seq),
            }

"""
test_laxmi_strategies.py - Unit & integration tests for Strategies 1, 2, and 3.
"""

import time
from datetime import datetime, timedelta
from zoneinfo import ZoneInfo
import pandas as pd
import pytest

import main
from instrument_utils import InstrumentCatalog, has_active_fo_contracts
from laxmi_strategy_engine import LaxmiStrategyManager
from market_utils import (
    compute_wilder_adx_atr,
    evaluate_ema_crossover,
    extract_execution_price,
    extract_latest_adx_atr,
    map_product,
    round_to_tick,
    validate_quote_guard,
)

IST = ZoneInfo("Asia/Kolkata")


class MockResp:
    def __init__(self, payload):
        self._payload = payload

    def json(self):
        return self._payload


class FakeMConnect:
    def __init__(
        self,
        prices: dict[str, float],
        candles: list | None = None,
        fail_symbol: str | None = None,
        candles_by_token: dict[str, list] | None = None,
    ):
        self.prices = prices
        self.candles = candles or []
        self.candles_by_token = {str(k): v for k, v in (candles_by_token or {}).items()}
        self.fail_symbol = fail_symbol
        self.orders = []

    def get_ohlc(self, keys):
        data = {}
        for k in keys:
            sym = k.split(":", 1)[1]
            if sym in self.prices:
                data[k] = {"instrument_token": 1001, "last_price": self.prices[sym]}
        return MockResp({"status": "success", "data": data})

    def get_ltp(self, keys):
        return self.get_ohlc(keys)

    def get_historical_chart(self, seg, tok, interval, frm, to):
        rows = self.candles_by_token.get(str(tok), self.candles)
        return MockResp({"status": "success", "data": {"candles": rows}})

    def get_intraday_chart(self, seg_id, tok, interval):
        return MockResp({"status": "success", "data": {"candles": []}})

    def place_order(self, **kwargs):
        tsym = kwargs.get("_tradingsymbol")
        self.orders.append(kwargs)
        if self.fail_symbol and tsym == self.fail_symbol:
            return MockResp([{"status": "error", "message": "Simulated leg 2 rejection"}])
        # Simulate real mStock list payload from place_order
        return MockResp([{"status": "success", "data": {"order_id": f"OID_{len(self.orders)}"}}])


@pytest.fixture
def sample_csv(tmp_path):
    p = tmp_path / "inst.csv"
    exp = (datetime.now(tz=IST).date() + timedelta(days=20)).strftime("%Y-%m-%d")
    rows = [
        "instrument_token,exchange_token,tradingsymbol,name,last_price,expiry,strike,tick_size,lot_size,instrument_type,segment,exchange",
        "13,13,ABB-EQ,ABB INDIA LTD,, , ,0.05,1,EQ,NSE,NSE",
        f"58879,58879,ABB26DECFUT,ABB,,{exp},0,0.05,125,XX,NFO,NFO",
        f"70100,70100,ABB26DEC7200CE,ABB,,{exp},7200,0.05,125,CE,NFO,NFO",
        f"70101,70101,ABB26DEC7200PE,ABB,,{exp},7200,0.05,125,PE,NFO,NFO",
        f"70131,70131,ABB26DEC7400CE,ABB,,{exp},7400,0.05,125,CE,NFO,NFO",
        f"70132,70132,ABB26DEC7400PE,ABB,,{exp},7400,0.05,125,PE,NFO,NFO",
        f"70151,70151,ABB26DEC7600CE,ABB,,{exp},7600,0.05,125,CE,NFO,NFO",
        f"70152,70152,ABB26DEC7600PE,ABB,,{exp},7600,0.05,125,PE,NFO,NFO",
        f"70171,70171,ABB26DEC7800CE,ABB,,{exp},7800,0.05,125,CE,NFO,NFO",
        f"70172,70172,ABB26DEC7800PE,ABB,,{exp},7800,0.05,125,PE,NFO,NFO",
    ]
    p.write_text("\n".join(rows), encoding="utf-8")
    return str(p)


@pytest.fixture
def base_cfg():
    return {
        "defaults": {
            "product_type": "INVEST",
            "order_type": "LIMIT",
            "order_validity": "IOC",
            "order_price_type": "BEST_BID",
            "quantity_with_hedge_lots": 1,
            "quantity_naked_lots": 2,
            "max_capital_loss_pct": 20.0,
            "shutdown_on_max_capital_loss": True,
            "max_losses_per_day": 3,
            "max_hold_minutes": 60,
            "min_hold_continue_profit_pct": 2.0,
            "max_ask_bid_diff_pct": 2.0,
            "max_ltp_age_seconds": 100.0,
            "multi_order_gap_seconds": 0.0,
            "scan_refresh_seconds": 120,
            "square_off_time": "23:59",
            "paper_trading": False,
            "scanner": {"links": ["https://chartink.com/screener/oi-10052048"]},
        },
        "strategy_1_auto_call": {
            "enabled": True,
            "look_top_n": 5,
            "fresh_entry_start_time": "00:00",
            "fresh_entry_cutoff_time": "23:59",
            "option_strike_order": ["ITM1", "ATM", "OTM1"],
            "lots_per_position": 1,
            "max_open_positions": 3,
            "max_capital_per_trade": 25000.0,
            "hedge_enabled": True,
            "hedge_trigger_drop_pct": 15.0,
            "hedge_option_type": "PE",
            "hedge_otm_depth": 2,
            "profit_target_pct": 50.0,
            "exit_on_first_rotation": True,
            "apply_max_hold_rule": True,
        },
        "strategy_2_manual_option": {
            "enabled": True,
            "option_strike": "ATM",
            "lots": 2,
            "rotation_enabled": True,
        },
        "strategy_3_hedge_position": {
            "enabled": True,
            "lots": 1,
            "multi_order_gap_seconds": 0.0,
            "hedge_itm_depth": 1,
            "long_hedge_option_type": "PE",
            "short_hedge_option_type": "CE",
            "keep_original_hedge_on_rotation": True,
        },
        "chartink_auth": {"enabled": False},
    }


def _make_crossover_candles(direction: str) -> list:
    """Create 25 5m candles where the last completed bar (-2) cleanly triggers BEARISH or BULLISH."""
    base_dt = datetime(2026, 12, 2, 9, 15, tzinfo=IST)
    candles = []
    for i in range(23):
        px = 7400.0 if direction == "BEARISH" else 7400.0
        candles.append([
            (base_dt + timedelta(minutes=5 * i)).isoformat(),
            px, px + 5.0, px - 5.0, px, 1000,
        ])
    if direction == "BEARISH":
        # Bar -2 crashes sharply so EMA(C,5) crosses below EMA(H,14)/EMA(C,20)/EMA(L,14)
        candles.append([(base_dt + timedelta(minutes=5 * 23)).isoformat(), 7400.0, 7400.0, 7250.0, 7260.0, 2000])
    else:
        # Bar -2 spikes sharply so EMA(C,5) crosses above
        candles.append([(base_dt + timedelta(minutes=5 * 23)).isoformat(), 7400.0, 7560.0, 7400.0, 7550.0, 2000])
    # Bar -1 is forming bar
    candles.append([(base_dt + timedelta(minutes=5 * 24)).isoformat(), 7400.0, 7402.0, 7398.0, 7400.0, 100])
    return candles


def test_instrument_lookup_and_market_guards(sample_csv):
    assert has_active_fo_contracts(sample_csv)
    cat = InstrumentCatalog(sample_csv)
    fut = cat.get_current_month_future("ABB")
    assert fut["tradingsymbol"] == "ABB26DECFUT"
    assert fut["lot_size"] == 125

    assert cat.pick_option_contract("ABB", "PE", 7410.0, "ITM1")["tradingsymbol"] == "ABB26DEC7600PE"
    assert cat.pick_option_contract("ABB", "CE", 7410.0, "ITM1")["tradingsymbol"] == "ABB26DEC7200CE"
    assert cat.pick_option_contract("ABB", "CE", 7410.0, "ATM")["tradingsymbol"] == "ABB26DEC7400CE"
    assert cat.pick_option_contract("ABB", "CE", 7410.0, "OTM1")["tradingsymbol"] == "ABB26DEC7600CE"

    assert map_product("INVEST", "NFO") == "NRML"
    assert map_product("INVEST", "NSE") == "CNC"

    # Quote guard checks
    ok, _ = validate_quote_guard({"last_price": 100.0, "received_at": time.time(), "depth": {"bid": [{"price": 99.5}], "ask": [{"price": 100.5}]}}, 2.0, 100.0)
    assert ok
    ok_spread, rsn = validate_quote_guard({"last_price": 100.0, "received_at": time.time(), "depth": {"bid": [{"price": 95.0}], "ask": [{"price": 100.0}]}}, 2.0, 100.0)
    assert not ok_spread and "Wide spread" in rsn
    ok_stale, rsn2 = validate_quote_guard({"last_price": 100.0, "received_at": time.time() - 120.0}, 2.0, 100.0)
    assert not ok_stale and "Stale" in rsn2

    assert extract_execution_price({"last_price": 100.0, "depth": {"bid": [{"price": 99.1}], "ask": [{"price": 99.5}]}}, "BUY", "BEST_BID", 0.05) == 99.1


def test_strategy_1_cascade_hedge_and_first_rotation_exit(sample_csv, base_cfg, tmp_path, monkeypatch):
    # ITM1 (7200CE @ 350 * 125 = 43,750 > 25k) -> ATM (7400CE @ 240 * 125 = 30k > 25k) -> OTM1 (7600CE @ 160 * 125 = 20k <= 25k)
    prices = {
        "ABB-EQ": 7405.0,
        "ABB26DECFUT": 7430.0,
        "ABB26DEC7200CE": 350.0,
        "ABB26DEC7400CE": 240.0,
        "ABB26DEC7600CE": 160.0,
        "ABB26DEC7200PE": 90.0,
    }
    mc = FakeMConnect(prices, candles=_make_crossover_candles("BEARISH"))
    mgr = LaxmiStrategyManager(mc, base_cfg, instrument_csv=sample_csv, state_file=str(tmp_path / "state.json"))
    monkeypatch.setattr(mgr.chartink, "fetch_screener_candidates", lambda url: [{"nsecode": "ABB"}])

    ok, msg = mgr.run_strategy_1_scan(force=True)
    assert ok and "ABB[OTM1]" in msg
    pos = mgr.positions["S1:ABB"]
    assert pos["main_leg"]["tradingsymbol"] == "ABB26DEC7600CE"

    # Drop Call by 16% -> should buy OTM-2 PE hedge before rotation or check hedge directly
    base_cfg["strategy_1_auto_call"]["exit_on_first_rotation"] = False
    mgr.s1_cfg["exit_on_first_rotation"] = False
    mc.prices["ABB26DEC7600CE"] = 132.0  # -17.5%
    mgr.evaluate_once()
    assert mgr.positions["S1:ABB"]["hedge_leg"] is not None
    assert mgr.positions["S1:ABB"]["hedge_leg"]["strike_mode"] == "OTM2"

    # Enable first rotation -> bearish candle exits position cleanly
    mgr.s1_cfg["exit_on_first_rotation"] = True
    mgr.evaluate_once()
    assert "S1:ABB" not in mgr.positions


def test_strategy_2_manual_option_and_rotation(sample_csv, base_cfg, tmp_path):
    prices = {
        "ABB-EQ": 7405.0,
        "ABB26DECFUT": 7430.0,
        "ABB26DEC7400CE": 240.0,
        "ABB26DEC7400PE": 210.0,
    }
    mc = FakeMConnect(prices, candles=_make_crossover_candles("BEARISH"))
    mgr = LaxmiStrategyManager(mc, base_cfg, instrument_csv=sample_csv, state_file=str(tmp_path / "state.json"))

    assert main.handle_console_command("buy call abb", mgr)
    pos = mgr.positions["S2:ABB"]
    assert pos["main_leg"]["tradingsymbol"] == "ABB26DEC7400CE"
    assert pos["main_leg"]["qty"] == 250  # 2 lots

    # Bearish crossover flips CE -> PE
    mgr.evaluate_once()
    assert mgr.positions["S2:ABB"]["main_leg"]["opt_type"] == "PE"
    assert mgr.positions["S2:ABB"]["main_leg"]["tradingsymbol"] == "ABB26DEC7400PE"


def test_strategy_3_hedge_long_short_rotation_and_rollback(sample_csv, base_cfg, tmp_path):
    prices = {
        "ABB-EQ": 7405.0,
        "ABB26DECFUT": 7430.0,
        "ABB26DEC7600PE": 390.0,
        "ABB26DEC7200CE": 350.0,
    }
    mc = FakeMConnect(prices, candles=_make_crossover_candles("BEARISH"))
    mgr = LaxmiStrategyManager(mc, base_cfg, instrument_csv=sample_csv, state_file=str(tmp_path / "state.json"))

    assert main.handle_console_command("long abb", mgr)
    pos = mgr.positions["S3:ABB"]
    assert pos["hedge_leg"]["tradingsymbol"] == "ABB26DEC7600PE"  # ITM-1 PE
    assert pos["future_leg"]["tradingsymbol"] == "ABB26DECFUT"
    assert pos["future_leg"]["side"] == "BUY"
    assert mc.orders[0]["_product"] == "NRML"  # INVEST maps to NRML on NFO

    # Bearish crossover flips ONLY Future BUY -> SELL, keeps ITM-1 PE hedge open
    mgr.evaluate_once()
    assert mgr.positions["S3:ABB"]["future_leg"]["side"] == "SELL"
    assert mgr.positions["S3:ABB"]["hedge_leg"]["tradingsymbol"] == "ABB26DEC7600PE"

    # Rollback test if Leg 2 Future fails
    mc_fail = FakeMConnect(prices, fail_symbol="ABB26DECFUT")
    mgr2 = LaxmiStrategyManager(mc_fail, base_cfg, instrument_csv=sample_csv, state_file=str(tmp_path / "state2.json"))
    ok, msg = mgr2.enter_hedge_position("ABB", "SHORT")
    assert not ok and "rolled back" in msg
    assert "S3:ABB" not in mgr2.positions
    assert len(mc_fail.orders) == 3  # Buy CE hedge -> Failed Fut -> Sell CE rollback


def test_global_20pct_loss_shutdown(sample_csv, base_cfg, tmp_path):
    base_cfg["strategy_1_auto_call"]["enabled"] = False
    prices = {"ABB-EQ": 7405.0, "ABB26DECFUT": 7430.0, "ABB26DEC7400CE": 200.0}
    mc = FakeMConnect(prices)
    mgr = LaxmiStrategyManager(mc, base_cfg, instrument_csv=sample_csv, state_file=str(tmp_path / "state.json"))
    ok, _ = mgr.enter_manual_option("ABB", "CE", lots=2)
    assert ok

    # Option drops 25% -> triggers 20% capital loss shutdown
    mc.prices["ABB26DEC7400CE"] = 150.0
    mgr.evaluate_once()
    assert mgr.shutdown_triggered is True
    assert len(mgr.positions) == 0


def test_multi_strategy_concurrent_and_ioc_retry(sample_csv, base_cfg, tmp_path, monkeypatch):
    prices = {
        "ABB-EQ": 7405.0,
        "ABB26DECFUT": 7430.0,
        "ABB26DEC7200CE": 350.0,
        "ABB26DEC7400CE": 240.0,
        "ABB26DEC7600CE": 160.0,
        "ABB26DEC7600PE": 390.0,
    }
    mc = FakeMConnect(prices)
    # Simulate IOC cancel on order 1, then COMPLETE with actual fill price on retry
    order_statuses = {}

    def fake_get_order_book():
        rows = []
        for idx, o in enumerate(mc.orders, 1):
            oid = f"OID_{idx}"
            if idx == 1:
                rows.append({"order_id": oid, "status": "CANCELLED", "status_message": "IOC unfilled", "filled_quantity": 0, "average_price": 0})
            else:
                rows.append({"order_id": oid, "status": "COMPLETE", "status_message": "OK", "filled_quantity": o["_quantity"], "average_price": o["_price"]})
        return MockResp({"status": "success", "data": rows})

    mc.get_order_book = fake_get_order_book
    mgr = LaxmiStrategyManager(mc, base_cfg, instrument_csv=sample_csv, state_file=str(tmp_path / "state.json"))
    monkeypatch.setattr(mgr.chartink, "fetch_screener_candidates", lambda url: [{"nsecode": "ABB"}])

    # Run all 3 strategies simultaneously via a single batch command on the same underlying ABB
    assert main.handle_console_command("scan; buy call abb; long abb", mgr)
    assert "S1:ABB" in mgr.positions
    assert "S2:ABB" in mgr.positions
    assert "S3:ABB" in mgr.positions
    assert mgr.get_status()["open_count"] == 3

    # Test CLI subset & runtime enable/disable toggles
    cmds = main.apply_cli_overrides(base_cfg, ["--strategies", "1,3", "--cmd", "status"])
    assert cmds == ["status"]
    assert base_cfg["strategy_1_auto_call"]["enabled"] is True
    assert base_cfg["strategy_2_manual_option"]["enabled"] is False
    assert base_cfg["strategy_3_hedge_position"]["enabled"] is True
    ok_t, _ = mgr.set_strategy_enabled("all", True)
    assert ok_t and all(mgr.get_strategy_states().values())


def test_list_response_exit_preservation_and_mode_isolation(sample_csv, base_cfg, tmp_path):
    prices = {"ABB-EQ": 7405.0, "ABB26DECFUT": 7430.0, "ABB26DEC7400CE": 200.0}
    mc = FakeMConnect(prices)
    state_path = str(tmp_path / "shared_state.json")

    # 1. Enter in LIVE mode (FakeMConnect returns list payload from place_order)
    mgr_live = LaxmiStrategyManager(mc, base_cfg, instrument_csv=sample_csv, state_file=state_path)
    ok, _ = mgr_live.enter_manual_option("ABB", "CE", lots=2)
    assert ok and "S2:ABB" in mgr_live.positions

    # 2. Failed close must preserve position in state, not falsely report success
    mc.fail_symbol = "ABB26DEC7400CE"
    ok_ex, msg_ex = mgr_live.exit_position("ABB")
    assert not ok_ex and "Exit failed" in msg_ex
    assert "S2:ABB" in mgr_live.positions

    # 3. Switching to PAPER mode on same state file must NOT restore LIVE positions
    paper_cfg = dict(base_cfg, defaults=dict(base_cfg["defaults"], paper_trading=True))
    mgr_paper = LaxmiStrategyManager(mc, paper_cfg, instrument_csv=sample_csv, state_file=state_path)
    assert len(mgr_paper.positions) == 0

    # 4. Drop command clears local tracking explicitly
    assert main.handle_console_command("drop abb", mgr_live)
    assert "S2:ABB" not in mgr_live.positions


def test_nfo_tick_size_resolution_and_rounding(tmp_path):
    p = tmp_path / "ticks.csv"
    exp = (datetime.now(tz=IST).date() + timedelta(days=20)).strftime("%Y-%m-%d")
    rows = [
        "instrument_token,exchange_token,tradingsymbol,name,last_price,expiry,strike,tick_size,lot_size,instrument_type,segment,exchange",
        "1,1,HAL,HAL,, , ,0.50,1,EQ,NSE,NSE",
        "2,2,SWIGGY,SWIGGY,, , ,0.01,1,EQ,NSE,NSE",
        "3,3,BOSCHLTD,BOSCHLTD,, , ,5.00,1,EQ,NSE,NSE",
        f"101,101,HAL26DECFUT,HAL,,{exp},0,,150,XX,NFO,NFO",
        f"102,102,HAL26DEC5500PE,HAL,,{exp},5500,,150,PE,NFO,NFO",
        f"103,103,SWIGGY26DECFUT,SWIGGY,,{exp},0,,1825,XX,NFO,NFO",
        f"104,104,SWIGGY26DEC200PE,SWIGGY,,{exp},200,,1825,PE,NFO,NFO",
        f"105,105,BOSCHLTD26DECFUT,BOSCHLTD,,{exp},0,,25,XX,NFO,NFO",
    ]
    p.write_text("\n".join(rows), encoding="utf-8")
    cat = InstrumentCatalog(str(p))

    assert cat.get_current_month_future("HAL")["tick_size"] == 0.50
    assert cat.pick_option_contract("HAL", "PE", 5450.0, "ATM")["tick_size"] == 0.05
    assert cat.get_current_month_future("SWIGGY")["tick_size"] == 0.01
    assert cat.pick_option_contract("SWIGGY", "PE", 198.0, "ATM")["tick_size"] == 0.01
    assert cat.get_current_month_future("BOSCHLTD")["tick_size"] == 5.00

    assert round_to_tick(5432.18, 0.50) == 5432.0
    assert round_to_tick(5432.35, 0.50) == 5432.5
    assert round_to_tick(53812.40, 5.00) == 53810.0
    assert round_to_tick(8.83, 0.01) == 8.83
    assert round_to_tick(196.42, 0.05) == 196.40


def test_strategy_1_reentry_with_crossover(sample_csv, base_cfg, tmp_path, monkeypatch):
    prices = {
        "ABB-EQ": 7405.0,
        "ABB26DECFUT": 7430.0,
        "ABB26DEC7200CE": 350.0,
        "ABB26DEC7400CE": 240.0,
        "ABB26DEC7600CE": 160.0,
    }
    mc = FakeMConnect(prices, candles=_make_crossover_candles("BEARISH"))
    base_cfg["strategy_1_auto_call"].update({
        "rotation_mode": "REENTRY_WITH_CROSSOVER",
        "exit_on_first_rotation": False,
        "reentry_on_crossover": True,
        "max_reentries_per_symbol": 1,
        "reentry_cooldown_minutes": 10,
        "reentry_cutoff_time": "23:59",
        "max_open_positions": 2,
    })
    mgr = LaxmiStrategyManager(mc, base_cfg, instrument_csv=sample_csv, state_file=str(tmp_path / "re_state.json"))
    monkeypatch.setattr(mgr.chartink, "fetch_screener_candidates", lambda url: [{"nsecode": "ABB"}])

    ok, _ = mgr.run_strategy_1_scan(force=True)
    assert ok and "S1:ABB" in mgr.positions

    # 1. Bearish crossover exits Call and queues ABB for bullish crossover re-entry (NO Put bought)
    mgr.evaluate_once()
    assert "S1:ABB" not in mgr.positions
    assert "ABB" in mgr.s1_reentry_watch
    assert mgr.get_status()["s1_reentry_watch"] == ["ABB"]

    # 2. Switch candles to BULLISH (later 5m bar), but cooldown (10 min) has not elapsed -> must NOT re-enter yet
    bull_shifted = []
    for row in _make_crossover_candles("BULLISH"):
        dt_new = (datetime.fromisoformat(row[0]) + timedelta(minutes=10)).isoformat()
        bull_shifted.append([dt_new] + row[1:])
    mc.candles = bull_shifted
    mgr.evaluate_once()
    assert "S1:ABB" not in mgr.positions

    # 3. After cooldown elapses -> Bullish crossover triggers Call re-entry (#1)
    mgr.s1_reentry_watch["ABB"]["exit_ts"] = time.time() - 700
    mgr.evaluate_once()
    assert "S1:ABB" in mgr.positions
    assert mgr.positions["S1:ABB"]["main_leg"]["opt_type"] == "CE"
    assert mgr.positions["S1:ABB"]["reentries_done"] == 1
    assert "ABB" not in mgr.s1_reentry_watch

    # 4. Second bearish crossover (later 5m bar) exits Call and does NOT re-queue (max_reentries_per_symbol == 1 reached)
    shifted = []
    for row in _make_crossover_candles("BEARISH"):
        dt_new = (datetime.fromisoformat(row[0]) + timedelta(minutes=25)).isoformat()
        shifted.append([dt_new] + row[1:])
    mc.candles = shifted
    mgr.evaluate_once()
    assert "S1:ABB" not in mgr.positions
    assert "ABB" not in mgr.s1_reentry_watch


def test_universal_daily_3loss_cap(sample_csv, base_cfg, tmp_path, monkeypatch):
    prices = {
        "ABB-EQ": 7405.0,
        "ABB26DECFUT": 7430.0,
        "ABB26DEC7200CE": 350.0,
        "ABB26DEC7200PE": 180.0,
        "ABB26DEC7400CE": 240.0,
        "ABB26DEC7400PE": 230.0,
        "ABB26DEC7600CE": 160.0,
    }
    mc = FakeMConnect(prices, candles=_make_crossover_candles("BEARISH"))
    base_cfg["defaults"]["max_losses_per_day"] = 3
    base_cfg["strategy_1_auto_call"].update({
        "rotation_mode": "REENTRY_WITH_CROSSOVER",
        "exit_on_first_rotation": False,
        "reentry_on_crossover": True,
        "max_reentries_per_symbol": 2,
        "reentry_cooldown_minutes": 0,
        "reentry_cutoff_time": "23:59",
    })
    state_path = str(tmp_path / "cap_state.json")
    mgr = LaxmiStrategyManager(mc, base_cfg, instrument_csv=sample_csv, state_file=state_path)
    monkeypatch.setattr(mgr.chartink, "fetch_screener_candidates", lambda url: [{"nsecode": "ABB"}])

    # Winning trade must NOT increment daily_losses_count
    ok, _ = mgr.enter_manual_option("ABB", "CE")
    assert ok
    prices["ABB26DEC7400CE"] = 270.0
    mgr.exit_position("S2:ABB")
    assert mgr.daily_losses_count == 0
    assert mgr.daily_loss_cap_reached is False

    # Loss 1: Strategy 1 Call exits at a loss on bearish crossover -> queues S1 re-entry watch
    prices["ABB26DEC7400CE"] = 240.0
    ok, _ = mgr.run_strategy_1_scan(force=True)
    assert ok and "S1:ABB" in mgr.positions
    prices["ABB26DEC7200CE"] = 310.0
    mgr.evaluate_once()
    assert mgr.daily_losses_count == 1
    assert mgr.daily_loss_cap_reached is False
    assert "ABB" in mgr.s1_reentry_watch

    # Loss 2: S2 enters CE @ 240, closes on bearish crossover @ 200 -> still < 3 so rotates to PE
    ok, _ = mgr.enter_manual_option("ABB", "CE")
    assert ok
    shifted_1 = [[(datetime.fromisoformat(r[0]) + timedelta(minutes=10)).isoformat()] + r[1:] for r in _make_crossover_candles("BEARISH")]
    mc.candles = shifted_1
    prices["ABB26DEC7400CE"] = 200.0
    mgr.evaluate_once()
    assert mgr.daily_losses_count == 2
    assert mgr.daily_loss_cap_reached is False
    assert mgr.positions["S2:ABB"]["main_leg"]["opt_type"] == "PE"

    # Loss 3: S2 PE drops from 230 -> 190 on bullish crossover -> hits 3-loss universal cap!
    # Must NOT open reversed CE leg, must pop S2:ABB, and must clear S1 reentry watch.
    shifted_2 = [[(datetime.fromisoformat(r[0]) + timedelta(minutes=25)).isoformat()] + r[1:] for r in _make_crossover_candles("BULLISH")]
    mc.candles = shifted_2
    prices["ABB26DEC7400PE"] = 190.0
    mgr.evaluate_once()
    assert mgr.daily_losses_count == 3
    assert mgr.daily_loss_cap_reached is True
    assert "S2:ABB" not in mgr.positions
    assert mgr.s1_reentry_watch == {}

    # All S1 / S2 / S3 entry paths are blocked once cap is active
    ok1, msg1 = mgr.run_strategy_1_scan(force=True)
    ok2, msg2 = mgr.enter_manual_option("ABB", "CE")
    ok3, msg3 = mgr.enter_hedge_position("ABB", "LONG")
    assert not ok1 and "cap" in msg1.lower()
    assert not ok2 and "cap" in msg2.lower()
    assert not ok3 and "cap" in msg3.lower()

    # Reload from state file preserves cap for the current IST day
    mgr_reloaded = LaxmiStrategyManager(mc, base_cfg, instrument_csv=sample_csv, state_file=state_path)
    st = mgr_reloaded.get_status()
    assert st["daily_losses_count"] == 3
    assert st["max_losses_per_day"] == 3
    assert st["daily_loss_cap_reached"] is True


def test_daily_3loss_cap_stops_s3_rotation_cleanly(sample_csv, base_cfg, tmp_path):
    prices = {
        "ABB-EQ": 7405.0,
        "ABB26DECFUT": 7430.0,
        "ABB26DEC7600PE": 390.0,
    }
    mc = FakeMConnect(prices, candles=_make_crossover_candles("BEARISH"))
    base_cfg["defaults"]["max_losses_per_day"] = 3
    mgr = LaxmiStrategyManager(mc, base_cfg, instrument_csv=sample_csv, state_file=str(tmp_path / "s3_cap.json"))

    # Simulate 2 prior losses today
    mgr.daily_losses_count = 2
    ok, _ = mgr.enter_hedge_position("ABB", "LONG")
    assert ok and "S3:ABB" in mgr.positions

    # Future drops slightly (7430 -> 7420) on bearish crossover (3rd loss today, below 20% circuit breaker):
    # Must close future AND hedge leg cleanly, pop S3:ABB, and NOT open reversed short future.
    prices["ABB26DECFUT"] = 7420.0
    mgr.evaluate_once()
    assert mgr.shutdown_triggered is False
    assert mgr.daily_losses_count == 3
    assert mgr.daily_loss_cap_reached is True
    assert "S3:ABB" not in mgr.positions
    assert [(o["_tradingsymbol"], o["_transaction_type"]) for o in mc.orders] == [
        ("ABB26DEC7600PE", "BUY"),
        ("ABB26DECFUT", "BUY"),
        ("ABB26DECFUT", "SELL"),
        ("ABB26DEC7600PE", "SELL"),
    ]


def test_strategy_1_reentry_blackout_window(sample_csv, base_cfg, tmp_path):
    prices = {
        "ABB-EQ": 7405.0,
        "ABB26DECFUT": 7430.0,
        "ABB26DEC7200CE": 350.0,
        "ABB26DEC7400CE": 240.0,
        "ABB26DEC7600CE": 160.0,
    }
    mc = FakeMConnect(prices, candles=_make_crossover_candles("BULLISH"))
    base_cfg["strategy_1_auto_call"].update({
        "rotation_mode": "REENTRY_WITH_CROSSOVER",
        "exit_on_first_rotation": False,
        "reentry_on_crossover": True,
        "max_reentries_per_symbol": 1,
        "reentry_cooldown_minutes": 0,
        "reentry_blackout_start_time": "11:30",
        "reentry_blackout_end_time": "13:30",
        "reentry_cutoff_time": "14:30",
    })
    mgr = LaxmiStrategyManager(mc, base_cfg, instrument_csv=sample_csv, state_file=str(tmp_path / "blk_state.json"))
    mgr.s1_reentry_watch["ABB"] = {
        "exit_ts": time.time() - 900,
        "exit_bar_ts": "2026-12-02T09:15:00+05:30",
        "fut_token": 58879,
        "reentries_done": 0,
    }

    # Inside 11:30-13:30 blackout -> blocked
    for blocked_hm in ("11:30", "12:30", "13:30", "14:35"):
        mgr._check_strategy_1_reentries(blocked_hm)
        assert "S1:ABB" not in mgr.positions, f"Should block re-entry at {blocked_hm}"

    # Outside blackout (e.g. 13:35 before 14:30 cutoff) -> allowed
    mgr._check_strategy_1_reentries("13:35")
    assert "S1:ABB" in mgr.positions
    assert mgr.positions["S1:ABB"]["reentries_done"] == 1


def test_strategy_1_dual_link_nifty_regime_call_and_put(sample_csv, base_cfg, tmp_path, monkeypatch):
    exp = (datetime.now(tz=IST).date() + timedelta(days=20)).strftime("%Y-%m-%d")
    nifty_csv = tmp_path / "inst_nifty.csv"
    nifty_csv.write_text(
        open(sample_csv, encoding="utf-8").read()
        + f"\n58875,58875,NIFTY26DECFUT,NIFTY,,{exp},0,0.10,75,XX,NFO,NFO\n",
        encoding="utf-8",
    )

    class TokenFakeMConnect(FakeMConnect):
        def __init__(self, prices, candles_by_token):
            super().__init__(prices)
            self.candles_by_token = candles_by_token

        def get_historical_chart(self, seg, tok, interval, frm, to):
            return MockResp({"status": "success", "data": {"candles": self.candles_by_token.get(str(tok), [])}})

    bull_candles = _make_crossover_candles("BULLISH")
    bear_candles = _make_crossover_candles("BEARISH")
    prices = {
        "ABB-EQ": 7405.0,
        "ABB26DECFUT": 7430.0,
        "ABB26DEC7200CE": 350.0,
        "ABB26DEC7400CE": 160.0,
        "ABB26DEC7600CE": 80.0,
        "ABB26DEC7600PE": 350.0,
        "ABB26DEC7400PE": 160.0,
        "ABB26DEC7200PE": 80.0,
    }
    mc = TokenFakeMConnect(prices, {"58875": bull_candles, "58879": bear_candles})
    base_cfg["defaults"]["scanner"] = {
        "call_links": ["https://chartink.com/call-link"],
        "put_links": [],
    }
    base_cfg["strategy_1_auto_call"].update({
        "hedge_otm_depth": 1,
        "nifty_regime_filter_enabled": True,
        "nifty_regime_symbol": "NIFTY",
        "nifty_fast_ema_period": 5,
        "nifty_slow_ema_period": 20,
        "rotation_mode": "REENTRY_WITH_CROSSOVER",
        "exit_on_first_rotation": False,
        "reentry_on_crossover": True,
        "max_reentries_per_symbol": 1,
        "reentry_cooldown_minutes": 0,
        "reentry_cutoff_time": "23:59",
    })
    mgr = LaxmiStrategyManager(mc, base_cfg, instrument_csv=str(nifty_csv), state_file=str(tmp_path / "dual_state.json"))
    fetched_urls = []

    def fake_fetch(url):
        fetched_urls.append(url)
        return [{"nsecode": "ABB"}]

    monkeypatch.setattr(mgr.chartink, "fetch_screener_candidates", fake_fetch)

    # 1. NIFTY EMA5 > EMA20 -> activates call_links & buys CE
    ok, msg = mgr.run_strategy_1_scan(force=True)
    assert ok and "CE" in msg
    assert fetched_urls == ["https://chartink.com/call-link"]
    assert mgr.positions["S1:ABB"]["main_leg"]["opt_type"] == "CE"
    assert mgr.get_status()["s1_nifty_regime"]["opt_type"] == "CE"
    mgr.exit_position("S1:ABB", reason="RESET_FOR_PUT_TEST")

    # 2. NIFTY EMA5 < EMA20 with empty put_links -> skips cleanly without hitting call_link
    mc.candles_by_token["58875"] = bear_candles
    ok2, msg2 = mgr.run_strategy_1_scan(force=True)
    assert not ok2 and "Put (PE)" in msg2
    assert len(fetched_urls) == 1

    # 3. Configure put_links while NIFTY bearish -> activates put_link & buys PE (ABB 7400PE)
    base_cfg["defaults"]["scanner"]["put_links"] = ["https://chartink.com/put-link"]
    ok3, msg3 = mgr.run_strategy_1_scan(force=True)
    assert ok3 and "PE" in msg3
    assert fetched_urls[-1] == "https://chartink.com/put-link"
    assert mgr.positions["S1:ABB"]["main_leg"]["opt_type"] == "PE"

    # 4. PE drops >= 15% (but < 20% SL) while ABB still bearish -> mirror OTM-1 CE hedge (ABB26DEC7600CE) is bought
    prices["ABB26DEC7400PE"] = 132.0
    mgr.evaluate_once()
    assert mgr.positions["S1:ABB"]["hedge_leg"] is not None
    assert mgr.positions["S1:ABB"]["hedge_leg"]["opt_type"] == "CE"
    assert mgr.positions["S1:ABB"]["hedge_leg"]["strike"] == 7600.0

    # 5. Underlying future flips BULLISH -> exits PE and queues ABB for PE bearish re-entry
    mc.candles_by_token["58879"] = [[(datetime.fromisoformat(r[0]) + timedelta(minutes=10)).isoformat()] + r[1:] for r in bull_candles]
    mgr.evaluate_once()
    assert "S1:ABB" not in mgr.positions
    assert mgr.s1_reentry_watch["ABB"]["opt_type"] == "PE"

    # 6. If NIFTY flips BULLISH -> queued PE must NOT re-enter even on bearish ABB cross
    mc.candles_by_token["58875"] = bull_candles
    mc.candles_by_token["58879"] = [[(datetime.fromisoformat(r[0]) + timedelta(minutes=25)).isoformat()] + r[1:] for r in bear_candles]
    mgr.s1_reentry_watch["ABB"]["exit_ts"] = time.time() - 700
    mgr.evaluate_once()
    assert "S1:ABB" not in mgr.positions

    # 7. When NIFTY flips back BEARISH -> queued PE re-enters on BEARISH ABB cross
    mc.candles_by_token["58875"] = bear_candles
    mc.candles_by_token["58879"] = [[(datetime.fromisoformat(r[0]) + timedelta(minutes=35)).isoformat()] + r[1:] for r in bear_candles]
    mgr.evaluate_once()
    assert "S1:ABB" in mgr.positions
    assert mgr.positions["S1:ABB"]["main_leg"]["opt_type"] == "PE"
    assert mgr.positions["S1:ABB"]["reentries_done"] == 1


def test_strategy_1_exit_trigger_modes(sample_csv, base_cfg, tmp_path, monkeypatch):
    from market_utils import evaluate_ema_crossover

    base_dt = datetime(2026, 12, 10, 9, 45, tzinfo=IST)
    # Construct 3-bar DF where EMA(C,5) crosses ONLY below EMA(H,14) while staying above EMA(C,20) & EMA(L,14)
    df_h14_only = pd.DataFrame([
        {"dt": base_dt, "open": 100, "high": 105, "low": 95, "close": 100, "ema_c5": 104.0, "ema_h14": 103.0, "ema_c20": 99.0, "ema_l14": 96.0},
        {"dt": base_dt + timedelta(minutes=5), "open": 102, "high": 104, "low": 98, "close": 101, "ema_c5": 102.0, "ema_h14": 103.5, "ema_c20": 99.5, "ema_l14": 96.5},
        {"dt": base_dt + timedelta(minutes=10), "open": 101, "high": 103, "low": 99, "close": 101, "ema_c5": 102.0, "ema_h14": 103.5, "ema_c20": 99.5, "ema_l14": 96.5},
    ])
    d_first, _, _ = evaluate_ema_crossover(df_h14_only, confirm_mode="FIRST_MET")
    d_c20, _, _ = evaluate_ema_crossover(df_h14_only, confirm_mode="C20_OR_L14")
    d_both, _, _ = evaluate_ema_crossover(df_h14_only, confirm_mode="H14_AND_C20")
    assert d_first == "BEARISH"
    assert d_c20 is None
    assert d_both is None

    # Construct 3-bar DF where EMA(C,5) breaks below EMA(C,20) too -> C20_OR_L14 and H14_AND_C20 both trigger BEARISH
    df_c20_break = pd.DataFrame([
        {"dt": base_dt, "open": 100, "high": 105, "low": 95, "close": 100, "ema_c5": 104.0, "ema_h14": 103.0, "ema_c20": 103.0, "ema_l14": 96.0},
        {"dt": base_dt + timedelta(minutes=5), "open": 100, "high": 103, "low": 97, "close": 98, "ema_c5": 101.0, "ema_h14": 103.2, "ema_c20": 102.5, "ema_l14": 96.5},
        {"dt": base_dt + timedelta(minutes=10), "open": 98, "high": 101, "low": 96, "close": 98, "ema_c5": 100.5, "ema_h14": 103.0, "ema_c20": 102.0, "ema_l14": 96.5},
    ])
    d_c20_b, r_c20_b, _ = evaluate_ema_crossover(df_c20_break, confirm_mode="C20_OR_L14")
    d_both_b, _, _ = evaluate_ema_crossover(df_c20_break, confirm_mode="H14_AND_C20")
    assert d_c20_b == "BEARISH" and "EMA(C,20)" in r_c20_b
    assert d_both_b == "BEARISH"

    # End-to-end Strategy 1 check: C20_OR_L14 ignores H14-only bearish cross and exits on C20 break
    prices = {"ABB-EQ": 7405.0, "ABB26DECFUT": 7430.0, "ABB26DEC7400CE": 160.0}
    mc = FakeMConnect(prices)
    base_cfg["strategy_1_auto_call"].update({
        "option_strike_order": ["ATM"],
        "exit_trigger_mode": "C20_OR_L14",
        "rotation_mode": "REENTRY_WITH_CROSSOVER",
        "exit_on_first_rotation": False,
        "reentry_on_crossover": True,
    })
    mgr = LaxmiStrategyManager(mc, base_cfg, instrument_csv=sample_csv, state_file=str(tmp_path / "exit_mode.json"))
    monkeypatch.setattr(mgr.chartink, "fetch_screener_candidates", lambda url: [{"nsecode": "ABB"}])
    ok, _ = mgr.run_strategy_1_scan(force=True)
    assert ok and "S1:ABB" in mgr.positions

    # Monkeypatch fetch_5m_candles in laxmi_strategy_engine to return H14-only wick -> must hold!
    import laxmi_strategy_engine as eng_mod
    monkeypatch.setattr(eng_mod, "fetch_5m_candles", lambda mconnect, exch, tok: df_h14_only)
    mgr.evaluate_once()
    assert "S1:ABB" in mgr.positions

    # Now return C20 break -> must exit on BEAR_EXIT_Cross below EMA(C,20)
    monkeypatch.setattr(eng_mod, "fetch_5m_candles", lambda mconnect, exch, tok: df_c20_break)
    mgr.evaluate_once()
    assert "S1:ABB" not in mgr.positions


def test_strategy_1_dynamic_phase_cutoffs_and_bearish_buffer(sample_csv, base_cfg, tmp_path, monkeypatch):
    import time as time_mod
    import laxmi_strategy_engine as eng_mod
    from market_utils import evaluate_ema_crossover, evaluate_ema_regime

    base_dt = datetime(2026, 12, 10, 9, 45, tzinfo=IST)

    # 1) evaluate_ema_regime bearish_buffer_pct=0.05 creates neutral band [EMA20*(1-0.0005), EMA20]
    closes_flat = [100.0] * 30
    def _mk_regime_df(vals):
        return pd.DataFrame({
            "dt": [base_dt + timedelta(minutes=5 * i) for i in range(len(vals))],
            "close": vals,
        })

    df_bull = _mk_regime_df(closes_flat + [100.20, 100.20])
    df_mild = _mk_regime_df(closes_flat + [99.92, 99.92])   # ~ -0.019% below EMA20 at -2 -> inside 0.05% buffer
    df_bear = _mk_regime_df(closes_flat + [99.60, 99.60])   # ~ -0.095% below EMA20 at -2 -> outside 0.05% buffer

    reg_bull, _, _, _ = evaluate_ema_regime(df_bull, fast_period=5, slow_period=20, bearish_buffer_pct=0.05)
    reg_mild, _, _, _ = evaluate_ema_regime(df_mild, fast_period=5, slow_period=20, bearish_buffer_pct=0.05)
    reg_bear, _, _, _ = evaluate_ema_regime(df_bear, fast_period=5, slow_period=20, bearish_buffer_pct=0.05)
    assert reg_bull == "BULLISH"
    assert reg_mild is None
    assert reg_bear == "BEARISH"

    # 2) L14_ONLY & H14_ONLY single-band exit confirmation modes
    df_c20_only = pd.DataFrame([
        {"dt": base_dt, "open": 100, "high": 105, "low": 95, "close": 100, "ema_c5": 104.0, "ema_h14": 103.0, "ema_c20": 103.0, "ema_l14": 96.0},
        {"dt": base_dt + timedelta(minutes=5), "open": 100, "high": 103, "low": 97, "close": 98, "ema_c5": 101.0, "ema_h14": 103.2, "ema_c20": 102.5, "ema_l14": 96.5},
        {"dt": base_dt + timedelta(minutes=10), "open": 98, "high": 101, "low": 96, "close": 98, "ema_c5": 100.5, "ema_h14": 103.0, "ema_c20": 102.0, "ema_l14": 96.5},
    ])
    df_l14_break = pd.DataFrame([
        {"dt": base_dt, "open": 100, "high": 105, "low": 95, "close": 100, "ema_c5": 98.0, "ema_h14": 103.0, "ema_c20": 101.0, "ema_l14": 97.0},
        {"dt": base_dt + timedelta(minutes=5), "open": 97, "high": 99, "low": 93, "close": 94, "ema_c5": 95.5, "ema_h14": 102.0, "ema_c20": 100.0, "ema_l14": 96.5},
        {"dt": base_dt + timedelta(minutes=10), "open": 94, "high": 96, "low": 92, "close": 93, "ema_c5": 94.5, "ema_h14": 101.0, "ema_c20": 99.0, "ema_l14": 96.0},
    ])
    df_h14_break_bull = pd.DataFrame([
        {"dt": base_dt, "open": 95, "high": 98, "low": 93, "close": 96, "ema_c5": 96.5, "ema_h14": 97.0, "ema_c20": 95.0, "ema_l14": 93.0},
        {"dt": base_dt + timedelta(minutes=5), "open": 97, "high": 101, "low": 96, "close": 100, "ema_c5": 98.5, "ema_h14": 97.5, "ema_c20": 95.5, "ema_l14": 93.5},
        {"dt": base_dt + timedelta(minutes=10), "open": 100, "high": 102, "low": 99, "close": 101, "ema_c5": 99.5, "ema_h14": 98.0, "ema_c20": 96.0, "ema_l14": 94.0},
    ])
    assert evaluate_ema_crossover(df_c20_only, confirm_mode="L14_ONLY")[0] is None
    assert evaluate_ema_crossover(df_l14_break, confirm_mode="L14_ONLY")[0] == "BEARISH"
    assert evaluate_ema_crossover(df_h14_break_bull, confirm_mode="H14_ONLY")[0] == "BULLISH"

    # 3) Asymmetric fresh entry cutoffs (PE 10:30 vs CE 11:30) + DYNAMIC_PHASE + PE re-entry
    class FakeDatetime(datetime):
        current = datetime(2026, 12, 10, 10, 45, tzinfo=IST)

        @classmethod
        def now(cls, tz=None):
            return cls.current

    monkeypatch.setattr(eng_mod, "datetime", FakeDatetime)

    prices = {
        "ABB-EQ": 7405.0,
        "ABB26DECFUT": 7430.0,
        "ABB26DEC7400CE": 160.0,
        "ABB26DEC7400PE": 150.0,
    }
    mc = FakeMConnect(prices)
    base_cfg["strategy_1_auto_call"].update({
        "call_links": ["https://chartink.com/screener/dummy-ce"],
        "put_links": ["https://chartink.com/screener/dummy-pe"],
        "option_strike_order": ["ATM"],
        "pe_fresh_entry_cutoff_time": "10:30",
        "ce_fresh_entry_cutoff_time": "11:30",
        "nifty_bearish_buffer_pct": 0.05,
        "exit_trigger_mode": "DYNAMIC_PHASE",
        "exit_tighten_after_minutes": 60,
        "hold_min_minutes": 60,
        "hold_min_profit_pct": 2.0,
        "rotation_mode": "REENTRY_WITH_CROSSOVER",
        "exit_on_first_rotation": False,
        "reentry_on_crossover": True,
        "reentry_blackout_start": "",
        "reentry_blackout_end": "",
    })
    mgr = LaxmiStrategyManager(mc, base_cfg, instrument_csv=sample_csv, state_file=str(tmp_path / "dyn_phase.json"))
    monkeypatch.setattr(mgr.chartink, "fetch_screener_candidates", lambda url: [{"nsecode": "ABB"}])

    # At 10:45 IST, BEARISH regime -> PE fresh entry blocked by 10:30 cutoff
    FakeDatetime.current = datetime(2026, 12, 10, 10, 45, tzinfo=IST)
    monkeypatch.setattr(mgr, "_get_s1_nifty_regime", lambda: ("PE", "BEARISH_TEST"))
    ok_pe, msg_pe = mgr.run_strategy_1_scan(force=False)
    assert not ok_pe and "10:30" in msg_pe
    assert "S1:ABB" not in mgr.positions

    # At 11:35 IST, BULLISH regime -> CE fresh entry blocked by 11:30 cutoff
    FakeDatetime.current = datetime(2026, 12, 10, 11, 35, tzinfo=IST)
    monkeypatch.setattr(mgr, "_get_s1_nifty_regime", lambda: ("CE", "BULLISH_TEST"))
    ok_ce_late, msg_ce_late = mgr.run_strategy_1_scan(force=False)
    assert not ok_ce_late and "11:30" in msg_ce_late

    # At 10:45 IST, BULLISH regime -> CE fresh entry allowed
    FakeDatetime.current = datetime(2026, 12, 10, 10, 45, tzinfo=IST)
    ok_ce, _ = mgr.run_strategy_1_scan(force=False)
    assert ok_ce and "S1:ABB" in mgr.positions

    # Phase 1 (<60 min): C20/H14 break ignored; must stay open until L14 breaks
    mgr.positions["S1:ABB"]["entry_ts"] = time_mod.time() - (20 * 60)
    prices["ABB26DEC7400CE"] = 170.0  # +6.25% profit, still < 60m -> Phase 1 L14_ONLY applies
    monkeypatch.setattr(eng_mod, "fetch_5m_candles", lambda mconnect, exch, tok: df_c20_only)
    mgr.evaluate_once()
    assert "S1:ABB" in mgr.positions

    # Phase 2 (>=60 min AND net_pct > 0): H14 cross alone exits via FIRST_MET
    df_h14_only = pd.DataFrame([
        {"dt": base_dt, "open": 100, "high": 105, "low": 95, "close": 100, "ema_c5": 104.0, "ema_h14": 103.0, "ema_c20": 99.0, "ema_l14": 96.0},
        {"dt": base_dt + timedelta(minutes=5), "open": 102, "high": 104, "low": 98, "close": 101, "ema_c5": 102.0, "ema_h14": 103.5, "ema_c20": 99.5, "ema_l14": 96.5},
        {"dt": base_dt + timedelta(minutes=10), "open": 101, "high": 103, "low": 99, "close": 101, "ema_c5": 102.0, "ema_h14": 103.5, "ema_c20": 99.5, "ema_l14": 96.5},
    ])
    mgr.positions["S1:ABB"]["entry_ts"] = time_mod.time() - (65 * 60)
    monkeypatch.setattr(eng_mod, "fetch_5m_candles", lambda mconnect, exch, tok: df_h14_only)
    mgr.evaluate_once()
    assert "S1:ABB" not in mgr.positions
    assert "ABB" in mgr.s1_reentry_watch

    # Rule 6: PE fresh entry before 10:30, exit on H14_ONLY, then PE re-entry after 10:30 STILL allowed
    mgr_pe = LaxmiStrategyManager(mc, base_cfg, instrument_csv=sample_csv, state_file=str(tmp_path / "dyn_phase_pe.json"))
    monkeypatch.setattr(mgr_pe.chartink, "fetch_screener_candidates", lambda url: [{"nsecode": "ABB"}])
    FakeDatetime.current = datetime(2026, 12, 10, 10, 0, tzinfo=IST)
    monkeypatch.setattr(mgr_pe, "_get_s1_nifty_regime", lambda: ("PE", "BEARISH_TEST"))
    ok_pe_early, msg_pe_early = mgr_pe.run_strategy_1_scan(force=False)
    assert ok_pe_early, msg_pe_early
    assert mgr_pe.positions["S1:ABB"]["main_leg"]["opt_type"] == "PE"

    # Exit PE in Phase 1 via H14_ONLY bullish cross at a fresh bar timestamp
    prices["ABB26DEC7400PE"] = 165.0
    mgr_pe.positions["S1:ABB"]["entry_ts"] = time_mod.time() - (20 * 60)
    df_pe_exit = pd.DataFrame([
        {"dt": base_dt + timedelta(minutes=20), "open": 95, "high": 98, "low": 93, "close": 96, "ema_c5": 96.5, "ema_h14": 97.0, "ema_c20": 95.0, "ema_l14": 93.0},
        {"dt": base_dt + timedelta(minutes=25), "open": 97, "high": 101, "low": 96, "close": 100, "ema_c5": 98.5, "ema_h14": 97.5, "ema_c20": 95.5, "ema_l14": 93.5},
        {"dt": base_dt + timedelta(minutes=30), "open": 100, "high": 102, "low": 99, "close": 101, "ema_c5": 99.5, "ema_h14": 98.0, "ema_c20": 96.0, "ema_l14": 94.0},
    ])
    monkeypatch.setattr(eng_mod, "fetch_5m_candles", lambda mconnect, exch, tok: df_pe_exit)
    mgr_pe.evaluate_once()
    assert "S1:ABB" not in mgr_pe.positions
    assert mgr_pe.s1_reentry_watch["ABB"]["opt_type"] == "PE"

    # At 10:45 IST (> 10:30 PE fresh cutoff) and after cooldown, BEARISH cross triggers PE re-entry
    FakeDatetime.current = datetime(2026, 12, 10, 10, 45, tzinfo=IST)
    mgr_pe.s1_reentry_watch["ABB"]["exit_ts"] -= 1200
    df_pe_reentry = pd.DataFrame([
        {"dt": base_dt + timedelta(minutes=35), "open": 100, "high": 105, "low": 95, "close": 100, "ema_c5": 98.0, "ema_h14": 103.0, "ema_c20": 101.0, "ema_l14": 97.0},
        {"dt": base_dt + timedelta(minutes=40), "open": 97, "high": 99, "low": 93, "close": 94, "ema_c5": 95.5, "ema_h14": 102.0, "ema_c20": 100.0, "ema_l14": 96.5},
        {"dt": base_dt + timedelta(minutes=45), "open": 94, "high": 96, "low": 92, "close": 93, "ema_c5": 94.5, "ema_h14": 101.0, "ema_c20": 99.0, "ema_l14": 96.0},
    ])
    monkeypatch.setattr(eng_mod, "fetch_5m_candles", lambda mconnect, exch, tok: df_pe_reentry)
    mgr_pe.evaluate_once()
    assert "S1:ABB" in mgr_pe.positions
    assert mgr_pe.positions["S1:ABB"]["main_leg"]["opt_type"] == "PE"
    assert mgr_pe.positions["S1:ABB"]["reentries_done"] == 1


def test_strategy_1_multi_lot_trailing_and_capital_per_lot(sample_csv, base_cfg, tmp_path, monkeypatch):
    import laxmi_strategy_engine as eng_mod

    base_dt = datetime(2026, 12, 10, 10, 0, tzinfo=IST)
    df_hold = pd.DataFrame([
        {"dt": base_dt, "open": 100, "high": 105, "low": 98, "close": 102, "ema_c5": 103.0, "ema_h14": 102.0, "ema_c20": 100.0, "ema_l14": 98.0},
        {"dt": base_dt + timedelta(minutes=5), "open": 102, "high": 106, "low": 101, "close": 104, "ema_c5": 104.0, "ema_h14": 102.5, "ema_c20": 100.5, "ema_l14": 98.5},
        {"dt": base_dt + timedelta(minutes=10), "open": 104, "high": 106, "low": 102, "close": 104, "ema_c5": 104.2, "ema_h14": 102.8, "ema_c20": 100.8, "ema_l14": 98.8},
    ])
    monkeypatch.setattr(eng_mod, "fetch_5m_candles", lambda mconnect, exch, tok: df_hold)

    base_cfg["defaults"]["multi_lot_trailing"] = {
        "leg_1": {"book_profit_pct": 20.0, "runner_sl_multiplier": 1.05},
        "leg_2": {"book_profit_pct": 40.0, "runner_sl_multiplier": 1.10},
        "leg_3": {"book_profit_pct": 50.0},
    }
    base_cfg["strategy_1_auto_call"].update({
        "option_strike_order": ["ATM"],
        "lots_per_position": 2,
        "max_capital_per_lot": 25000.0,
        "profit_target_pct": 35.0,
    })

    # 1) Reject when 1-lot ATM cost exceeds 25,000 (220 * 125 = 27,500 > 25,000/lot -> 55,000 > 50,000)
    prices_hi = {"ABB-EQ": 7405.0, "ABB26DECFUT": 7430.0, "ABB26DEC7400CE": 220.0}
    mgr_skip = LaxmiStrategyManager(FakeMConnect(prices_hi), base_cfg, instrument_csv=sample_csv, state_file=str(tmp_path / "ml_skip.json"))
    monkeypatch.setattr(mgr_skip.chartink, "fetch_screener_candidates", lambda url: [{"nsecode": "ABB"}])
    fut_abb = mgr_skip.catalog.get_current_month_future("ABB")
    ok_direct, msg_direct = mgr_skip._enter_strategy_1_option("ABB", fut_abb, "CE")
    assert not ok_direct and "50,000" in msg_direct
    ok_skip, _ = mgr_skip.run_strategy_1_scan(force=True)
    assert not ok_skip and "S1:ABB" not in mgr_skip.positions

    # 2) Enter 2 lots when 1-lot cost <= 25,000 (160 * 125 = 20,000/lot -> 40,000 <= 50,000), book Lot 1 @ +20%, exit Lot 2 @ 1.05x SL
    prices = {"ABB-EQ": 7405.0, "ABB26DECFUT": 7430.0, "ABB26DEC7400CE": 160.0}
    mgr = LaxmiStrategyManager(FakeMConnect(prices), base_cfg, instrument_csv=sample_csv, state_file=str(tmp_path / "ml_trail.json"))
    monkeypatch.setattr(mgr.chartink, "fetch_screener_candidates", lambda url: [{"nsecode": "ABB"}])
    ok, _ = mgr.run_strategy_1_scan(force=True)
    assert ok and "S1:ABB" in mgr.positions
    pos = mgr.positions["S1:ABB"]
    lot_sz = pos["lot_size"]
    epx2 = pos["main_leg"]["entry_price"]
    assert pos["lots"] == 2 and pos["main_leg"]["qty"] == lot_sz * 2

    # Price rallies +22%: Lot 1 books +20%, Runner SL arms at entry_price * 1.05
    prices["ABB26DEC7400CE"] = round(epx2 * 1.22, 2)
    mgr.evaluate_once()
    assert "S1:ABB" in mgr.positions
    assert mgr.positions["S1:ABB"]["main_leg"]["qty"] == lot_sz
    assert mgr.positions["S1:ABB"]["multi_lot_stage"] == 1
    assert mgr.positions["S1:ABB"]["runner_sl_price"] == pytest.approx(round(epx2 * 1.05, 2))
    l1_pnl = mgr.positions["S1:ABB"]["realized_pnl"]
    assert l1_pnl > 0
    assert mgr.daily_realized_pnl == pytest.approx(l1_pnl)

    # Price pulls back below runner SL: Lot 2 closes cleanly without double-counting realized P&L
    prices["ABB26DEC7400CE"] = round(epx2 * 1.03, 2)
    mgr.evaluate_once()
    assert "S1:ABB" not in mgr.positions
    assert mgr.daily_realized_pnl > l1_pnl
    assert mgr.daily_losses_count == 0

    # 3) 3-lot ratchet: +20% (1.05x SL) -> +40% (1.10x SL) -> +50% full exit
    base_cfg["strategy_1_auto_call"]["lots_per_position"] = 3
    prices3 = {"ABB-EQ": 7405.0, "ABB26DECFUT": 7430.0, "ABB26DEC7400CE": 150.0}
    mgr3 = LaxmiStrategyManager(FakeMConnect(prices3), base_cfg, instrument_csv=sample_csv, state_file=str(tmp_path / "ml_3lot.json"))
    monkeypatch.setattr(mgr3.chartink, "fetch_screener_candidates", lambda url: [{"nsecode": "ABB"}])
    ok3, _ = mgr3.run_strategy_1_scan(force=True)
    assert ok3 and mgr3.positions["S1:ABB"]["main_leg"]["qty"] == lot_sz * 3
    epx3 = mgr3.positions["S1:ABB"]["main_leg"]["entry_price"]

    prices3["ABB26DEC7400CE"] = round(epx3 * 1.21, 2)  # +21% -> Lot 1 books, 2 lots left, SL=1.05x
    mgr3.evaluate_once()
    assert mgr3.positions["S1:ABB"]["main_leg"]["qty"] == lot_sz * 2
    assert mgr3.positions["S1:ABB"]["runner_sl_price"] == pytest.approx(round(epx3 * 1.05, 2))

    # Multi-lot hold guard: once stage >= 1 (runner trailing armed), hold rule (>max_hold_minutes) does NOT kill runner
    import time as time_mod
    mgr3.positions["S1:ABB"]["entry_ts"] = time_mod.time() - (80 * 60)
    mgr3.evaluate_once()
    assert "S1:ABB" in mgr3.positions

    prices3["ABB26DEC7400CE"] = round(epx3 * 1.42, 2)  # +42% -> Lot 2 books, 1 lot left, SL=1.10x
    mgr3.evaluate_once()
    assert mgr3.positions["S1:ABB"]["main_leg"]["qty"] == lot_sz
    assert mgr3.positions["S1:ABB"]["runner_sl_price"] == pytest.approx(round(epx3 * 1.10, 2))

    prices3["ABB26DEC7400CE"] = round(epx3 * 1.52, 2)  # +52% -> Final Lot 3 hits +50% target & closes position
    mgr3.evaluate_once()
    assert "S1:ABB" not in mgr3.positions
    assert mgr3.daily_losses_count == 0

    # 4) OPT_D mode: EXIT_ON_FIRST_ROTATION + DYNAMIC_PHASE closes on cross without queuing re-entry
    base_cfg["strategy_1_auto_call"].update({
        "lots_per_position": 1,
        "rotation_mode": "EXIT_ON_FIRST_ROTATION",
        "exit_on_first_rotation": True,
        "reentry_on_crossover": False,
        "exit_trigger_mode": "DYNAMIC_PHASE",
    })
    prices4 = {"ABB-EQ": 7405.0, "ABB26DECFUT": 7430.0, "ABB26DEC7400CE": 150.0}
    mgr4 = LaxmiStrategyManager(FakeMConnect(prices4), base_cfg, instrument_csv=sample_csv, state_file=str(tmp_path / "optd_exit.json"))
    monkeypatch.setattr(mgr4.chartink, "fetch_screener_candidates", lambda url: [{"nsecode": "ABB"}])
    ok4, _ = mgr4.run_strategy_1_scan(force=True)
    assert ok4 and "S1:ABB" in mgr4.positions

    df_l14_break = pd.DataFrame([
        {"dt": base_dt, "open": 100, "high": 105, "low": 95, "close": 100, "ema_c5": 98.0, "ema_h14": 103.0, "ema_c20": 101.0, "ema_l14": 97.0},
        {"dt": base_dt + timedelta(minutes=5), "open": 97, "high": 99, "low": 93, "close": 94, "ema_c5": 95.5, "ema_h14": 102.0, "ema_c20": 100.0, "ema_l14": 96.5},
        {"dt": base_dt + timedelta(minutes=10), "open": 94, "high": 96, "low": 92, "close": 93, "ema_c5": 94.5, "ema_h14": 101.0, "ema_c20": 99.0, "ema_l14": 96.0},
    ])
    monkeypatch.setattr(eng_mod, "fetch_5m_candles", lambda mconnect, exch, tok: df_l14_break)
    mgr4.evaluate_once()
    assert "S1:ABB" not in mgr4.positions
    assert mgr4.s1_reentry_watch == {}


def test_strategy_1_c2_rising_adx_and_conviction_lot_scaling(sample_csv, base_cfg, tmp_path, monkeypatch):
    import laxmi_strategy_engine as eng_mod

    # 1) Wilder ADX/ATR computation on choppy-to-trending OHLC series shows rising ADX & finite ATR%
    base_dt = datetime(2026, 12, 14, 9, 15, tzinfo=IST)
    ohlc_rows = []
    px = 100.0
    for i in range(40):
        px += (1.5 if i >= 25 else (0.3 if i % 2 == 0 else -0.3))
        ohlc_rows.append({
            "dt": base_dt + timedelta(minutes=5 * i),
            "open": px - 0.4,
            "high": px + 0.8,
            "low": px - 0.7,
            "close": px,
        })
    ind_df = compute_wilder_adx_atr(pd.DataFrame(ohlc_rows), period=14, slope_bars=3)
    latest_ind = extract_latest_adx_atr(ind_df, period=14, slope_bars=3)
    assert latest_ind is not None
    assert latest_ind["adx14"] > 0.0 and latest_ind["atr14_pct"] > 0.0
    assert latest_ind["adx14_slope"] > 0.0

    # Helper building a minimal completed-bar DataFrame with explicit ADX/ATR metrics at iloc[-2]
    def make_metric_df(adx_val: float, slope_val: float, atr_pct_val: float) -> pd.DataFrame:
        return pd.DataFrame([
            {"dt": base_dt, "open": 100, "high": 101, "low": 99, "close": 100, "adx14": adx_val - slope_val, "adx14_slope3": slope_val, "atr14_pct": atr_pct_val, "atr14": atr_pct_val},
            {"dt": base_dt + timedelta(minutes=5), "open": 100, "high": 101, "low": 99, "close": 100, "adx14": adx_val, "adx14_slope3": slope_val, "atr14_pct": atr_pct_val, "atr14": atr_pct_val},
            {"dt": base_dt + timedelta(minutes=10), "open": 100, "high": 101, "low": 99, "close": 100, "adx14": adx_val, "adx14_slope3": slope_val, "atr14_pct": atr_pct_val, "atr14": atr_pct_val},
        ])

    base_cfg["strategy_1_auto_call"].update({
        "option_strike_order": ["ATM"],
        "lots_per_position": 3,
        "max_capital_per_lot": 25000.0,
        "require_rising_adx": True,
        "adx_slope_bars": 3,
        "max_entry_adx": 40.0,
        "adx_lot_scaling": True,
        "adx_lot_min_lots": 2,
        "adx_lot_max_lots": 4,
        "lot_scale_high_atr_pct": 0.25,
        "lot_scale_low_atr_pct": 0.20,
        "lot_scale_max_stock_adx": 38.0,
        "lot_scale_nifty_adx": 28.0,
        "lot_scale_nifty_atr_pct": 0.14,
        "lot_scale_min_nifty_adx": 20.0,
    })

    prices = {"ABB-EQ": 7405.0, "ABB26DECFUT": 7430.0, "ABB26DEC7400CE": 150.0}
    mgr = LaxmiStrategyManager(FakeMConnect(prices), base_cfg, instrument_csv=sample_csv, state_file=str(tmp_path / "c2.json"))
    monkeypatch.setattr(mgr.chartink, "fetch_screener_candidates", lambda url: [{"nsecode": "ABB"}])
    mgr.s1_nifty_regime = {"symbol": "NIFTY", "opt_type": "CE", "adx14": 30.0, "atr14_pct": 0.16}
    fut_abb = mgr.catalog.get_current_month_future("ABB")
    lot_sz = int(fut_abb["lot_size"])

    # 2) Falling 5m ADX (slope <= 0) skips fresh entry cleanly
    monkeypatch.setattr(eng_mod, "fetch_5m_candles", lambda mc, ex, tok: make_metric_df(28.0, -0.8, 0.26))
    ok_fall, msg_fall = mgr._enter_strategy_1_option("ABB", fut_abb, "CE")
    assert not ok_fall and "not rising" in msg_fall
    assert "S1:ABB" not in mgr.positions

    # 2b) Exhausted 5m ADX (>= max_entry_adx 40.0) even with positive slope skips entry cleanly
    monkeypatch.setattr(eng_mod, "fetch_5m_candles", lambda mc, ex, tok: make_metric_df(43.0, 2.1, 0.30))
    ok_exh, msg_exh = mgr._enter_strategy_1_option("ABB", fut_abb, "CE")
    assert not ok_exh and "exhausted" in msg_exh
    assert "S1:ABB" not in mgr.positions

    # 3) Rising ADX + High conviction (stATR>=0.25%, stADX<38, nfADX>=28) scales up to 4 lots
    monkeypatch.setattr(eng_mod, "fetch_5m_candles", lambda mc, ex, tok: make_metric_df(32.0, 1.4, 0.27))
    ok_4l, label_4l = mgr._enter_strategy_1_option("ABB", fut_abb, "CE")
    assert ok_4l and label_4l == "ABB[ATM]"
    assert mgr.positions["S1:ABB"]["lots"] == 4
    assert mgr.positions["S1:ABB"]["main_leg"]["qty"] == lot_sz * 4
    assert "HIGH_4L" in mgr.positions["S1:ABB"]["adx_sizing_note"]

    # 4) Rising ADX + Low ATR / exhausted stock ADX (>=38) scales down to 2 lots
    mgr.positions.clear()
    mgr.s1_nifty_regime = {"symbol": "NIFTY", "opt_type": "CE", "adx14": 22.0, "atr14_pct": 0.10}
    monkeypatch.setattr(eng_mod, "fetch_5m_candles", lambda mc, ex, tok: make_metric_df(39.0, 0.6, 0.24))
    ok_2l, label_2l = mgr._enter_strategy_1_option("ABB", fut_abb, "CE")
    assert ok_2l and label_2l == "ABB[ATM]"
    assert mgr.positions["S1:ABB"]["lots"] == 2
    assert mgr.positions["S1:ABB"]["main_leg"]["qty"] == lot_sz * 2
    assert "LOW_2L" in mgr.positions["S1:ABB"]["adx_sizing_note"]

    # 5) Rising ADX + Standard volatility/ADX stays at 3 base lots
    mgr.positions.clear()
    monkeypatch.setattr(eng_mod, "fetch_5m_candles", lambda mc, ex, tok: make_metric_df(26.0, 0.9, 0.22))
    ok_3l, label_3l = mgr._enter_strategy_1_option("ABB", fut_abb, "CE")
    assert ok_3l and label_3l == "ABB[ATM]"
    assert mgr.positions["S1:ABB"]["lots"] == 3
    assert mgr.positions["S1:ABB"]["main_leg"]["qty"] == lot_sz * 3
    assert "BASE_3L" in mgr.positions["S1:ABB"]["adx_sizing_note"]

    # 6) Choppy NIFTY (0 < nfADX < 20.0) downgrades standard setup to 2 lots
    mgr.positions.clear()
    mgr.s1_nifty_regime = {"symbol": "NIFTY", "opt_type": "CE", "adx14": 18.6, "atr14_pct": 0.11}
    monkeypatch.setattr(eng_mod, "fetch_5m_candles", lambda mc, ex, tok: make_metric_df(26.0, 0.9, 0.22))
    ok_nf_2l, label_nf_2l = mgr._enter_strategy_1_option("ABB", fut_abb, "CE")
    assert ok_nf_2l and label_nf_2l == "ABB[ATM]"
    assert mgr.positions["S1:ABB"]["lots"] == 2
    assert mgr.positions["S1:ABB"]["main_leg"]["qty"] == lot_sz * 2
    assert "LOW_2L" in mgr.positions["S1:ABB"]["adx_sizing_note"]

    # 7) Volatility floor (min_entry_atr_pct: 0.25) skips < 0.25% ATR and passes >= 0.25%
    mgr.positions.clear()
    mgr.s1_cfg["min_entry_atr_pct"] = 0.25
    monkeypatch.setattr(eng_mod, "fetch_5m_candles", lambda mc, ex, tok: make_metric_df(26.0, 0.9, 0.24))
    ok_low_atr, msg_low_atr = mgr._enter_strategy_1_option("ABB", fut_abb, "CE")
    assert not ok_low_atr and "ATR% too low" in msg_low_atr
    assert "S1:ABB" not in mgr.positions

    monkeypatch.setattr(eng_mod, "fetch_5m_candles", lambda mc, ex, tok: make_metric_df(26.0, 0.9, 0.25))
    ok_min_atr, label_min_atr = mgr._enter_strategy_1_option("ABB", fut_abb, "CE")
    assert ok_min_atr and label_min_atr == "ABB[ATM]"
    assert mgr.positions["S1:ABB"]["lots"] == 2  # nfADX 18.6 < 20 downgrades to 2 lots


def test_opencharts_bridge_endpoints_and_conformance(base_cfg, sample_csv, tmp_path, monkeypatch):
    import json
    import urllib.request
    import pandas as pd
    import laxmi_opencharts_bridge as oc_mod

    prices = {"ABB-EQ": 7405.0, "ABB26DECFUT": 7430.0, "ABB26DEC7400CE": 150.0}
    mgr = LaxmiStrategyManager(
        FakeMConnect(prices),
        base_cfg,
        instrument_csv=sample_csv,
        state_file=str(tmp_path / "oc.json"),
    )
    bridge = oc_mod.LaxmiOpenChartsBridge(mgr, host="127.0.0.1", port=0)

    # Provide deterministic 5m candles without hitting external Yahoo network
    base_dt = pd.Timestamp("2026-12-16 09:15:00+05:30")
    sample_df = pd.DataFrame([
        {
            "dt": base_dt + pd.Timedelta(minutes=5 * i),
            "open": 25800.0 + i,
            "high": 25810.0 + i,
            "low": 25795.0 + i,
            "close": 25805.0 + i,
            "volume": 1000.0 + i,
        }
        for i in range(40)
    ])
    monkeypatch.setattr(bridge.market_cache, "fetch_yahoo_df", lambda *a, **kw: sample_df)
    monkeypatch.setattr(oc_mod, "fetch_5m_candles", lambda *a, **kw: None)

    bridge.start(blocking=False)
    try:
        actual_port = bridge._server.server_address[1]
        base = f"http://127.0.0.1:{actual_port}"

        with urllib.request.urlopen(f"{base}/api/opencharts/symbols") as r:
            syms = json.loads(r.read().decode("utf-8"))
        assert any(s["name"] == "NIFTY" for s in syms)
        assert any(s["name"] == "ABB" and s["tickSize"] > 0 for s in syms)

        to_ms = int(sample_df.iloc[20]["dt"].timestamp() * 1000)
        with urllib.request.urlopen(f"{base}/api/opencharts/candles?symbol=NIFTY&timeframe=5m&toMs={to_ms}&limit=50") as r:
            candles = json.loads(r.read().decode("utf-8"))
        assert len(candles) == 20  # strictly toMs-exclusive
        assert candles == sorted(candles, key=lambda c: c["time"])
        assert candles[-1]["time"] < 1e11  # seconds precision

        with urllib.request.urlopen(f"{base}/api/opencharts/health") as r:
            health = json.loads(r.read().decode("utf-8"))
        assert health["mode"] == "LIVE"
        assert health["s1_nifty_regime"]["opt_type"] in ("CE", "PE", "NEUTRAL")

        # Place S2 CE order via /api/opencharts/orders
        req = urllib.request.Request(
            f"{base}/api/opencharts/orders",
            data=json.dumps({
                "accountId": oc_mod.LIVE_ACCOUNT_ID,
                "symbol": "ABB",
                "side": "BUY",
                "type": "MARKET",
                "quantity": 2,
                "strategyMode": "S2_OPTION",
            }).encode("utf-8"),
            headers={"Content-Type": "application/json"},
            method="POST",
        )
        with urllib.request.urlopen(req) as r:
            placed = json.loads(r.read().decode("utf-8"))
        assert "order" in placed and "S2:ABB" in mgr.positions

        # Position shows up and closes cleanly via DELETE
        with urllib.request.urlopen(f"{base}/api/opencharts/positions") as r:
            pos_list = json.loads(r.read().decode("utf-8"))
        assert len(pos_list) >= 1
        del_req = urllib.request.Request(
            f"{base}/api/opencharts/positions/{urllib.parse.quote(pos_list[0]['id'])}",
            method="DELETE",
        )
        with urllib.request.urlopen(del_req) as r:
            del_res = json.loads(r.read().decode("utf-8"))
        assert del_res["ok"] is True
        assert "S2:ABB" not in mgr.positions
    finally:
        bridge.stop()


def _make_s4_csv(tmp_path, nf_days=4, bn_days=15):
    now_d = datetime.now(tz=IST).date()
    nf_exp = (now_d + timedelta(days=nf_days)).strftime("%Y-%m-%d")
    bn_exp = (now_d + timedelta(days=bn_days)).strftime("%Y-%m-%d")
    rows = [
        "instrument_token,exchange_token,tradingsymbol,name,last_price,expiry,strike,tick_size,lot_size,instrument_type,segment,exchange",
        f"90001,90001,NIFTY26DECFUT,NIFTY,,{bn_exp},0,0.10,65,XX,NFO,NFO",
        f"90002,90002,BANKNIFTY26DECFUT,BANKNIFTY,,{bn_exp},0,0.20,30,XX,NFO,NFO",
        f"90003,90003,FINNIFTY26DECFUT,FINNIFTY,,{bn_exp},0,0.05,60,XX,NFO,NFO",
        f"90004,90004,SENSEX26DECFUT,SENSEX,,{bn_exp},0,0.20,25,XX,BFO,BFO",
        f"90005,90005,MIDCPNIFTY26DECFUT,MIDCPNIFTY,,{bn_exp},0,0.05,120,XX,NFO,NFO",
    ]
    tok = 91000
    for i in range(-6, 7):
        k = 25000 + i * 50
        for ot in ("CE", "PE"):
            tok += 1
            rows.append(f"{tok},{tok},NIFTY26W{k}{ot},NIFTY,,{nf_exp},{k},0.05,65,{ot},NFO,NFO")
        kb = 60000 + i * 100
        for ot in ("CE", "PE"):
            tok += 1
            rows.append(f"{tok},{tok},BANKNIFTY26D{kb}{ot},BANKNIFTY,,{bn_exp},{kb},0.05,30,{ot},NFO,NFO")
        kf = 27000 + i * 50
        for ot in ("CE", "PE"):
            tok += 1
            rows.append(f"{tok},{tok},FINNIFTY26D{kf}{ot},FINNIFTY,,{bn_exp},{kf},0.05,60,{ot},NFO,NFO")
        ks = 84000 + i * 100
        for ot in ("CE", "PE"):
            tok += 1
            rows.append(f"{tok},{tok},SENSEX26W{ks}{ot},SENSEX,,{nf_exp},{ks},0.05,25,{ot},BFO,BFO")
        km = 12500 + i * 25
        for ot in ("CE", "PE"):
            tok += 1
            rows.append(f"{tok},{tok},MIDCPNIFTY26D{km}{ot},MIDCPNIFTY,,{bn_exp},{km},0.05,120,{ot},NFO,NFO")
    p = tmp_path / "s4_inst.csv"
    p.write_text("\n".join(rows), encoding="utf-8")
    return str(p)


def _trend_candles(base_price: float, step: float, atr_amp: float, n: int = 35):
    base_dt = datetime.now(tz=IST) - timedelta(minutes=5 * n)
    out = []
    for i in range(n):
        c = base_price + i * step
        o = c - (step * 0.5)
        h = max(o, c) + atr_amp
        l = min(o, c) - atr_amp
        out.append([(base_dt + timedelta(minutes=5 * i)).isoformat(), o, h, l, c, 1000 + i])
    return out


def _s4_base_breakout_candles(
    direction: str = "CE",
    base_half_range: float = 15.0,
    breakout_close: float | None = None,
    post_closes: list[float] | None = None,
    center: float = 25000.0,
):
    """
    Build >=28 5m NSE/BSE candles on today's date aligned to 09:15-based 30m buckets:
      - Warmup bars: 10:15 .. 12:10 (24 bars around center)
      - Base 30m bar: 12:15 .. 12:40 (6 bars inside [center - base_half_range, center + base_half_range])
      - Completed breakout bar at 12:45 (+ optional subsequent completed bars)
      - Trailing live/forming bar (+5m after last completed bar)
    """
    d = datetime.now(tz=IST).date()
    start_dt = datetime(d.year, d.month, d.day, 10, 15, tzinfo=IST)
    candles = []
    # 24 warmup bars: 10:15 to 12:10
    for i in range(24):
        dt = start_dt + timedelta(minutes=5 * i)
        candles.append([dt.isoformat(), center, center + 8.0, center - 8.0, center, 1000 + i])

    # 6 bars forming completed 12:15-12:45 base bucket
    b_start = datetime(d.year, d.month, d.day, 12, 15, tzinfo=IST)
    for i in range(6):
        dt = b_start + timedelta(minutes=5 * i)
        candles.append([dt.isoformat(), center, center + base_half_range, center - base_half_range, center, 2000 + i])

    if breakout_close is None:
        breakout_close = (center + 25.0) if direction == "CE" else (center - 25.0)
    t_brk = datetime(d.year, d.month, d.day, 12, 45, tzinfo=IST)
    candles.append([
        t_brk.isoformat(),
        center,
        max(center, breakout_close) + 2.0,
        min(center, breakout_close) - 2.0,
        breakout_close,
        3000,
    ])

    last_dt = t_brk
    for j, cl in enumerate(post_closes or []):
        last_dt = t_brk + timedelta(minutes=5 * (j + 1))
        candles.append([last_dt.isoformat(), cl, cl + 4.0, cl - 4.0, cl, 3100 + j])

    # Trailing forming bar (iloc[-1], excluded from iloc[:-1] completed bars)
    candles.append([(last_dt + timedelta(minutes=5)).isoformat(), breakout_close, breakout_close + 1.0, breakout_close - 1.0, breakout_close, 4000])
    return candles


def test_strategy4_30m_base_breakout_ce_pe_and_base_filter(base_cfg, tmp_path, monkeypatch):
    import laxmi_strategy_engine as eng

    orders = []

    def _ok_ord(**kw):
        orders.append((kw["tradingsymbol"], kw["transaction_type"], kw["quantity"]))
        return True, f"OID_{len(orders)}", float(kw["price"]), "OK"

    monkeypatch.setattr(eng, "place_strategy_order", _ok_ord)
    csv_path = _make_s4_csv(tmp_path, nf_days=4, bn_days=15)
    prices = {
        "NIFTY26DECFUT": 25030.0,
        "NIFTY26W25050CE": 140.0,
        "NIFTY26W25000CE": 160.0,
        "NIFTY26W25000PE": 135.0,
        "NIFTY26W24950PE": 110.0,
    }
    cfg = dict(base_cfg)
    cfg["strategy_4_afternoon_ratio"] = {
        "enabled": True,
        "underlyings": ["NIFTY"],
        "regime_symbol": "NIFTY",
        "entry_start_time": "00:00",
        "entry_cutoff_time": "23:59",
        "exit_time": "23:59",
        "strike_mode": "ATM",
        "lots": 2,
        "max_base_range_pct": 0.35,
        "min_bars_in_30m": 4,
        "skip_0dte": False,
        "target_option_points": 50.0,
        "early_target_window_minutes": 30,
        "early_target_window_only": True,
        "exit_after_30m_ema_mode": "H14_OR_L14",
        "sl_mode": "ROLLING_30M",
        "max_entries_per_day": 2,
    }

    # 1. Wide prev 30m bar (+/- 60 pts = 120 pts / 0.48% > 0.35%) must NOT enter
    wide_candles = _s4_base_breakout_candles(direction="CE", base_half_range=60.0, breakout_close=25045.0)
    mgr_wide = LaxmiStrategyManager(
        FakeMConnect(dict(prices), candles=wide_candles),
        cfg,
        instrument_csv=csv_path,
        state_file=str(tmp_path / "s4_wide.json"),
    )
    ok_w, msg_w = mgr_wide.run_strategy_4_scan(force=True)
    assert ok_w is False and "No base" in msg_w
    assert "S4:NIFTY" not in mgr_wide.positions

    # 2. Tight consolidation base (+/- 15 pts = 30 pts / 0.12% <= 0.35%) -> CE entry > (25015+25000)/2 = 25007.5
    bull_candles = _s4_base_breakout_candles(direction="CE", base_half_range=15.0, breakout_close=25030.0)
    mgr_ce = LaxmiStrategyManager(
        FakeMConnect(dict(prices), candles=bull_candles),
        cfg,
        instrument_csv=csv_path,
        state_file=str(tmp_path / "s4_ce.json"),
    )
    ok_ce, _ = mgr_ce.run_strategy_4_scan(force=True)
    assert ok_ce is True and "S4:NIFTY" in mgr_ce.positions
    pos_ce = mgr_ce.positions["S4:NIFTY"]
    assert pos_ce["opt_type"] == "CE"
    assert pos_ce["main_leg"]["strike"] == 25050.0
    assert pos_ce["main_leg"]["qty"] == 130  # 2 lots * 65
    assert pos_ce["s4_sl_nifty_level"] == 24985.0  # prev 30m Low

    # Duplicate entry on SAME 30m base bucket must be blocked even after exit
    mgr_ce.exit_position("S4:NIFTY", reason="MANUAL_TEST")
    ok_dup, msg_dup = mgr_ce.run_strategy_4_scan(force=True)
    assert ok_dup is False and "already traded" in msg_dup

    # 3. Bearish 5m close < prev 30m (L+O)/2 = (24985+25000)/2 = 24992.5 -> PE entry with SL = 25015.0 High
    prices_pe = dict(prices, NIFTY26DECFUT=24970.0)
    bear_candles = _s4_base_breakout_candles(direction="PE", base_half_range=15.0, breakout_close=24970.0)
    mgr_pe = LaxmiStrategyManager(
        FakeMConnect(prices_pe, candles=bear_candles),
        cfg,
        instrument_csv=csv_path,
        state_file=str(tmp_path / "s4_pe.json"),
    )
    ok_pe, _ = mgr_pe.run_strategy_4_scan(force=True)
    assert ok_pe is True and "S4:NIFTY" in mgr_pe.positions
    pos_pe = mgr_pe.positions["S4:NIFTY"]
    assert pos_pe["opt_type"] == "PE"
    assert pos_pe["main_leg"]["strike"] == 24950.0
    assert pos_pe["main_leg"]["qty"] == 130
    assert pos_pe["s4_sl_nifty_level"] == 25015.0  # prev 30m High


def test_strategy4_early_50pt_target_sl_30m_and_post30m_ema_exit(base_cfg, tmp_path, monkeypatch):
    import laxmi_strategy_engine as eng

    monkeypatch.setattr(eng, "place_strategy_order", lambda **kw: (True, f"OID_{kw['tradingsymbol']}", float(kw["price"]), "OK"))
    csv_path = _make_s4_csv(tmp_path, nf_days=4, bn_days=15)

    cfg = dict(base_cfg)
    cfg["strategy_4_afternoon_ratio"] = {
        "enabled": True,
        "underlyings": ["NIFTY"],
        "regime_symbol": "NIFTY",
        "entry_start_time": "00:00",
        "entry_cutoff_time": "23:59",
        "exit_time": "23:59",
        "strike_mode": "ATM",
        "lots": 2,
        "max_base_range_pct": 0.35,
        "min_bars_in_30m": 4,
        "skip_0dte": False,
        "target_option_points": 50.0,
        "early_target_window_minutes": 30,
        "early_target_window_only": True,
        "exit_after_30m_ema_mode": "H14_OR_L14",
        "sl_mode": "ENTRY_BASE",
        "max_entries_per_day": 2,
    }

    # 1. Early +50 pts target inside first 30 min -> exits S4_TP_50PTS
    prices = {"NIFTY26DECFUT": 25030.0, "NIFTY26W25050CE": 140.0}
    fk1 = FakeMConnect(prices, candles=_s4_base_breakout_candles(direction="CE", base_half_range=15.0, breakout_close=25030.0))
    mgr1 = LaxmiStrategyManager(fk1, cfg, instrument_csv=csv_path, state_file=str(tmp_path / "s4_tp50.json"))
    ok1, _ = mgr1.run_strategy_4_scan(force=True)
    assert ok1 and "S4:NIFTY" in mgr1.positions
    fk1.prices["NIFTY26W25050CE"] = mgr1.positions["S4:NIFTY"]["main_leg"]["entry_price"] + 52.0
    unreal1, _ = mgr1._compute_position_mtm(mgr1.positions["S4:NIFTY"])
    mgr1._monitor_strategy_4(mgr1.positions["S4:NIFTY"], "12:55", unreal1)
    assert "S4:NIFTY" not in mgr1.positions
    assert mgr1.daily_realized_pnl > 6000.0

    # 2. 5m close below prev 30m Low (24985) -> exits via S4_SL_30M_LOW
    fk2 = FakeMConnect(dict(prices), candles=_s4_base_breakout_candles(direction="CE", base_half_range=15.0, breakout_close=25025.0))
    mgr2 = LaxmiStrategyManager(fk2, cfg, instrument_csv=csv_path, state_file=str(tmp_path / "s4_sl.json"))
    ok2, _ = mgr2.run_strategy_4_scan(force=True)
    assert ok2 and "S4:NIFTY" in mgr2.positions
    fk2.candles = _s4_base_breakout_candles(direction="CE", base_half_range=15.0, breakout_close=25025.0, post_closes=[24980.0])
    mgr2._monitor_strategy_4(mgr2.positions["S4:NIFTY"], "12:55", -1000.0)
    assert "S4:NIFTY" not in mgr2.positions

    # 3. After 30m held: EMA(C,5) crosses below EMA(H,14)/EMA(L,14) -> exits via S4_EMA_*
    # Push spot slightly above prev 30m low (24992) yet sharply down enough from rally peak so EMA(5) < EMA(L,14)
    fk3 = FakeMConnect(dict(prices), candles=_s4_base_breakout_candles(direction="CE", base_half_range=15.0, breakout_close=25060.0))
    mgr3 = LaxmiStrategyManager(fk3, cfg, instrument_csv=csv_path, state_file=str(tmp_path / "s4_ema.json"))
    ok3, _ = mgr3.run_strategy_4_scan(force=True)
    assert ok3 and "S4:NIFTY" in mgr3.positions
    # First <30m: EMA cross should NOT exit early
    mgr3.positions["S4:NIFTY"]["entry_ts"] = time.time() - (10 * 60)
    fk3.candles = _s4_base_breakout_candles(direction="CE", base_half_range=15.0, breakout_close=25060.0, post_closes=[25080.0, 24996.0])
    mgr3._monitor_strategy_4(mgr3.positions["S4:NIFTY"], "12:55", 200.0)
    assert "S4:NIFTY" in mgr3.positions
    # Wait another bar at >= 35m held: EMA(C,5) crosses below EMA(L,14) above SL (24985) -> exits cleanly
    mgr3.positions["S4:NIFTY"]["entry_ts"] = time.time() - (35 * 60)
    fk3.candles = _s4_base_breakout_candles(direction="CE", base_half_range=15.0, breakout_close=25060.0, post_closes=[25080.0, 25040.0, 24995.0])
    mgr3._monitor_strategy_4(mgr3.positions["S4:NIFTY"], "13:20", 100.0)
    assert "S4:NIFTY" not in mgr3.positions


def test_strategy4_multi_index_max2_open_3lot_trailing_and_bypass_ema_after_l1(base_cfg, tmp_path, monkeypatch):
    import laxmi_strategy_engine as eng

    orders = []

    def _ok_ord(**kw):
        orders.append((kw["exchange"], kw["tradingsymbol"], kw["transaction_type"], kw["quantity"], kw.get("tag")))
        return True, f"OID_{len(orders)}", float(kw["price"]), "OK"

    monkeypatch.setattr(eng, "place_strategy_order", _ok_ord)
    csv_path = _make_s4_csv(tmp_path, nf_days=4, bn_days=15)

    prices = {
        "NIFTY26DECFUT": 25005.0,
        "BANKNIFTY26DECFUT": 60080.0,
        "FINNIFTY26DECFUT": 27040.0,
        "SENSEX26DECFUT": 84120.0,
        "MIDCPNIFTY26DECFUT": 12525.0,
        "BANKNIFTY26D60100CE": 400.0,
        "FINNIFTY26D27050CE": 200.0,
        "SENSEX26W84100CE": 500.0,
        "MIDCPNIFTY26D12525CE": 120.0,
    }
    # NIFTY has NO breakout (flat at center 25000); BANKNIFTY (CE), SENSEX (CE, BFO), FINNIFTY (CE) break out
    candles_by_tok = {
        "90001": _s4_base_breakout_candles(direction="CE", base_half_range=15.0, breakout_close=25000.0, center=25000.0),
        "90002": _s4_base_breakout_candles(direction="CE", base_half_range=40.0, breakout_close=60120.0, center=60000.0),
        "90003": _s4_base_breakout_candles(direction="CE", base_half_range=20.0, breakout_close=27060.0, center=27000.0),
        "90004": _s4_base_breakout_candles(direction="CE", base_half_range=50.0, breakout_close=84160.0, center=84000.0),
        "90005": _s4_base_breakout_candles(direction="CE", base_half_range=10.0, breakout_close=12530.0, center=12500.0),
    }

    cfg = dict(base_cfg)
    cfg["defaults"] = {
        **base_cfg["defaults"],
        "multi_lot_trailing": {
            "leg_1": {"book_profit_pct": 20.0, "runner_sl_multiplier": 1.10},
            "leg_2": {"book_profit_pct": 40.0, "runner_sl_multiplier": 1.20},
            "leg_3": {"book_profit_pct": 60.0},
        },
    }
    cfg["strategy_4_afternoon_ratio"] = {
        "enabled": True,
        "underlyings": ["NIFTY", "BANKNIFTY", "SENSEX"],
        "regime_symbol": "NIFTY",
        "entry_start_time": "00:00",
        "entry_cutoff_time": "23:59",
        "exit_time": "23:59",
        "strike_mode": "ATM",
        "lots": 3,
        "max_open_positions": 2,
        "max_entries_per_day": 1,
        "max_total_entries_per_day": 2,
        "max_base_range_pct": 0.30,
        "min_bars_in_30m": 4,
        "skip_0dte": False,
        "target_option_points": 0.0,
        "early_target_window_minutes": 30,
        "early_target_window_only": True,
        "multi_lot_trailing_enabled": True,
        "profit_target_pct": 60.0,
        "bypass_ema_after_l1": True,
        "exit_after_30m_ema_mode": "H14_OR_L14",
        "sl_mode": "ENTRY_BASE",
    }

    fk = FakeMConnect(prices, candles_by_token=candles_by_tok)
    mgr = LaxmiStrategyManager(fk, cfg, instrument_csv=csv_path, state_file=str(tmp_path / "s4_multi.json"))
    ok, _ = mgr.run_strategy_4_scan(force=True)
    assert ok is True
    # Whichever 2 met first: BANKNIFTY & SENSEX (NIFTY had no breakout; FINNIFTY & MIDCPNIFTY capped out at max_open=2)
    assert set(mgr.positions.keys()) == {"S4:BANKNIFTY", "S4:SENSEX"}
    p_bn = mgr.positions["S4:BANKNIFTY"]
    p_sx = mgr.positions["S4:SENSEX"]
    assert p_bn["main_leg"]["qty"] == 90  # 3 * 30
    assert p_sx["main_leg"]["exchange"] == "BFO" and p_sx["main_leg"]["qty"] == 75  # 3 * 25

    # L1 (+20%) partial close on BANKNIFTY -> books 1 lot (30 qty), ratchets SL to 1.10x, keeps 60 qty
    bn_epx = p_bn["main_leg"]["entry_price"]
    fk.prices["BANKNIFTY26D60100CE"] = round(bn_epx * 1.25, 2)
    unreal, _ = mgr._compute_position_mtm(p_bn)
    mgr._monitor_strategy_4(p_bn, "12:55", unreal)
    assert p_bn["multi_lot_stage"] == 1
    assert p_bn["main_leg"]["qty"] == 60
    assert p_bn["runner_sl_price"] == round(bn_epx * 1.10, 2)

    # Post-30m bearish EMA crossover on BANKNIFTY must be BYPASSED because L1 (+20%) already hit!
    p_bn["entry_ts"] = time.time() - (40 * 60)
    fk.candles_by_token["90002"] = _s4_base_breakout_candles(
        direction="CE", base_half_range=40.0, breakout_close=60120.0, post_closes=[60150.0, 60020.0, 59970.0], center=60000.0
    )
    fk.prices["BANKNIFTY26D60100CE"] = round(bn_epx * 1.15, 2)  # above runner_sl (1.10x) & NIFTY/BN above base_low 59960
    unreal2, _ = mgr._compute_position_mtm(p_bn)
    mgr._monitor_strategy_4(p_bn, "13:30", unreal2)
    assert "S4:BANKNIFTY" in mgr.positions

    # Now hit +65% -> closes L2 (+40%) + final L3 (+60%) cleanly; BANKNIFTY max_entries_per_day=1 prevents re-entry
    fk.prices["BANKNIFTY26D60100CE"] = round(bn_epx * 1.65, 2)
    unreal3, _ = mgr._compute_position_mtm(p_bn)
    mgr._monitor_strategy_4(p_bn, "13:45", unreal3)
    assert "S4:BANKNIFTY" not in mgr.positions
    assert mgr.s4_entries_count["BANKNIFTY"] == 1
    assert mgr.daily_realized_pnl > 18000.0

    # Hard max_total_entries_per_day=2 blocks even NIFTY when NIFTY later breaks out (even after BANKNIFTY closed)
    fk.candles_by_token["90001"] = _s4_base_breakout_candles(direction="CE", base_half_range=15.0, breakout_close=25030.0, center=25000.0)
    ok2, msg2 = mgr.run_strategy_4_scan(force=True)
    assert ok2 is False and "2/2" in msg2
    assert set(mgr.positions.keys()) == {"S4:SENSEX"}

    # Verify live config.yaml matches Rs. 2,00,000 10-point Profit & Loss champion settings
    live_cfg = main.load_config()
    assert live_cfg["defaults"]["total_capital_limit"] == 200000.0
    assert live_cfg["defaults"]["max_lots_per_position"] == 4
    assert live_cfg["defaults"]["max_capital_loss_pct"] == 20.0
    assert live_cfg["defaults"]["max_losses_per_day"] == 0
    assert live_cfg["defaults"]["max_hold_minutes"] == 60
    assert live_cfg["defaults"]["min_hold_continue_profit_pct"] == 0.0
    assert live_cfg["defaults"]["profit_lock"] == {
        "enabled": True,
        "breakeven_trigger_pct": 12.0,
        "breakeven_sl_multiplier": 1.02,
        "peak_trail_trigger_pct": 15.0,
        "peak_trail_keep_frac": 0.55,
    }
    live_scan = live_cfg["defaults"]["scanner"]
    assert live_scan["pick_fresh_top_n"] == 3
    assert live_scan["sort_by_pct_change"] is True
    assert live_scan["snapshot_cache_enabled"] is True
    assert live_scan["snapshot_cache_start_time"] == "09:15"
    assert live_scan["snapshot_cache_end_time"] == "15:30"
    live_s1 = live_cfg["strategy_1_auto_call"]
    assert live_s1["look_top_n"] == 3
    assert live_s1["sort_by_pct_change"] is True
    assert live_s1["both_sides_enabled"] is True
    assert live_s1["trade_mode"] == "BOTH_SIDES_ALPHA"
    assert live_s1["nifty_regime_filter_enabled"] is True
    assert live_s1["ce_require_nifty_regime"] is True
    assert live_s1["pe_require_nifty_regime"] is False
    assert live_s1["exclude_symbols"] == ["NIFTY", "BANKNIFTY", "FINNIFTY", "MIDCPNIFTY", "NIFTYNXT50", "SENSEX"]
    assert live_s1["max_open_positions"] == 4
    assert live_s1["ce_max_open_positions"] == 2
    assert live_s1["pe_max_open_positions"] == 2
    assert live_s1["ce_fresh_entry_cutoff_time"] == "11:00"
    assert live_s1["exit_tighten_after_minutes"] == 60
    assert live_s1["hedge_trigger_drop_pct"] == 11.5
    assert live_s1["hedge_option_type"] == "MIRROR"
    assert live_s1["apply_max_hold_rule"] is True
    assert live_cfg["strategy_2_manual_option"]["apply_max_hold_rule"] is True
    live_s3 = live_cfg["strategy_3_hedge_position"]
    assert live_s3["entry_mode"] == "AUTO_BTST"
    assert live_s3["apply_max_hold_rule"] is True
    assert live_s3["rotation_enabled"] is True
    assert live_s3["max_loss_pct"] == 15.0
    assert live_s3["max_total_capital_budget"] == 200000.0
    assert live_s3["profit_lock"] == {
        "enabled": True,
        "breakeven_trigger_pct": 20.0,
        "breakeven_floor_pct": 3.0,
        "peak_trail_trigger_pct": 25.0,
        "peak_trail_keep_frac": 0.55,
    }
    assert live_s3["btst"]["enabled"] is True
    assert live_s3["btst"]["next_day_exit_time"] == "09:40"
    assert live_s3["btst"]["max_overnight_days"] == 1
    assert live_s3["btst"]["disable_max_hold_rule"] is True
    assert live_s3["btst"]["auto_enabled"] is True
    assert live_s3["btst"]["auto_entry_start_time"] == "15:00"
    assert live_s3["btst"]["auto_entry_cutoff_time"] == "15:10"
    assert live_s3["btst"]["max_open_positions"] == 2
    assert live_s3["btst"]["max_auto_entries_per_day"] == 3
    assert live_s3["btst"]["look_top_n"] == 5
    assert live_s3["btst"]["halt_on_intraday_sl"] is True
    assert live_s3["btst"]["skip_within_dte_days"] == 2
    assert live_s3["btst"]["max_pct_change"] == 6.5
    assert live_s3["btst"]["min_hedge_capital_per_trade"] == 20000.0
    assert live_s3["btst"]["max_hedge_capital_per_trade"] == 35000.0
    assert live_s3["btst"]["max_fut_to_hedge_leverage_ratio"] == 35.0
    assert live_s3["btst"]["min_nifty_day_move_pct"] == 0.0
    assert live_s3["btst"]["friday_min_nifty_move_pct"] == 0.0
    assert live_s3["btst"]["carry_only_if_mtm_above_pct"] == -5.0
    assert live_s3["btst"]["allow_0940_trail_extension_above_pct"] == 0.0
    assert live_s3["btst"]["trail_extension_min_s1_free_budget"] == 150000.0
    assert live_s3["btst"]["trail_extension_max_exit_time"] == "10:00"
    assert live_s1["min_entry_atr_pct"] == 0.25
    assert live_s1["max_total_capital_budget"] == 200000.0
    assert live_s1["max_lots_per_position"] == 3
    assert live_s1["session_square_off_time"] == ""
    assert live_s1["max_loss_pct"] == 20.0
    assert live_s1["autofit_lots_to_budget"] is True
    assert live_s1["next_month_fallback_on_reject"] is True
    live_s4 = live_cfg["strategy_4_afternoon_ratio"]
    assert live_s4["underlyings"] == ["BANKNIFTY"]
    assert not live_s4.get("exclusive_groups")
    assert live_s4["entry_cutoff_time"] == "12:55"
    assert live_s4["lots"] == 4
    assert live_s4["max_lots_per_position"] == 4
    assert live_s4["max_total_capital_budget"] == 200000.0
    assert live_s4["autofit_lots_to_budget"] is True
    assert live_s4["max_open_positions"] == 2
    assert live_s4["max_entries_per_day"] == 1
    assert live_s4["max_total_entries_per_day"] == 2
    assert live_s4["max_base_range_pct"] == 0.25
    assert live_s4["skip_0dte"] is True
    assert live_s4["max_loss_pct"] == 15.0
    assert live_s4["sl_mode"] == "NONE"
    assert live_s4["apply_max_hold_rule"] is True
    assert live_s4["ema_immediate_if_underwater"] is True
    assert live_s4["bypass_ema_after_l1"] is True


def test_capital_budget_autofit_and_s4_6lot_single_final_exit(base_cfg, tmp_path, monkeypatch):
    import laxmi_strategy_engine as eng

    orders = []

    def _ok_ord(**kw):
        orders.append((kw["tradingsymbol"], kw["transaction_type"], kw["quantity"], kw.get("tag")))
        return True, f"OID_{len(orders)}", float(kw["price"]), "OK"

    monkeypatch.setattr(eng, "place_strategy_order", _ok_ord)
    csv_path = _make_s4_csv(tmp_path, nf_days=4, bn_days=15)

    # Prices: NIFTY 25050CE @ 140 (1L = 9,100; 6L = 54,600), BANKNIFTY 60100CE @ 600 (1L = 18,000; 6L = 108,000)
    prices = {
        "NIFTY26DECFUT": 25030.0,
        "BANKNIFTY26DECFUT": 60080.0,
        "NIFTY26W25050CE": 140.0,
        "BANKNIFTY26D60100CE": 600.0,
    }
    candles_by_tok = {
        "90001": _s4_base_breakout_candles(direction="CE", base_half_range=15.0, breakout_close=25030.0, center=25000.0),
        "90002": _s4_base_breakout_candles(direction="CE", base_half_range=40.0, breakout_close=60120.0, center=60000.0),
    }

    cfg = dict(base_cfg)
    cfg["defaults"] = {
        **base_cfg["defaults"],
        "total_capital_limit": 150000.0,  # Tight pool so BANKNIFTY 6L (108k) auto-fits after NIFTY 6L (54.6k)
        "multi_lot_trailing": {
            "leg_1": {"book_profit_pct": 20.0, "runner_sl_multiplier": 1.10},
            "leg_2": {"book_profit_pct": 40.0, "runner_sl_multiplier": 1.20},
            "leg_3": {"book_profit_pct": 60.0},
        },
    }
    cfg["strategy_4_afternoon_ratio"] = {
        "enabled": True,
        "underlyings": ["NIFTY", "BANKNIFTY", "SENSEX"],
        "regime_symbol": "NIFTY",
        "entry_start_time": "00:00",
        "entry_cutoff_time": "23:59",
        "exit_time": "23:59",
        "strike_mode": "ATM",
        "lots": 6,
        "autofit_lots_to_budget": True,
        "max_open_positions": 2,
        "max_entries_per_day": 1,
        "max_total_entries_per_day": 2,
        "max_base_range_pct": 0.35,
        "min_bars_in_30m": 4,
        "skip_0dte": False,
        "target_option_points": 0.0,
        "multi_lot_trailing_enabled": True,
        "profit_target_pct": 60.0,
        "bypass_ema_after_l1": True,
        "exit_after_30m_ema_mode": "H14_OR_L14",
        "sl_mode": "ENTRY_BASE",
    }

    fk = FakeMConnect(prices, candles_by_token=candles_by_tok)
    mgr = LaxmiStrategyManager(fk, cfg, instrument_csv=csv_path, state_file=str(tmp_path / "s4_6lot.json"))
    ok, _ = mgr.run_strategy_4_scan(force=True)
    assert ok is True
    assert set(mgr.positions.keys()) == {"S4:NIFTY", "S4:BANKNIFTY"}
    p_nf = mgr.positions["S4:NIFTY"]
    p_bn = mgr.positions["S4:BANKNIFTY"]
    assert p_nf["lots"] == 6 and p_nf["main_leg"]["qty"] == 390  # 6 * 65
    # Free after NIFTY (~54.9k): ~95.1k -> BANKNIFTY auto-fits from 6L (108k) to 5L (150 * 600 = 90k <= 95.1k)
    assert p_bn["lots"] == 5 and p_bn["main_leg"]["qty"] == 150
    assert mgr._current_deployed_capital() <= 150000.0

    # Test 6L single final exit at +62%: L1 (+20%) books 65, L2 (+40%) books 65, then L3 (+60%, sl_mult=None) exits ALL 260 in ONE call!
    nf_epx = p_nf["main_leg"]["entry_price"]
    orders.clear()
    fk.prices["NIFTY26W25050CE"] = round(nf_epx * 1.65, 2)
    unreal, _ = mgr._compute_position_mtm(p_nf)
    mgr._monitor_strategy_4(p_nf, "13:00", unreal)
    assert "S4:NIFTY" not in mgr.positions
    sell_qtys = [q for sym, side, q, _ in orders if sym == "NIFTY26W25050CE" and side == "SELL"]
    assert sell_qtys == [65, 65, 260]


def test_chartink_market_hours_snapshot_cache(tmp_path):
    from chartink_client import ChartinkClient, IST
    from datetime import datetime

    snap_dir = tmp_path / "snaps"
    client = ChartinkClient(
        ci_session="dummy_cookie",
        cache_file=str(tmp_path / "session.json"),
        snapshot_cache_enabled=True,
        snapshot_cache_dir=str(snap_dir),
        snapshot_cache_start_time="09:15",
        snapshot_cache_end_time="15:30",
    )
    sample_rows = [{"nsecode": "HAL", "close": 4200}, {"nsecode": "ABB", "close": 7400}]

    # Outside market hours -> skipped
    early = datetime(2026, 12, 18, 9, 10, tzinfo=IST)
    late = datetime(2026, 12, 18, 15, 35, tzinfo=IST)
    assert client.record_scan_snapshot("https://chartink.com/screener/oi-10052048", sample_rows, now=early) is False
    assert client.record_scan_snapshot("https://chartink.com/screener/oi-10052048", sample_rows, now=late) is False

    # Inside market hours -> persisted
    live_t = datetime(2026, 12, 18, 10, 15, tzinfo=IST)
    assert client.record_scan_snapshot("https://chartink.com/screener/oi-10052048", sample_rows, now=live_t) is True
    loaded = client.get_cached_snapshots("2026-12-18", url="https://chartink.com/screener/oi-10052048")
    assert len(loaded) == 1
    assert loaded[0]["symbols"] == ["HAL", "ABB"]


def test_s4_exclusive_nifty_sensex_and_25pct_loss_cap(base_cfg, tmp_path, monkeypatch):
    import laxmi_strategy_engine as eng

    monkeypatch.setattr(eng, "place_strategy_order", lambda **kw: (True, f"OID_{kw['tradingsymbol']}", float(kw["price"]), "OK"))
    csv_path = _make_s4_csv(tmp_path, nf_days=4, bn_days=15)

    # All 3 indices break out simultaneously -> exclusive_groups [["NIFTY", "SENSEX"]] picks NIFTY + BANKNIFTY, skipping SENSEX
    prices = {
        "NIFTY26DECFUT": 25030.0,
        "BANKNIFTY26DECFUT": 60080.0,
        "SENSEX26DECFUT": 84120.0,
        "NIFTY26W25050CE": 140.0,
        "BANKNIFTY26D60100CE": 400.0,
        "SENSEX26W84100CE": 500.0,
    }
    candles_by_tok = {
        "90001": _s4_base_breakout_candles(direction="CE", base_half_range=15.0, breakout_close=25030.0, center=25000.0),
        "90002": _s4_base_breakout_candles(direction="CE", base_half_range=40.0, breakout_close=60120.0, center=60000.0),
        "90004": _s4_base_breakout_candles(direction="CE", base_half_range=50.0, breakout_close=84160.0, center=84000.0),
    }
    cfg = dict(base_cfg)
    cfg["defaults"] = {
        **base_cfg["defaults"],
        "total_capital_limit": 100000.0,
        "max_capital_loss_pct": 25.0,
        "max_losses_per_day": 5,
    }
    cfg["strategy_1_auto_call"]["enabled"] = False
    cfg["strategy_4_afternoon_ratio"] = {
        "enabled": True,
        "underlyings": ["NIFTY", "BANKNIFTY", "SENSEX"],
        "exclusive_groups": [["NIFTY", "SENSEX"]],
        "regime_symbol": "NIFTY",
        "entry_start_time": "00:00",
        "entry_cutoff_time": "23:59",
        "exit_time": "23:59",
        "strike_mode": "ATM",
        "lots": 6,  # Must be capped to max_lots_per_position=4
        "max_lots_per_position": 4,
        "max_total_capital_budget": 100000.0,
        "autofit_lots_to_budget": True,
        "max_open_positions": 2,
        "max_entries_per_day": 1,
        "max_total_entries_per_day": 2,
        "max_base_range_pct": 0.35,
        "min_bars_in_30m": 4,
        "max_loss_pct": 25.0,
        "sl_mode": "ROLLING_30M",
    }

    fk = FakeMConnect(prices, candles_by_token=candles_by_tok)
    mgr = LaxmiStrategyManager(fk, cfg, instrument_csv=csv_path, state_file=str(tmp_path / "s4_excl.json"))
    ok, _ = mgr.run_strategy_4_scan(force=True)
    assert ok is True
    assert set(mgr.positions.keys()) == {"S4:NIFTY", "S4:BANKNIFTY"}
    assert mgr.positions["S4:NIFTY"]["lots"] <= 4
    assert mgr.positions["S4:BANKNIFTY"]["lots"] <= 4
    assert mgr._current_deployed_capital() <= 100000.0

    # Check SENSEX is blocked by exclusive_groups even if BANKNIFTY has not entered (e.g., only NIFTY entered)
    cfg_single = dict(cfg)
    candles_nf_sx_only = {
        **candles_by_tok,
        "90002": _s4_base_breakout_candles(direction="CE", base_half_range=40.0, breakout_close=60000.0, center=60000.0),
    }
    fk_excl = FakeMConnect(prices, candles_by_token=candles_nf_sx_only)
    mgr_excl = LaxmiStrategyManager(fk_excl, cfg_single, instrument_csv=csv_path, state_file=str(tmp_path / "s4_excl_only.json"))
    ok_e, _ = mgr_excl.run_strategy_4_scan(force=True)
    assert ok_e is True
    assert set(mgr_excl.positions.keys()) == {"S4:NIFTY"}
    mgr_excl.exit_position("S4:NIFTY", reason="TEST_CLOSE")
    ok_sx, msg_sx = mgr_excl.run_strategy_4_scan(force=True)
    assert ok_sx is False and "exclusive group conflict" in msg_sx

    # Test -25% daily circuit breaker against total_capital_limit (Rs. -25,000 on Rs. 1,00,000)
    mgr.daily_realized_pnl = -16000.0
    bn_leg = mgr.positions["S4:BANKNIFTY"]["main_leg"]
    bn_qty = int(bn_leg["qty"])
    fk.prices["BANKNIFTY26D60100CE"] = round(float(bn_leg["entry_price"]) - (9500.0 / bn_qty), 2)
    mgr.evaluate_once()
    assert mgr.shutdown_triggered is True
    assert len(mgr.positions) == 0


def test_s1_session_square_off_before_s4(sample_csv, base_cfg, tmp_path, monkeypatch):
    import laxmi_strategy_engine as eng
    from datetime import datetime

    prices = {"ABB-EQ": 7405.0, "ABB26DECFUT": 7430.0, "ABB26DEC7400CE": 150.0}
    mc = FakeMConnect(prices)
    cfg = dict(base_cfg)
    cfg["defaults"] = {**base_cfg["defaults"], "total_capital_limit": 100000.0, "max_capital_loss_pct": 25.0, "max_losses_per_day": 5}
    cfg["strategy_1_auto_call"] = {
        **base_cfg["strategy_1_auto_call"],
        "session_square_off_time": "12:14",
        "max_total_capital_budget": 100000.0,
    }
    cfg["strategy_4_afternoon_ratio"] = {"enabled": False}
    mgr = LaxmiStrategyManager(mc, cfg, instrument_csv=sample_csv, state_file=str(tmp_path / "s1_sess.json"))
    fut = mgr.catalog.get_current_month_future("ABB")
    ok, _ = mgr._enter_strategy_1_option("ABB", fut, opt_type="CE")
    assert ok and "S1:ABB" in mgr.positions

    class FakeDT(datetime):
        @classmethod
        def now(cls, tz=None):
            return datetime(2026, 12, 18, 12, 14, tzinfo=tz)

    monkeypatch.setattr(eng, "datetime", FakeDT)
    mgr.evaluate_once()
    assert "S1:ABB" not in mgr.positions
    assert mgr._current_deployed_capital() == 0.0


def test_natural_s1_release_lets_s4_scale_up_to_4_lots(base_cfg, tmp_path, monkeypatch):
    import laxmi_strategy_engine as eng

    monkeypatch.setattr(eng, "place_strategy_order", lambda **kw: (True, f"OID_{kw['tradingsymbol']}", float(kw["price"]), "OK"))
    csv_path = _make_s4_csv(tmp_path, nf_days=4, bn_days=15)
    # Add ABB equity/future/CE to the S4 CSV using a dynamic future expiry
    abb_exp = (datetime.now(tz=IST).date() + timedelta(days=15)).strftime("%Y-%m-%d")
    with open(csv_path, "a", encoding="utf-8") as f:
        f.write(
            f"\n80001,80001,ABB,ABB-EQ,,{abb_exp},0,0.05,1,EQ,NSE,NSE"
            f"\n80002,80002,ABB26DECFUT,ABB,,{abb_exp},0,0.05,125,XX,NFO,NFO"
            f"\n80003,80003,ABB26DEC7400CE,ABB,,{abb_exp},7400,0.05,125,CE,NFO,NFO"
        )

    prices = {
        "ABB-EQ": 7405.0,
        "ABB26DECFUT": 7430.0,
        "ABB26DEC7400CE": 150.0,  # 1L = 18,750; 3L = 56,250 -> leaves 43,750 out of 1,00,000
        "NIFTY26DECFUT": 25030.0,
        "BANKNIFTY26DECFUT": 60080.0,
        "NIFTY26W25050CE": 160.0,  # 1L = 10,400; with 43,750 free -> max autofit = 4L (41,600)
        "BANKNIFTY26D60100CE": 500.0,  # 1L = 15,000; only 2,150 free while S1 open -> skipped; after S1 exits -> 58,400 free -> 3L (45,000)
    }
    candles_by_tok = {
        "90001": _s4_base_breakout_candles(direction="CE", base_half_range=15.0, breakout_close=25030.0, center=25000.0),
        "90002": _s4_base_breakout_candles(direction="CE", base_half_range=40.0, breakout_close=60120.0, center=60000.0),
    }
    cfg = dict(base_cfg)
    cfg["defaults"] = {**base_cfg["defaults"], "total_capital_limit": 100000.0, "max_lots_per_position": 4}
    cfg["strategy_1_auto_call"] = {
        **base_cfg["strategy_1_auto_call"],
        "lots_per_position": 3,
        "max_lots_per_position": 4,
        "max_total_capital_budget": 100000.0,
        "session_square_off_time": "",
    }
    cfg["strategy_4_afternoon_ratio"] = {
        "enabled": True,
        "underlyings": ["NIFTY", "BANKNIFTY", "SENSEX"],
        "exclusive_groups": [["NIFTY", "SENSEX"]],
        "regime_symbol": "NIFTY",
        "entry_start_time": "00:00",
        "entry_cutoff_time": "23:59",
        "exit_time": "23:59",
        "strike_mode": "ATM",
        "lots": 4,
        "max_lots_per_position": 4,
        "max_total_capital_budget": 100000.0,
        "autofit_lots_to_budget": True,
        "max_open_positions": 2,
        "max_entries_per_day": 1,
        "max_total_entries_per_day": 2,
        "max_base_range_pct": 0.35,
        "min_bars_in_30m": 4,
    }
    fk = FakeMConnect(prices, candles_by_token=candles_by_tok)
    mgr = LaxmiStrategyManager(fk, cfg, instrument_csv=csv_path, state_file=str(tmp_path / "nat_rel.json"))

    fut = mgr.catalog.get_current_month_future("ABB")
    ok_s1, _ = mgr._enter_strategy_1_option("ABB", fut, opt_type="CE")
    assert ok_s1 and mgr.positions["S1:ABB"]["lots"] == 3

    # After 12:15 while S1 is still naturally open: NIFTY fits max 4L from remaining capital; BANKNIFTY waits
    ok_s4_1, _ = mgr.run_strategy_4_scan(force=True)
    assert ok_s4_1 is True
    assert mgr.positions["S4:NIFTY"]["lots"] == 4
    assert "S4:BANKNIFTY" not in mgr.positions

    # Natural S1 exit releases Rs. 56,250 -> BANKNIFTY enters with max affordable 3L (45,000 <= 58,400)
    mgr.exit_position("S1:ABB", reason="TRAIL_OR_EMA_EXIT")
    ok_s4_2, _ = mgr.run_strategy_4_scan(force=True)
    assert ok_s4_2 is True
    assert mgr.positions["S4:BANKNIFTY"]["lots"] == 3
    assert mgr._current_deployed_capital() <= 100000.0


def test_strategy_1_excludes_index_symbols_before_top_n(base_cfg, tmp_path, monkeypatch):
    import laxmi_strategy_engine as eng

    csv_path = _make_s4_csv(tmp_path, nf_days=4, bn_days=15)
    abb_exp = (datetime.now(tz=IST).date() + timedelta(days=15)).strftime("%Y-%m-%d")
    with open(csv_path, "a", encoding="utf-8") as f:
        f.write(
            f"\n80001,80001,ABB,ABB-EQ,,{abb_exp},0,0.05,1,EQ,NSE,NSE"
            f"\n80002,80002,ABB26DECFUT,ABB,,{abb_exp},0,0.05,125,XX,NFO,NFO"
            f"\n80003,80003,ABB26DEC7400CE,ABB,,{abb_exp},7400,0.05,125,CE,NFO,NFO"
        )

    prices = {
        "NIFTY26DECFUT": 25030.0,
        "BANKNIFTY26DECFUT": 60080.0,
        "NIFTY26W25050CE": 160.0,
        "BANKNIFTY26D60100CE": 400.0,
        "ABB-EQ": 7405.0,
        "ABB26DECFUT": 7430.0,
        "ABB26DEC7400CE": 150.0,
    }
    cfg = dict(base_cfg)
    cfg["defaults"] = {**base_cfg["defaults"], "scanner": {"call_links": ["https://chartink.com/screener/oi-10052048"]}}
    cfg["strategy_1_auto_call"] = {
        **base_cfg["strategy_1_auto_call"],
        "look_top_n": 2,
        "exclude_symbols": ["NIFTY", "BANKNIFTY", "FINNIFTY", "MIDCPNIFTY", "NIFTYNXT50", "SENSEX"],
        "nifty_regime_filter_enabled": False,
        "max_open_positions": 2,
        "lots_per_position": 1,
    }
    cfg["strategy_4_afternoon_ratio"] = {"enabled": False}

    fk = FakeMConnect(prices)
    mgr = LaxmiStrategyManager(fk, cfg, instrument_csv=csv_path, state_file=str(tmp_path / "s1_excl_idx.json"))
    # Mock Chartink returning BANKNIFTY (#1), NIFTY (#2), ABB (#3): with look_top_n=2, filtering indices BEFORE slicing promotes ABB!
    monkeypatch.setattr(
        mgr.chartink,
        "fetch_screener_candidates",
        lambda url: [{"nsecode": "BANKNIFTY"}, {"nsecode": "NIFTY"}, {"nsecode": "ABB"}],
    )

    ok, msg = mgr.run_strategy_1_scan(force=True)
    assert ok is True and "ABB" in msg
    assert set(mgr.positions.keys()) == {"S1:ABB"}
    assert "BANKNIFTY" not in mgr.s1_last_scan_candidates
    assert "NIFTY" not in mgr.s1_last_scan_candidates

    # Direct entry call on an excluded index symbol must also be rejected
    nf_fut = mgr.catalog.get_current_month_future("NIFTY")
    ok_nf, msg_nf = mgr._enter_strategy_1_option("NIFTY", nf_fut, opt_type="CE")
    assert ok_nf is False and "excluded from Strategy 1" in msg_nf


def test_strategy4_no_30m_sl_when_sl_mode_none(base_cfg, tmp_path, monkeypatch):
    import laxmi_strategy_engine as eng

    monkeypatch.setattr(eng, "place_strategy_order", lambda **kw: (True, f"OID_{kw['tradingsymbol']}", float(kw["price"]), "OK"))
    csv_path = _make_s4_csv(tmp_path, nf_days=4, bn_days=15)
    prices = {"NIFTY26DECFUT": 25030.0, "NIFTY26W25050CE": 140.0}
    cfg = dict(base_cfg)
    cfg["strategy_4_afternoon_ratio"] = {
        "enabled": True,
        "underlyings": ["NIFTY"],
        "entry_start_time": "00:00",
        "entry_cutoff_time": "23:59",
        "exit_time": "23:59",
        "strike_mode": "ATM",
        "lots": 2,
        "max_base_range_pct": 0.35,
        "min_bars_in_30m": 4,
        "max_loss_pct": 25.0,
        "sl_mode": "NONE",
    }
    fk = FakeMConnect(dict(prices), candles=_s4_base_breakout_candles(direction="CE", base_half_range=15.0, breakout_close=25025.0))
    mgr = LaxmiStrategyManager(fk, cfg, instrument_csv=csv_path, state_file=str(tmp_path / "s4_nosl30m.json"))
    ok, _ = mgr.run_strategy_4_scan(force=True)
    assert ok and "S4:NIFTY" in mgr.positions
    assert mgr.positions["S4:NIFTY"]["s4_sl_nifty_level"] is None

    # Even when 5m close drops below prev 30m Low (24985), sl_mode="NONE" must NOT exit via SL_30M
    fk.candles = _s4_base_breakout_candles(direction="CE", base_half_range=15.0, breakout_close=25025.0, post_closes=[24980.0])
    mgr._monitor_strategy_4(mgr.positions["S4:NIFTY"], "12:55", -1000.0)
    assert "S4:NIFTY" in mgr.positions


def test_profit_lock_breakeven_peak_keep_and_s4_underwater_ema_exit(base_cfg, tmp_path, monkeypatch):
    import laxmi_strategy_engine as eng

    monkeypatch.setattr(eng, "place_strategy_order", lambda **kw: (True, f"OID_{kw['tradingsymbol']}", float(kw["price"]), "OK"))
    csv_path = _make_s4_csv(tmp_path, nf_days=4, bn_days=15)
    prices = {"NIFTY26DECFUT": 25030.0, "NIFTY26W25050CE": 100.0}
    cfg = dict(base_cfg)
    cfg["defaults"] = {
        **base_cfg["defaults"],
        "profit_lock": {
            "enabled": True,
            "breakeven_trigger_pct": 12.0,
            "breakeven_sl_multiplier": 1.02,
            "peak_trail_trigger_pct": 15.0,
            "peak_trail_keep_frac": 0.55,
        },
    }
    cfg["strategy_4_afternoon_ratio"] = {
        "enabled": True,
        "underlyings": ["NIFTY"],
        "entry_start_time": "00:00",
        "entry_cutoff_time": "23:59",
        "exit_time": "23:59",
        "strike_mode": "ATM",
        "lots": 2,
        "max_base_range_pct": 0.35,
        "min_bars_in_30m": 4,
        "multi_lot_trailing_enabled": True,
        "profit_target_pct": 60.0,
        "bypass_ema_after_l1": True,
        "ema_immediate_if_underwater": True,
        "exit_after_30m_ema_mode": "H14_OR_L14",
        "sl_mode": "NONE",
    }

    # 1. BE +12% -> 1.02x and Peak +18% -> 55% keep trail (100 * (1 + 18*0.55/100) = 109.90)
    fk1 = FakeMConnect(dict(prices), candles=_s4_base_breakout_candles(direction="CE", base_half_range=15.0, breakout_close=25030.0))
    mgr1 = LaxmiStrategyManager(fk1, cfg, instrument_csv=csv_path, state_file=str(tmp_path / "pl1.json"))
    ok1, _ = mgr1.run_strategy_4_scan(force=True)
    assert ok1
    epx = mgr1.positions["S4:NIFTY"]["main_leg"]["entry_price"]

    fk1.prices["NIFTY26W25050CE"] = round(epx * 1.12, 2)
    unr, _ = mgr1._compute_position_mtm(mgr1.positions["S4:NIFTY"])
    mgr1._monitor_strategy_4(mgr1.positions["S4:NIFTY"], "12:30", unr)
    assert mgr1.positions["S4:NIFTY"]["runner_sl_price"] == round(epx * 1.02, 2)

    fk1.prices["NIFTY26W25050CE"] = round(epx * 1.18, 2)
    unr, _ = mgr1._compute_position_mtm(mgr1.positions["S4:NIFTY"])
    mgr1._monitor_strategy_4(mgr1.positions["S4:NIFTY"], "12:35", unr)
    expected_sl = round(epx * (1.0 + (18.0 * 0.55) / 100.0), 2)
    assert mgr1.positions["S4:NIFTY"]["runner_sl_price"] == expected_sl

    # Drop below locked SL -> closes via PROFIT_LOCK_SL cleanly in green!
    fk1.prices["NIFTY26W25050CE"] = round(expected_sl - 0.5, 2)
    unr, _ = mgr1._compute_position_mtm(mgr1.positions["S4:NIFTY"])
    mgr1._monitor_strategy_4(mgr1.positions["S4:NIFTY"], "12:40", unr)
    assert "S4:NIFTY" not in mgr1.positions
    assert mgr1.daily_realized_pnl > 0.0

    # 2. Immediate underwater EMA exit (<30m held, option red) closes failing breakout without waiting 30m!
    fk2 = FakeMConnect(dict(prices), candles=_s4_base_breakout_candles(direction="CE", base_half_range=15.0, breakout_close=25060.0))
    mgr2 = LaxmiStrategyManager(fk2, cfg, instrument_csv=csv_path, state_file=str(tmp_path / "pl2.json"))
    ok2, _ = mgr2.run_strategy_4_scan(force=True)
    assert ok2
    epx2 = mgr2.positions["S4:NIFTY"]["main_leg"]["entry_price"]
    mgr2.positions["S4:NIFTY"]["entry_ts"] = time.time() - (10 * 60)  # Only 10m held (< 30m)
    fk2.prices["NIFTY26W25050CE"] = round(epx2 * 0.92, 2)  # Underwater (-8%)
    fk2.candles = _s4_base_breakout_candles(direction="CE", base_half_range=15.0, breakout_close=25060.0, post_closes=[25080.0, 25040.0, 24995.0])
    unr2, _ = mgr2._compute_position_mtm(mgr2.positions["S4:NIFTY"])
    mgr2._monitor_strategy_4(mgr2.positions["S4:NIFTY"], "12:40", unr2)
    assert "S4:NIFTY" not in mgr2.positions


def test_strategy1_sorts_chartink_by_pct_change_before_top3(base_cfg, tmp_path, monkeypatch):
    import laxmi_strategy_engine as eng
    from chartink_client import sort_candidates_by_pct_change

    # Direct helper check: missing per_chg keeps relative order after numeric rows; strings/negatives handled cleanly
    sample = [
        {"nsecode": "NO_PCT_1"},
        {"nsecode": "LOW", "per_chg": -0.06},
        {"nsecode": "TOP", "per_chg": "4.07%"},
        {"nsecode": "MID", "per_chg": 2.1},
        {"nsecode": "NO_PCT_2", "per_chg": None},
    ]
    assert [r["nsecode"] for r in sort_candidates_by_pct_change(sample, opt_type="CE")] == [
        "TOP", "MID", "LOW", "NO_PCT_1", "NO_PCT_2"
    ]
    assert [r["nsecode"] for r in sort_candidates_by_pct_change(sample, opt_type="PE")] == [
        "LOW", "MID", "TOP", "NO_PCT_1", "NO_PCT_2"
    ]

    monkeypatch.setattr(eng, "place_strategy_order", lambda **kw: (True, f"OID_{kw['tradingsymbol']}", float(kw["price"]), "OK"))
    exp = (datetime.now(tz=IST).date() + timedelta(days=20)).strftime("%Y-%m-%d")
    csv_path = str(tmp_path / "pct_sort.csv")
    rows = [
        "instrument_token,exchange_token,tradingsymbol,name,last_price,expiry,strike,tick_size,lot_size,instrument_type,segment,exchange",
        "10,10,POWERINDIA-EQ,POWERINDIA,, , ,0.05,1,EQ,NSE,NSE",
        f"101,101,POWERINDIA26DECFUT,POWERINDIA,,{exp},0,0.05,25,XX,NFO,NFO",
        f"102,102,POWERINDIA26DEC32000CE,POWERINDIA,,{exp},32000,0.05,25,CE,NFO,NFO",
        "20,20,ABB-EQ,ABB,, , ,0.05,1,EQ,NSE,NSE",
        f"201,201,ABB26DECFUT,ABB,,{exp},0,0.05,125,XX,NFO,NFO",
        f"202,202,ABB26DEC7400CE,ABB,,{exp},7400,0.05,125,CE,NFO,NFO",
        "30,30,HAL-EQ,HAL,, , ,0.05,1,EQ,NSE,NSE",
        f"301,301,HAL26DECFUT,HAL,,{exp},0,0.05,150,XX,NFO,NFO",
        f"302,302,HAL26DEC5500CE,HAL,,{exp},5500,0.05,150,CE,NFO,NFO",
        "40,40,SBIN-EQ,SBIN,, , ,0.05,1,EQ,NSE,NSE",
        f"401,401,SBIN26DECFUT,SBIN,,{exp},0,0.05,750,XX,NFO,NFO",
        f"402,402,SBIN26DEC1100CE,SBIN,,{exp},1100,0.05,750,CE,NFO,NFO",
        "50,50,AMBER-EQ,AMBER,, , ,0.05,1,EQ,NSE,NSE",
        f"501,501,AMBER26DECFUT,AMBER,,{exp},0,0.05,100,XX,NFO,NFO",
        f"502,502,AMBER26DEC6500PE,AMBER,,{exp},6500,0.05,100,PE,NFO,NFO",
        "60,60,AXISBANK-EQ,AXISBANK,, , ,0.05,1,EQ,NSE,NSE",
        f"601,601,AXISBANK26DECFUT,AXISBANK,,{exp},0,0.05,625,XX,NFO,NFO",
        f"602,602,AXISBANK26DEC1400PE,AXISBANK,,{exp},1400,0.05,625,PE,NFO,NFO",
        "70,70,BDL-EQ,BDL,, , ,0.05,1,EQ,NSE,NSE",
        f"701,701,BDL26DECFUT,BDL,,{exp},0,0.05,350,XX,NFO,NFO",
        f"702,702,BDL26DEC1100PE,BDL,,{exp},1100,0.05,350,PE,NFO,NFO",
        "80,80,PNBHOUSING-EQ,PNBHOUSING,, , ,0.05,1,EQ,NSE,NSE",
        f"801,801,PNBHOUSING26DECFUT,PNBHOUSING,,{exp},0,0.05,650,XX,NFO,NFO",
        f"802,802,PNBHOUSING26DEC1100PE,PNBHOUSING,,{exp},1100,0.05,650,PE,NFO,NFO",
    ]
    open(csv_path, "w", encoding="utf-8").write("\n".join(rows))

    prices = {
        "POWERINDIA-EQ": 32000.0, "POWERINDIA26DECFUT": 32050.0, "POWERINDIA26DEC32000CE": 120.0,
        "ABB-EQ": 7400.0, "ABB26DECFUT": 7420.0, "ABB26DEC7400CE": 100.0,
        "HAL-EQ": 5500.0, "HAL26DECFUT": 5510.0, "HAL26DEC5500CE": 90.0,
        "SBIN-EQ": 1100.0, "SBIN26DECFUT": 1105.0, "SBIN26DEC1100CE": 20.0,
        "AMBER-EQ": 6500.0, "AMBER26DECFUT": 6510.0, "AMBER26DEC6500PE": 110.0,
        "AXISBANK-EQ": 1400.0, "AXISBANK26DECFUT": 1402.0, "AXISBANK26DEC1400PE": 25.0,
        "BDL-EQ": 1100.0, "BDL26DECFUT": 1102.0, "BDL26DEC1100PE": 30.0,
        "PNBHOUSING-EQ": 1100.0, "PNBHOUSING26DECFUT": 1101.0, "PNBHOUSING26DEC1100PE": 20.0,
    }
    cfg_ce = dict(base_cfg)
    cfg_ce["defaults"] = {
        **base_cfg["defaults"],
        "scanner": {
            "pick_fresh_top_n": 3,
            "sort_by_pct_change": True,
            "call_links": ["https://chartink.com/screener/oi-10052048"],
            "put_links": ["https://chartink.com/screener/adx-1234568202"],
        },
    }
    cfg_ce["strategy_1_auto_call"] = {
        **base_cfg["strategy_1_auto_call"],
        "look_top_n": 3,
        "sort_by_pct_change": True,
        "exclude_symbols": ["NIFTY", "BANKNIFTY", "FINNIFTY", "MIDCPNIFTY", "NIFTYNXT50", "SENSEX"],
        "nifty_regime_filter_enabled": False,
        "initial_option_type": "CE",
        "max_open_positions": 2,
        "lots_per_position": 1,
        "max_capital_per_lot": 50000.0,
    }
    cfg_ce["strategy_4_afternoon_ratio"] = {"enabled": False}

    # 1. CE: Chartink returns close-desc rows [BANKNIFTY +0.52, POWERINDIA -0.06, ABB +2.10, HAL +3.50, SBIN +4.07]
    # Expected Top 3 after excluding indices & sorting CE %Chg desc: SBIN (+4.07), HAL (+3.50), ABB (+2.10)
    mgr_ce = LaxmiStrategyManager(FakeMConnect(prices), cfg_ce, instrument_csv=csv_path, state_file=str(tmp_path / "ce_sort.json"))
    monkeypatch.setattr(
        mgr_ce.chartink,
        "fetch_screener_candidates",
        lambda url: [
            {"nsecode": "BANKNIFTY", "per_chg": 0.52, "close": 63909.6},
            {"nsecode": "POWERINDIA", "per_chg": -0.06, "close": 32000.0},
            {"nsecode": "ABB", "per_chg": 2.10, "close": 7400.0},
            {"nsecode": "HAL", "per_chg": 3.50, "close": 5500.0},
            {"nsecode": "SBIN", "per_chg": 4.07, "close": 1100.0},
        ],
    )
    ok_ce, _ = mgr_ce.run_strategy_1_scan(force=True)
    assert ok_ce is True
    assert mgr_ce.s1_last_scan_candidates[:4] == ["SBIN", "HAL", "ABB", "POWERINDIA"]
    assert set(mgr_ce.positions.keys()) == {"S1:SBIN", "S1:HAL"}

    # 2. PE: Chartink returns close-desc rows [AMBER -0.20, AXISBANK -1.70, BDL -1.99, PNBHOUSING -2.20]
    # Expected Top 3 after sorting PE %Chg asc (deepest drop first): PNBHOUSING (-2.20), BDL (-1.99), AXISBANK (-1.70)
    cfg_pe = dict(cfg_ce)
    cfg_pe["strategy_1_auto_call"] = {**cfg_ce["strategy_1_auto_call"], "initial_option_type": "PE"}
    mgr_pe = LaxmiStrategyManager(FakeMConnect(prices), cfg_pe, instrument_csv=csv_path, state_file=str(tmp_path / "pe_sort.json"))
    monkeypatch.setattr(
        mgr_pe.chartink,
        "fetch_screener_candidates",
        lambda url: [
            {"nsecode": "AMBER", "per_chg": -0.20, "close": 6515.0},
            {"nsecode": "AXISBANK", "per_chg": -1.70, "close": 1405.4},
            {"nsecode": "BDL", "per_chg": -1.99, "close": 1114.4},
            {"nsecode": "PNBHOUSING", "per_chg": -2.20, "close": 1105.0},
        ],
    )
    ok_pe, _ = mgr_pe.run_strategy_1_scan(force=True)
    assert ok_pe is True
    assert mgr_pe.s1_last_scan_candidates == ["PNBHOUSING", "BDL", "AXISBANK", "AMBER"]
    assert set(mgr_pe.positions.keys()) == {"S1:PNBHOUSING", "S1:BDL"}


def test_s1_both_sides_smart_regime_ce_only_mirror_hedge_13pct_and_autofit(base_cfg, tmp_path, monkeypatch):
    """
    Verify:
      1. Both-Sides S1 Alpha: CE gated by NIFTY bullish regime, PE allowed even when NIFTY is bullish/neutral.
      2. Autofit lots in available capital (downscales 3L -> 2L cleanly within remaining budget).
      3. Mirror OTM-1 hedge activates on 13% loss for ANY side (PE for CE, CE for PE) and updates capital_deployed.
    """
    import laxmi_strategy_engine as eng

    monkeypatch.setattr(eng, "place_strategy_order", lambda **kw: (True, f"OID_{kw['tradingsymbol']}", float(kw["price"]), "OK"))
    exp = (datetime.now(tz=IST).date() + timedelta(days=20)).strftime("%Y-%m-%d")
    csv_path = str(tmp_path / "both_alpha.csv")
    rows = [
        "instrument_token,exchange_token,tradingsymbol,name,last_price,expiry,strike,tick_size,lot_size,instrument_type,segment,exchange",
        "100,100,NIFTY 50,NIFTY,, , ,0.05,1,EQ,NSE,NSE",
        f"90001,90001,NIFTY26DECFUT,NIFTY,,{exp},0,0.05,65,XX,NFO,NFO",
        "10,10,HAL-EQ,HAL,, , ,0.05,1,EQ,NSE,NSE",
        f"101,101,HAL26DECFUT,HAL,,{exp},0,0.05,150,XX,NFO,NFO",
        f"102,102,HAL26DEC5500CE,HAL,,{exp},5500,0.05,150,CE,NFO,NFO",
        f"103,103,HAL26DEC5400PE,HAL,,{exp},5400,0.05,150,PE,NFO,NFO",
        "20,20,BDL-EQ,BDL,, , ,0.05,1,EQ,NSE,NSE",
        f"201,201,BDL26DECFUT,BDL,,{exp},0,0.05,100,XX,NFO,NFO",
        f"202,202,BDL26DEC1100PE,BDL,,{exp},1100,0.05,100,PE,NFO,NFO",
        f"203,203,BDL26DEC1200CE,BDL,,{exp},1200,0.05,100,CE,NFO,NFO",
    ]
    open(csv_path, "w", encoding="utf-8").write("\n".join(rows))

    # Build rising candles (EMA5 > EMA25 -> NIFTY bullish) and bearish candles (EMA5 < EMA25 -> NIFTY bearish)
    bull_candles = [[f"2026-12-18T09:{15 + i}:00+05:30", 100 + i, 102 + i, 99 + i, 101 + i, 1000] for i in range(40)]
    bear_candles = [[f"2026-12-18T09:{15 + i}:00+05:30", 150 - i, 151 - i, 148 - i, 149 - i, 1000] for i in range(40)]

    prices = {
        "NIFTY26DECFUT": 25000.0,
        "HAL-EQ": 5500.0, "HAL26DECFUT": 5510.0, "HAL26DEC5500CE": 100.0, "HAL26DEC5400PE": 40.0,
        "BDL-EQ": 1100.0, "BDL26DECFUT": 1102.0, "BDL26DEC1100PE": 100.0, "BDL26DEC1200CE": 35.0,
    }
    cfg = dict(base_cfg)
    cfg["defaults"] = {
        **base_cfg["defaults"],
        "total_capital_limit": 66000.0,  # HAL 3L = 45,000; leaves 21,000 -> autofits BDL (unit=10,000) to 2L!
        "scanner": {
            "pick_fresh_top_n": 3,
            "sort_by_pct_change": True,
            "call_links": ["https://chartink.com/call"],
            "put_links": ["https://chartink.com/put"],
        },
    }
    cfg["strategy_1_auto_call"] = {
        **base_cfg["strategy_1_auto_call"],
        "both_sides_enabled": True,
        "nifty_regime_filter_enabled": True,
        "ce_require_nifty_regime": True,
        "pe_require_nifty_regime": False,
        "look_top_n": 3,
        "lots_per_position": 3,
        "max_lots_per_position": 3,
        "max_open_positions": 4,
        "ce_max_open_positions": 2,
        "pe_max_open_positions": 2,
        "max_capital_per_lot": 25000.0,
        "max_total_capital_budget": 66000.0,
        "autofit_lots_to_budget": True,
        "hedge_enabled": True,
        "hedge_trigger_drop_pct": 10.0,
        "hedge_option_type": "MIRROR",
        "hedge_otm_depth": 1,
        "rotation_enabled": False,
        "exit_on_first_rotation": False,
    }
    cfg["strategy_4_afternoon_ratio"] = {"enabled": False}

    # 1. Bullish NIFTY -> Both HAL (CE, 3L) AND BDL (PE, autofitted 3L -> 2L to fit 21,000 free!) enter!
    fk = FakeMConnect(dict(prices), candles_by_token={"90001": bull_candles, "101": bull_candles, "201": bear_candles})
    mgr = LaxmiStrategyManager(fk, cfg, instrument_csv=csv_path, state_file=str(tmp_path / "both_alpha.json"))
    monkeypatch.setattr(
        mgr.chartink,
        "fetch_screener_candidates",
        lambda url: [{"nsecode": "HAL", "per_chg": 2.1}] if "call" in url else [{"nsecode": "BDL", "per_chg": -2.0}],
    )
    ok, _ = mgr.run_strategy_1_scan(force=True)
    assert ok is True
    assert set(mgr.positions.keys()) == {"S1:HAL", "S1:BDL"}
    assert mgr.positions["S1:HAL"]["main_leg"]["opt_type"] == "CE" and mgr.positions["S1:HAL"]["lots"] == 3
    assert mgr.positions["S1:BDL"]["main_leg"]["opt_type"] == "PE" and mgr.positions["S1:BDL"]["lots"] == 2

    # 2. Bump budget so 10% mirror hedge has room and trigger -10% loss on PE -> buys OTM1 CE mirror hedge!
    mgr.defaults["total_capital_limit"] = 120000.0
    mgr.s1_cfg["max_total_capital_budget"] = 120000.0
    epx_bdl = mgr.positions["S1:BDL"]["main_leg"]["entry_price"]
    cap_before = mgr.positions["S1:BDL"]["capital_deployed"]
    mgr.positions["S1:BDL"]["main_leg"]["last_ltp"] = round(epx_bdl * 0.90, 2)  # exact -10% drop
    mgr._monitor_strategy_1(mgr.positions["S1:BDL"], -10.0)
    assert mgr.positions["S1:BDL"]["hedge_leg"] is not None
    assert mgr.positions["S1:BDL"]["hedge_leg"]["opt_type"] == "CE"
    assert mgr.positions["S1:BDL"]["capital_deployed"] > cap_before

    # 3. Bearish NIFTY -> counter-trend CE is blocked, while PE still runs cleanly!
    fk2 = FakeMConnect(dict(prices), candles_by_token={"90001": bear_candles, "101": bull_candles, "201": bear_candles})
    mgr2 = LaxmiStrategyManager(fk2, cfg, instrument_csv=csv_path, state_file=str(tmp_path / "bear_gate.json"))
    monkeypatch.setattr(
        mgr2.chartink,
        "fetch_screener_candidates",
        lambda url: [{"nsecode": "HAL", "per_chg": 2.1}] if "call" in url else [{"nsecode": "BDL", "per_chg": -2.0}],
    )
    ok2, _ = mgr2.run_strategy_1_scan(force=True)
    assert ok2 is True
    assert set(mgr2.positions.keys()) == {"S1:BDL"}  # HAL CE blocked by bearish NIFTY regime!


def test_all_strategies_60m_negative_mtm_exit_and_15pct_shutdown_no_loss_count_cap(base_cfg, tmp_path, monkeypatch):
    import laxmi_strategy_engine as eng

    monkeypatch.setattr(eng, "place_strategy_order", lambda **kw: (True, f"OID_{kw['tradingsymbol']}", float(kw["price"]), "OK"))
    csv_path = _make_s4_csv(tmp_path, nf_days=4, bn_days=15)
    prices = {
        "NIFTY26DECFUT": 25030.0,
        "NIFTY26W25050CE": 140.0,
        "ABB-EQ": 7405.0,
        "ABB26DECFUT": 7430.0,
        "ABB26DEC7400CE": 150.0,
    }
    cfg = dict(base_cfg)
    cfg["defaults"] = {
        **base_cfg["defaults"],
        "total_capital_limit": 200000.0,
        "max_capital_loss_pct": 15.0,
        "shutdown_on_max_capital_loss": True,
        "max_losses_per_day": 0,  # Disabled count-based loss limit
        "max_hold_minutes": 60,
        "min_hold_continue_profit_pct": 0.0,
    }
    cfg["strategy_1_auto_call"] = {**base_cfg["strategy_1_auto_call"], "apply_max_hold_rule": True}
    cfg["strategy_2_manual_option"] = {"enabled": True, "apply_max_hold_rule": True}
    cfg["strategy_3_hedge_position"] = {"enabled": True, "apply_max_hold_rule": True}
    cfg["strategy_4_afternoon_ratio"] = {
        "enabled": True,
        "underlyings": ["NIFTY"],
        "entry_start_time": "00:00",
        "entry_cutoff_time": "23:59",
        "exit_time": "23:59",
        "strike_mode": "ATM",
        "lots": 2,
        "max_base_range_pct": 0.35,
        "min_bars_in_30m": 4,
        "multi_lot_trailing_enabled": False,
        "apply_max_hold_rule": True,
        "sl_mode": "NONE",
    }

    fk = FakeMConnect(dict(prices), candles=_s4_base_breakout_candles(direction="CE", base_half_range=15.0, breakout_close=25030.0))
    mgr = LaxmiStrategyManager(fk, cfg, instrument_csv=csv_path, state_file=str(tmp_path / "all_60m_15pct.json"))

    # 1. Verify 5 consecutive losses (<15% capital = -30,000) do NOT halt trading when max_losses_per_day == 0
    for idx in range(5):
        mgr._record_closed_trade_pnl(-1000.0, context=f"LOSS_{idx}")
    assert mgr.daily_losses_count == 5
    can_open, _ = mgr._can_open_new_trade()
    assert can_open is True and mgr.daily_loss_cap_reached is False

    # 2. Verify MTM < 0% at >= 60 min closes S1, S2, S3, and S4 uniformly; MTM >= 0% stays open!
    old_ts = time.time() - (61 * 60)
    mgr.positions["S2:ABB"] = {
        "id": "S2:ABB", "strategy": "S2", "symbol": "ABB", "fut_token": 58879,
        "lots": 1, "capital_deployed": 10000.0, "realized_pnl": 0.0, "entry_ts": old_ts,
        "main_leg": {"exchange": "NFO", "tradingsymbol": "ABB26DEC7400CE", "token": 70131, "tick_size": 0.05, "opt_type": "CE", "side": "BUY", "qty": 125, "entry_price": 150.0, "last_ltp": 149.0},
    }
    mgr.positions["S3:ABB"] = {
        "id": "S3:ABB", "strategy": "S3", "symbol": "ABB", "fut_token": 58879,
        "lots": 1, "capital_deployed": 10000.0, "realized_pnl": 0.0, "entry_ts": old_ts,
        "hedge_leg": {"exchange": "NFO", "tradingsymbol": "ABB26DEC7400CE", "token": 70131, "tick_size": 0.05, "opt_type": "CE", "side": "BUY", "qty": 125, "entry_price": 150.0, "last_ltp": 150.0},
        "future_leg": {"exchange": "NFO", "tradingsymbol": "ABB26DECFUT", "token": 58879, "tick_size": 0.05, "side": "BUY", "qty": 125, "entry_price": 7450.0, "last_ltp": 7430.0},
    }
    mgr.positions["S4:NIFTY"] = {
        "id": "S4:NIFTY", "strategy": "S4", "symbol": "NIFTY", "fut_token": 90001, "opt_type": "CE",
        "lots": 2, "lot_size": 65, "multi_lot_stage": 0, "capital_deployed": 18200.0, "realized_pnl": 0.0, "entry_ts": old_ts,
        "main_leg": {"exchange": "NFO", "tradingsymbol": "NIFTY26W25050CE", "token": 91001, "tick_size": 0.05, "opt_type": "CE", "side": "BUY", "qty": 130, "entry_price": 145.0, "last_ltp": 140.0},
    }
    # Slightly positive MTM (+1%) on S1 stays open at 61 min!
    mgr.positions["S1:KEEP"] = {
        "id": "S1:KEEP", "strategy": "S1", "symbol": "ABB", "fut_token": 58879, "opt_type": "CE",
        "lots": 1, "lot_size": 125, "multi_lot_stage": 0, "capital_deployed": 18500.0, "realized_pnl": 0.0, "entry_ts": old_ts,
        "main_leg": {"exchange": "NFO", "tradingsymbol": "ABB26DEC7400CE", "token": 70131, "tick_size": 0.05, "opt_type": "CE", "side": "BUY", "qty": 125, "entry_price": 148.0, "last_ltp": 150.0},
    }
    assert mgr._check_max_hold_exit(mgr.positions["S1:KEEP"], 1.0) is False
    assert "S1:KEEP" in mgr.positions
    mgr._monitor_strategy_2(mgr.positions["S2:ABB"], -0.8)
    mgr._monitor_strategy_3(mgr.positions["S3:ABB"], -1.5)
    mgr._monitor_strategy_4(mgr.positions["S4:NIFTY"], "13:30", -650.0)
    assert "S2:ABB" not in mgr.positions
    assert "S3:ABB" not in mgr.positions
    assert "S4:NIFTY" not in mgr.positions

    # 3. Verify 15% pool loss (-30,000 on 200,000) triggers full shutdown!
    mgr.peak_capital_deployed = 50000.0
    mgr.daily_realized_pnl = -31000.0
    mgr.evaluate_once()
    assert mgr.shutdown_triggered is True
    assert "S1:KEEP" not in mgr.positions


def test_latency_nonblocking_lock_and_candle_cache(base_cfg, sample_csv, tmp_path):
    import threading
    from market_utils import CandleCache

    class SlowQuoteFakeMConnect(FakeMConnect):
        def __init__(self, prices, candles):
            super().__init__(prices, candles=candles)
            self.candle_fetch_count = 0

        def get_ohlc(self, keys):
            time.sleep(0.25)
            return super().get_ohlc(keys)

        def get_historical_chart(self, seg, tok, interval, frm, to):
            self.candle_fetch_count += 1
            return super().get_historical_chart(seg, tok, interval, frm, to)

    prices = {"ABB-EQ": 7405.0, "ABB26DECFUT": 7430.0, "ABB26DEC7400CE": 200.0}
    mc = SlowQuoteFakeMConnect(prices, candles=_make_crossover_candles("BEARISH"))
    mgr = LaxmiStrategyManager(mc, base_cfg, instrument_csv=sample_csv, state_file=str(tmp_path / "lat.json"))
    ok, _ = mgr.enter_manual_option("ABB", "CE", lots=2)
    assert ok

    # Verify process_tick does NOT block on slow REST quote fetches inside get_status()
    tick_latencies = []

    def _status_worker():
        mgr.get_status()

    t = threading.Thread(target=_status_worker)
    t.start()
    time.sleep(0.05)
    t0 = time.monotonic()
    mgr.process_tick({"instrument_token": 70131, "last_price": 205.0})
    tick_latencies.append(time.monotonic() - t0)
    t.join(timeout=5.0)
    assert tick_latencies[0] < 0.05

    # Verify CandleCache serves repeat calls within same 5m bar with 1 broker fetch
    cache = CandleCache(refresh_seconds=20.0)
    from market_utils import fetch_5m_candles
    df1 = cache.get_5m_candles(mc, "NFO", 58879, live_ltp=7435.0, fetch_fn=fetch_5m_candles)
    df2 = cache.get_5m_candles(mc, "NFO", 58879, live_ltp=7436.0, fetch_fn=fetch_5m_candles)
    assert df1 is not None and df2 is not None
    assert mc.candle_fetch_count == 1
    assert float(df2["close"].iloc[-1]) == 7436.0


def test_mticker_ping_and_o1_catalog_lookup(sample_csv):
    from tradingapi_a.mticker import MTickerClientProtocol, MTickerClientFactory
    cat = InstrumentCatalog(sample_csv)
    assert cat.get_by_tradingsymbol("ABB26DEC7400CE")["instrument_token"] == 70131
    assert cat.get_tick_size(symbol="ABB26DECFUT") == 0.05

    class FakeReactor:
        def __init__(self):
            self.scheduled = []

        def callLater(self, delay, fn):
            self.scheduled.append((delay, fn))
            return None

    factory = MTickerClientFactory("wss://ws.mstock.trade")
    factory.reactor = FakeReactor()
    factory.debug = True
    proto = MTickerClientProtocol()
    proto.factory = factory
    pings = []
    proto.sendPing = lambda: pings.append(True)
    proto._loop_ping()
    assert len(pings) == 1
    proto.onPong(b"ok")  # must not raise TypeError when debug=True


def test_bridge_auth_chart_bundle_config_and_events(base_cfg, sample_csv, tmp_path, monkeypatch):
    import json
    import urllib.error
    import urllib.request
    import pandas as pd
    import laxmi_opencharts_bridge as oc_mod

    prices = {"ABB-EQ": 7405.0, "ABB26DECFUT": 7430.0, "ABB26DEC7400CE": 150.0}
    mgr = LaxmiStrategyManager(
        FakeMConnect(prices),
        base_cfg,
        instrument_csv=sample_csv,
        state_file=str(tmp_path / "auth_oc.json"),
    )
    bridge = oc_mod.LaxmiOpenChartsBridge(mgr, host="127.0.0.1", port=0, api_token="secret-tok-123")

    base_dt = pd.Timestamp("2026-12-16 09:15:00+05:30")
    sample_df = pd.DataFrame([
        {
            "dt": base_dt + pd.Timedelta(minutes=5 * i),
            "open": 7400.0 + i,
            "high": 7410.0 + i,
            "low": 7395.0 + i,
            "close": 7405.0 + i,
            "volume": 1000.0 + i,
        }
        for i in range(40)
    ])
    monkeypatch.setattr(bridge.market_cache, "fetch_yahoo_df", lambda *a, **kw: sample_df)
    monkeypatch.setattr(oc_mod, "fetch_5m_candles", lambda *a, **kw: None)

    bridge.start(blocking=False)
    try:
        port = bridge._server.server_address[1]
        base = f"http://127.0.0.1:{port}"

        # Unauthenticated /api/healthz succeeds, but /api/opencharts/* requires Bearer token
        with urllib.request.urlopen(f"{base}/api/healthz") as r:
            assert r.status == 200
        with pytest.raises(urllib.error.HTTPError) as exc_info:
            urllib.request.urlopen(f"{base}/api/opencharts/health")
        assert exc_info.value.code == 401

        hdrs = {"Authorization": "Bearer secret-tok-123", "Content-Type": "application/json"}

        # Enter S2 via strategy-action -> creates trade marker & SSE event
        req_s2 = urllib.request.Request(
            f"{base}/api/opencharts/strategy-action",
            data=json.dumps({"action": "quick_trade", "command": "buy_call", "symbol": "ABB", "lots": 2}).encode("utf-8"),
            headers=hdrs,
            method="POST",
        )
        with urllib.request.urlopen(req_s2) as r:
            s2_res = json.loads(r.read().decode("utf-8"))
        assert s2_res["ok"] is True

        # Chart bundle returns candles, EMA/ADX/ATR indicators, and bot BUY marker
        req_bundle = urllib.request.Request(f"{base}/api/opencharts/chart-bundle?symbol=ABB&timeframe=5m&limit=40", headers=hdrs)
        with urllib.request.urlopen(req_bundle) as r:
            bundle = json.loads(r.read().decode("utf-8"))
        assert len(bundle["candles"]) == 40
        assert len(bundle["indicators"]["ema_c5"]) == 40
        assert len(bundle["indicators"]["adx14"]) == 40
        assert len(bundle["markers"]) == 1
        assert bundle["markers"][0]["side"] == "BUY"
        assert bundle["markers"][0]["strategy"] == "S2"

        # Events catch-up returns the trade.executed event
        req_ev = urllib.request.Request(f"{base}/api/opencharts/events?since_id=0", headers=hdrs)
        with urllib.request.urlopen(req_ev) as r:
            ev_res = json.loads(r.read().decode("utf-8"))
        assert len(ev_res["events"]) == 1
        assert ev_res["events"][0]["type"] == "trade.executed"

        # Config GET & POST updates live parameters
        req_cfg = urllib.request.Request(
            f"{base}/api/opencharts/config",
            data=json.dumps({"strategy_1_auto_call": {"max_open_positions": 4, "max_entry_adx": 38.5}}).encode("utf-8"),
            headers=hdrs,
            method="POST",
        )
        with urllib.request.urlopen(req_cfg) as r:
            cfg_res = json.loads(r.read().decode("utf-8"))
        assert cfg_res["ok"] is True
        assert mgr.s1_cfg["max_open_positions"] == 4
        assert mgr.s1_cfg["max_entry_adx"] == 38.5
    finally:
        bridge.stop()


def test_two_day_intraday_backtest_timing_arrows_and_notifications(base_cfg, sample_csv, tmp_path, monkeypatch):
    """
    Simulate 2 full IST trading days (2026-12-16 and 2026-12-17) verifying:
      - Exact entry windows (09:45 start, 12:00 CE cutoff, 10:30 PE cutoff)
      - S1 hedge at -10%, 20/40/60 multi-lot trailing, 90m < 2% hold rule, 15:15 EOD square-off
      - S2 CE<->PE rotation and S3 Future-only rotation
      - Midnight / Day-2 IST rollover resetting daily counters & EOD flag
      - Trade BUY/SELL arrow markers and SSE notification event stream accuracy
    """
    import laxmi_opencharts_bridge as oc_mod
    from instrument_utils import has_active_fo_contracts

    exp = "2026-12-29"
    csv_file = tmp_path / "bt_inst.csv"
    csv_file.write_text("\n".join([
        "instrument_token,exchange_token,tradingsymbol,name,last_price,expiry,strike,tick_size,lot_size,instrument_type,segment,exchange",
        "13,13,ABB-EQ,ABB INDIA LTD,, , ,0.05,1,EQ,NSE,NSE",
        "14,14,HAL-EQ,HINDUSTAN AERONAUTICS,, , ,0.05,1,EQ,NSE,NSE",
        f"99901,99901,NIFTY26DECFUT,NIFTY,,{exp},0,0.10,75,XX,NFO,NFO",
        f"58879,58879,ABB26DECFUT,ABB,,{exp},0,0.05,125,XX,NFO,NFO",
        f"70131,70131,ABB26DEC7400CE,ABB,,{exp},7400,0.05,125,CE,NFO,NFO",
        f"70132,70132,ABB26DEC7400PE,ABB,,{exp},7400,0.05,125,PE,NFO,NFO",
        f"70152,70152,ABB26DEC7200PE,ABB,,{exp},7200,0.05,125,PE,NFO,NFO",
        f"70171,70171,ABB26DEC7600PE,ABB,,{exp},7600,0.05,125,PE,NFO,NFO",
        f"58880,58880,HAL26DECFUT,HAL,,{exp},0,0.05,150,XX,NFO,NFO",
        f"70231,70231,HAL26DEC4000CE,HAL,,{exp},4000,0.05,150,CE,NFO,NFO",
        f"70232,70232,HAL26DEC4000PE,HAL,,{exp},4000,0.05,150,PE,NFO,NFO",
    ]), encoding="utf-8")
    assert has_active_fo_contracts(str(csv_file), today=datetime(2026, 12, 16, tzinfo=IST).date())

    cfg = dict(base_cfg)
    cfg["defaults"] = {
        **base_cfg["defaults"],
        "paper_trading": True,
        "square_off_time": "15:15",
        "max_hold_minutes": 90,
        "min_hold_continue_profit_pct": 2.0,
        "scan_refresh_seconds": 60,
        "multi_lot_trailing": {
            "leg_1": {"book_profit_pct": 20.0, "runner_sl_multiplier": 1.10},
            "leg_2": {"book_profit_pct": 40.0, "runner_sl_multiplier": 1.20},
            "leg_3": {"book_profit_pct": 60.0},
        },
    }
    cfg["strategy_1_auto_call"] = {
        **base_cfg["strategy_1_auto_call"],
        "enabled": True,
        "call_links": ["https://chartink.com/screener/backtest-ce"],
        "put_links": ["https://chartink.com/screener/backtest-pe"],
        "look_top_n": 3,
        "fresh_entry_start_time": "09:45",
        "ce_fresh_entry_cutoff_time": "12:00",
        "pe_fresh_entry_cutoff_time": "10:30",
        "nifty_regime_filter_enabled": True,
        "nifty_regime_symbol": "NIFTY",
        "nifty_fast_ema_period": 5,
        "nifty_slow_ema_period": 25,
        "nifty_bearish_buffer_pct": 0.05,
        "option_strike_order": ["ATM"],
        "lots_per_position": 3,
        "max_open_positions": 3,
        "max_capital_per_lot": 25000.0,
        "require_rising_adx": True,
        "adx_slope_bars": 3,
        "max_entry_adx": 40.0,
        "min_entry_atr_pct": 0.25,
        "adx_lot_scaling": False,
        "hedge_enabled": True,
        "hedge_trigger_drop_pct": 10.0,
        "hedge_otm_depth": 1,
        "profit_target_pct": 60.0,
        "rotation_mode": "EXIT_ON_FIRST_ROTATION",
        "exit_trigger_mode": "DYNAMIC_PHASE",
        "exit_tighten_after_minutes": 75,
        "apply_max_hold_rule": True,
    }

    prices = {
        "ABB-EQ": 7405.0,
        "ABB26DECFUT": 7410.0,
        "ABB26DEC7400CE": 150.0,
        "ABB26DEC7400PE": 140.0,
        "ABB26DEC7200PE": 60.0,
        "ABB26DEC7600PE": 250.0,
        "HAL-EQ": 4005.0,
        "HAL26DECFUT": 4010.0,
        "HAL26DEC4000CE": 130.0,
        "HAL26DEC4000PE": 120.0,
    }

    sim_now = [datetime(2026, 12, 16, 9, 30, tzinfo=IST)]
    mgr = LaxmiStrategyManager(
        FakeMConnect(prices),
        cfg,
        instrument_csv=str(csv_file),
        state_file=str(tmp_path / "bt_2day.json"),
        now_fn=lambda: sim_now[0],
        time_fn=lambda: sim_now[0].timestamp(),
    )
    bridge = oc_mod.LaxmiOpenChartsBridge(mgr, host="127.0.0.1", port=0)

    def make_regime_df(bullish: bool, bar_dt: datetime) -> pd.DataFrame:
        rows = []
        for i in range(40):
            c = (25500.0 + i * 8.0) if bullish else (26000.0 - i * 8.0)
            rows.append({
                "dt": bar_dt - timedelta(minutes=5 * (39 - i)),
                "open": c - 4.0, "high": c + 15.0, "low": c - 15.0, "close": c,
                "volume": 1000.0,
            })
        df = pd.DataFrame(rows)
        df["ema_c5"] = df["close"].ewm(span=5, adjust=False).mean()
        df["ema_h14"] = df["high"].ewm(span=14, adjust=False).mean()
        df["ema_c20"] = df["close"].ewm(span=20, adjust=False).mean()
        df["ema_l14"] = df["low"].ewm(span=14, adjust=False).mean()
        return compute_wilder_adx_atr(df, period=14, slope_bars=3)

    def make_stock_df(trend: str, bar_dt: datetime, base_px: float = 7400.0) -> pd.DataFrame:
        scale = base_px / 7400.0
        rows = []
        for i in range(40):
            if i < 32:
                c = base_px + (12.0 if i % 2 == 0 else -12.0) * scale
                h, l = c + 22.0 * scale, c - 22.0 * scale
            elif trend == "UP":
                step = i - 31
                c = base_px + step * 18.0 * scale
                h, l = c + 24.0 * scale, c - 14.0 * scale
            elif trend == "BEAR_CROSS":
                if i < 38:
                    c = base_px + (i - 31) * 14.0 * scale
                    h, l = c + 20.0 * scale, c - 12.0 * scale
                elif i == 38:
                    c = base_px - 180.0 * scale
                    h, l = base_px + 20.0 * scale, base_px - 190.0 * scale
                else:
                    c = base_px - 185.0 * scale
                    h, l = base_px - 170.0 * scale, base_px - 195.0 * scale
            else:  # DOWN
                step = i - 31
                c = base_px - step * 16.0 * scale
                h, l = c + 14.0 * scale, c - 24.0 * scale
            rows.append({
                "dt": bar_dt - timedelta(minutes=5 * (39 - i)),
                "open": (c - 4.0 * scale) if trend != "BEAR_CROSS" or i != 38 else (base_px + 15.0 * scale),
                "high": h,
                "low": l,
                "close": c,
                "volume": 1500.0,
            })
        df = pd.DataFrame(rows)
        df["ema_c5"] = df["close"].ewm(span=5, adjust=False).mean()
        df["ema_h14"] = df["high"].ewm(span=14, adjust=False).mean()
        df["ema_c20"] = df["close"].ewm(span=20, adjust=False).mean()
        df["ema_l14"] = df["low"].ewm(span=14, adjust=False).mean()
        return compute_wilder_adx_atr(df, period=14, slope_bars=3)

    state_flags = {"nifty_bull": True, "abb_trend": "UP", "hal_trend": "UP", "candidates": ["ABB"]}
    monkeypatch.setattr(mgr.chartink, "fetch_screener_candidates", lambda url: [{"nsecode": s} for s in state_flags["candidates"]])

    import laxmi_strategy_engine as eng_mod
    def fake_candles(mc, exch, tok):
        if int(tok) == 99901:
            return make_regime_df(state_flags["nifty_bull"], sim_now[0])
        if int(tok) == 58879:
            return make_stock_df(state_flags["abb_trend"], sim_now[0], 7400.0)
        return make_stock_df(state_flags["hal_trend"], sim_now[0], 4000.0)

    monkeypatch.setattr(eng_mod, "fetch_5m_candles", fake_candles)

    # --- DAY 1 (2026-12-16) ---
    # 09:30 -> before 09:45 S1 start window
    ok_early, msg_early = mgr.run_strategy_1_scan(force=False)
    assert not ok_early and "Outside Strategy 1 entry window" in msg_early

    # 09:50 -> S1 enters ABB ATM CE (3 lots)
    sim_now[0] = datetime(2026, 12, 16, 9, 50, tzinfo=IST)
    mgr.evaluate_once()
    assert "S1:ABB" in mgr.positions
    assert mgr.positions["S1:ABB"]["lots"] == 3
    assert mgr.positions["S1:ABB"]["entry_time"] == "09:50"
    entry_px = float(mgr.positions["S1:ABB"]["main_leg"]["entry_price"])

    # 10:25 -> ABB CE drops -12% (<= -10%) -> triggers OTM-1 PE hedge
    sim_now[0] = datetime(2026, 12, 16, 10, 25, tzinfo=IST)
    prices["ABB26DEC7400CE"] = 132.0
    mgr.evaluate_once()
    assert mgr.positions["S1:ABB"]["hedge_leg"] is not None
    assert mgr.positions["S1:ABB"]["hedge_leg"]["tradingsymbol"] == "ABB26DEC7200PE"

    # 10:45 -> ABB CE rallies +22% (+20% Leg 1 book -> 1.10x runner SL) -> +42% (Leg 2) -> +62% (Final exit)
    sim_now[0] = datetime(2026, 12, 16, 10, 45, tzinfo=IST)
    prices["ABB26DEC7400CE"] = 183.0  # > +20%
    mgr.evaluate_once()
    assert mgr.positions["S1:ABB"]["multi_lot_stage"] == 1
    assert mgr.positions["S1:ABB"]["runner_sl_price"] == pytest.approx(round(entry_px * 1.10, 2), abs=0.05)

    sim_now[0] = datetime(2026, 12, 16, 10, 55, tzinfo=IST)
    prices["ABB26DEC7400CE"] = 213.0  # > +40%
    mgr.evaluate_once()
    assert mgr.positions["S1:ABB"]["multi_lot_stage"] == 2
    assert mgr.positions["S1:ABB"]["runner_sl_price"] == pytest.approx(round(entry_px * 1.20, 2), abs=0.05)

    sim_now[0] = datetime(2026, 12, 16, 11, 5, tzinfo=IST)
    prices["ABB26DEC7400CE"] = 243.0  # +62%
    mgr.evaluate_once()
    assert "S1:ABB" not in mgr.positions

    # 12:05 -> past 12:00 CE cutoff -> new S1 CE scan must be blocked
    sim_now[0] = datetime(2026, 12, 16, 12, 5, tzinfo=IST)
    state_flags["candidates"] = ["HAL"]
    ok_late, msg_late = mgr.run_strategy_1_scan(force=False)
    assert not ok_late and "Outside Strategy 1 entry window" in msg_late

    # 13:00 -> Manual S2 (HAL CE) and S3 (ABB LONG)
    sim_now[0] = datetime(2026, 12, 16, 13, 0, tzinfo=IST)
    ok_s2, _ = mgr.enter_manual_option("HAL", "CE")
    ok_s3, _ = mgr.enter_hedge_position("ABB", "LONG")
    assert ok_s2 and ok_s3

    # 13:30 -> Bearish crossover rotates S2 HAL CE->PE and S3 ABB Future BUY->SELL
    sim_now[0] = datetime(2026, 12, 16, 13, 30, tzinfo=IST)
    state_flags["hal_trend"] = "BEAR_CROSS"
    state_flags["abb_trend"] = "BEAR_CROSS"
    mgr.evaluate_once()
    assert mgr.positions["S2:HAL"]["main_leg"]["opt_type"] == "PE"
    assert mgr.positions["S3:ABB"]["future_leg"]["side"] == "SELL"

    # 15:15 -> Hard EOD square-off closes all Day 1 positions
    sim_now[0] = datetime(2026, 12, 16, 15, 15, tzinfo=IST)
    mgr.evaluate_once()
    assert mgr.eod_done_today is True
    assert len(mgr.positions) == 0

    # --- DAY 2 (2026-12-17) ---
    # 09:15 -> Rollover resets daily flags, eod_done_today, and s1_entered_today
    sim_now[0] = datetime(2026, 12, 17, 9, 15, tzinfo=IST)
    state_flags["nifty_bull"] = False
    state_flags["hal_trend"] = "DOWN"
    state_flags["candidates"] = ["HAL"]
    mgr.evaluate_once()
    assert mgr.eod_done_today is False
    assert mgr.daily_losses_count == 0
    assert mgr.daily_realized_pnl == 0.0
    assert len(mgr.s1_entered_today) == 0

    # 09:55 -> NIFTY bearish -> S1 enters HAL ATM PE
    sim_now[0] = datetime(2026, 12, 17, 9, 55, tzinfo=IST)
    prices["HAL26DEC4000PE"] = 120.0
    mgr.evaluate_once()
    assert "S1:HAL" in mgr.positions
    assert mgr.positions["S1:HAL"]["opt_type"] == "PE"
    assert mgr.positions["S1:HAL"]["entry_time"] == "09:55"

    # 10:35 -> past 10:30 PE cutoff -> fresh PE entry blocked
    sim_now[0] = datetime(2026, 12, 17, 10, 35, tzinfo=IST)
    state_flags["candidates"] = ["ABB"]
    ok_pe_late, msg_pe_late = mgr.run_strategy_1_scan(force=False)
    assert not ok_pe_late and "outside" in msg_pe_late.lower() and "09:45-10:30" in msg_pe_late

    # 11:25 -> 90m held below +2% profit -> HOLD_90M_BELOW_2PCT triggers!
    sim_now[0] = datetime(2026, 12, 17, 11, 25, tzinfo=IST)
    prices["HAL26DEC4000PE"] = 121.0  # +0.83% (< 2%)
    mgr.evaluate_once()
    assert "S1:HAL" not in mgr.positions

    # 15:15 -> Day 2 EOD flag triggers cleanly
    sim_now[0] = datetime(2026, 12, 17, 15, 15, tzinfo=IST)
    mgr.evaluate_once()
    assert mgr.eod_done_today is True

    # Verify markers & notification events for Chart & Alerts UI
    abb_markers = mgr.get_trade_markers("ABB")
    hal_markers = mgr.get_trade_markers("HAL")
    assert any(m["side"] == "BUY" and m["strategy"] == "S1" for m in abb_markers)
    assert any(m["side"] == "SELL" and m["strategy"] == "S1" for m in abb_markers)
    assert any(m["side"] == "BUY" and m["strategy"] == "S2" for m in hal_markers)
    assert any(m["side"] == "SELL" and m["strategy"] == "S2" for m in hal_markers)

    ev_list = mgr.get_events_since(0)
    assert len(ev_list) >= 10
    assert all(e["type"] == "trade.executed" and e["trade"] for e in ev_list)

    # Verify chart-bundle payload carries candles, indicators, and Day 1 / Day 2 markers together
    def make_day1_slice(bar_end: datetime, bars: int = 80) -> pd.DataFrame:
        rows = []
        for i in range(bars):
            c = 7400.0 + i * 2.0
            rows.append({
                "dt": bar_end - timedelta(minutes=5 * (bars - 1 - i)),
                "open": c - 3.0, "high": c + 12.0, "low": c - 12.0, "close": c, "volume": 1200.0,
            })
        df = pd.DataFrame(rows)
        df["ema_c5"] = df["close"].ewm(span=5, adjust=False).mean()
        df["ema_h14"] = df["high"].ewm(span=14, adjust=False).mean()
        df["ema_c20"] = df["close"].ewm(span=20, adjust=False).mean()
        df["ema_l14"] = df["low"].ewm(span=14, adjust=False).mean()
        return compute_wilder_adx_atr(df, period=14, slope_bars=3)

    monkeypatch.setattr(bridge.market_cache, "get_candles_df", lambda sym, timeframe="5m": make_day1_slice(datetime(2026, 12, 16, 15, 25, tzinfo=IST), 80))
    bundle_abb = bridge.get_chart_bundle_payload("ABB", timeframe="5m", limit=80)
    assert len(bundle_abb["candles"]) == 80
    assert len(bundle_abb["indicators"]["ema_c5"]) == 80
    assert len(bundle_abb["indicators"]["ema_h14"]) == 80
    assert len(bundle_abb["markers"]) == len(abb_markers)

    monkeypatch.setattr(bridge.market_cache, "get_candles_df", lambda sym, timeframe="5m": make_stock_df("DOWN", datetime(2026, 12, 17, 11, 30, tzinfo=IST), 4000.0))
    bundle_hal = bridge.get_chart_bundle_payload("HAL", timeframe="5m", limit=40)
    assert any(m["side"] == "BUY" and m["strategy"] == "S1" for m in bundle_hal["markers"])
    assert any(m["side"] == "SELL" and m["strategy"] == "S1" for m in bundle_hal["markers"])


def test_live_offline_stub_blocked_when_awaiting_otp(sample_csv, base_cfg, tmp_path):
    """Ensure headless AWAITING_OTP OfflineMConnect cannot open phantom LIVE positions or run live monitor orders."""
    from laxmi_opencharts_bridge import OfflineMConnect

    base_cfg["defaults"]["paper_trading"] = False
    stub = OfflineMConnect(base_cfg)
    stub.awaiting_otp = True

    calls = {"orders": 0}
    orig_place = stub.place_order

    def counting_place(*args, **kwargs):
        calls["orders"] += 1
        return orig_place(*args, **kwargs)

    stub.place_order = counting_place

    mgr = LaxmiStrategyManager(
        stub,
        base_cfg,
        instrument_csv=sample_csv,
        state_file=str(tmp_path / "live_state.json"),
    )
    mgr.broker_auth_state = "AWAITING_OTP"

    ok1, msg1 = mgr.run_strategy_1_scan(force=True)
    ok4, msg4 = mgr.run_strategy_4_scan(force=True)
    ok2, msg2 = mgr.enter_manual_option("ABB", "CE", lots=1)
    mgr.evaluate_once()

    assert not ok1 and "otp" in msg1.lower()
    assert not ok4 and "otp" in msg4.lower()
    assert not ok2 and "otp" in msg2.lower()
    assert mgr.positions == {}
    assert calls["orders"] == 0


def test_pause_halts_all_live_s1_orders_and_persists(sample_csv, base_cfg, tmp_path, monkeypatch):
    """Pausing bot halts ALL automated S1 hedges, SLs, targets, and scans while keeping manual Square Off working."""
    base_cfg["defaults"]["paper_trading"] = False
    base_cfg["defaults"]["scan_refresh_seconds"] = 1
    base_cfg["strategy_1_auto_call"].update({
        "lots_per_position": 2,
        "require_rising_adx": False,
        "adx_lot_scaling": False,
        "max_entry_adx": 0.0,
        "min_entry_atr_pct": 0.0,
        "hedge_enabled": True,
        "hedge_trigger_drop_pct": 12.5,
        "profit_target_pct": 50.0,
    })

    prices = {
        "ABB-EQ": 7400.0,
        "ABB26DECFUT": 7410.0,
        "ABB26DEC7400CE": 100.0,
        "ABB26DEC7200PE": 40.0,
    }
    now_bar = datetime(2026, 12, 23, 9, 50, tzinfo=IST)
    candles = [
        [(now_bar - timedelta(minutes=5 * (29 - i))).isoformat(), 7400.0, 7405.0, 7395.0, 7400.0 + i, 1000]
        for i in range(30)
    ]
    mc = FakeMConnect(prices=prices, candles=candles)
    state_path = str(tmp_path / "live_pause_state.json")
    t_now = [1000.0]
    mgr = LaxmiStrategyManager(
        mc,
        base_cfg,
        instrument_csv=sample_csv,
        state_file=state_path,
        now_fn=lambda: datetime(2026, 12, 23, 9, 55, tzinfo=IST),
        time_fn=lambda: t_now[0],
    )
    monkeypatch.setattr(mgr.chartink, "fetch_screener_candidates", lambda url: [{"nsecode": "ABB", "per_chg": 2.0}])
    ok, _ = mgr.run_strategy_1_scan(force=True)
    assert ok and "S1:ABB" in mgr.positions
    orders_after_entry = len(mc.orders)

    ok_p, _ = mgr.set_paused(True)
    assert ok_p and mgr.paused is True

    # Reload into a new manager -> paused state must persist across restarts
    mgr_reloaded = LaxmiStrategyManager(
        mc,
        base_cfg,
        instrument_csv=sample_csv,
        state_file=state_path,
        now_fn=lambda: datetime(2026, 12, 23, 10, 0, tzinfo=IST),
        time_fn=lambda: t_now[0],
    )
    assert mgr_reloaded.paused is True

    # Drop option -30% (would trigger BOTH -20% SL and -12.5% OTM1 hedge if unpaused)
    prices["ABB26DEC7400CE"] = 70.0
    t_now[0] += 10.0
    mgr_reloaded.evaluate_once()
    assert len(mc.orders) == orders_after_entry
    assert "S1:ABB" in mgr_reloaded.positions
    assert mgr_reloaded.positions["S1:ABB"]["hedge_leg"] is None

    # Spike option +70% (would trigger TARGET / multi-lot exit if unpaused)
    prices["ABB26DEC7400CE"] = 170.0
    t_now[0] += 10.0
    mgr_reloaded.evaluate_once()
    assert len(mc.orders) == orders_after_entry

    # Manual Square Off still executes even while paused
    ok_exit, _ = mgr_reloaded.exit_position("S1:ABB", reason="MANUAL_SQUARE_OFF")
    assert ok_exit and "S1:ABB" not in mgr_reloaded.positions
    assert len(mc.orders) == orders_after_entry + 1


def test_auto_exit_and_empty_oid_guards_stop_infinite_retry_storm(sample_csv, base_cfg, tmp_path):
    """Repeated RMS rejections halt automated retries after backoff instead of firing every 5s tick."""
    from market_utils import verify_order_fill

    base_cfg["defaults"]["paper_trading"] = False
    base_cfg["strategy_1_auto_call"].update({
        "enabled": False,
        "lots_per_position": 1,
        "hedge_enabled": False,
    })

    prices = {
        "ABB-EQ": 7400.0,
        "ABB26DECFUT": 7410.0,
        "ABB26DEC7400CE": 100.0,
    }
    mc = FakeMConnect(prices=prices)
    mc.get_order_book = lambda: MockResp({"status": "success", "data": []})

    # Real mStock with get_order_book returning empty order_id must NOT be assumed filled
    ok_empty, _, msg_empty = verify_order_fill(mc, "", 100.0, 125)
    assert ok_empty is False and "order_id" in msg_empty

    t_now = [2000.0]
    mgr = LaxmiStrategyManager(
        mc,
        base_cfg,
        instrument_csv=sample_csv,
        state_file=str(tmp_path / "retry_guard.json"),
        now_fn=lambda: datetime(2026, 12, 23, 10, 5, tzinfo=IST),
        time_fn=lambda: t_now[0],
    )
    mgr.positions["S1:ABB"] = {
        "id": "S1:ABB",
        "strategy": "S1",
        "symbol": "ABB",
        "opt_type": "CE",
        "fut_token": 58879,
        "fut_symbol": "ABB26DECFUT",
        "lots": 1,
        "lot_size": 125,
        "capital_deployed": 12500.0,
        "realized_pnl": 0.0,
        "entry_ts": 1900.0,
        "entry_time": "10:00",
        "main_leg": {
            "exchange": "NFO",
            "tradingsymbol": "ABB26DEC7400CE",
            "token": 70131,
            "tick_size": 0.05,
            "opt_type": "CE",
            "side": "BUY",
            "lot_size": 125,
            "qty": 125,
            "entry_price": 100.0,
            "last_ltp": 70.0,
        },
        "hedge_leg": None,
    }

    sell_attempts = {"count": 0}

    def rms_reject_place(**kwargs):
        sell_attempts["count"] += 1
        mc.orders.append(kwargs)
        raise RuntimeError("RMS:FUND LIMIT INSUFFICIENT,AVAILABLE FUND =2740.43")

    mc.place_order = rms_reject_place
    prices["ABB26DEC7400CE"] = 70.0  # -30% triggers MAX_LOSS_20PCT

    # Simulate 10 monitor ticks every 5 seconds -> only 1st attempt runs at t=2000, 2nd after 30s cooldown, then HALTED
    for i in range(12):
        t_now[0] = 2000.0 + i * 5.0
        mgr.evaluate_once()

    assert sell_attempts["count"] == 2
    assert mgr._auto_exit_failures["S1:ABB"]["blocked"] is True
    assert any(e.get("type") == "order.halted" for e in mgr.get_events_since(0))

    # Even waiting another 5 minutes keeps automated retries halted until manually resolved/dropped
    t_now[0] += 300.0
    mgr.evaluate_once()
    assert sell_attempts["count"] == 2

    ok_drop, _ = mgr.drop_position("S1:ABB")
    assert ok_drop and "S1:ABB" not in mgr.positions
    assert "S1:ABB" not in mgr._auto_exit_failures


def test_paper_live_mode_switch_isolates_positions_and_state_files(sample_csv, base_cfg, tmp_path):
    """Switching LIVE <-> PAPER isolates state files & positions so paper trades never trigger live orders."""
    from laxmi_opencharts_bridge import LaxmiOpenChartsBridge

    base_cfg["defaults"]["paper_trading"] = False
    prices = {
        "ABB-EQ": 7400.0,
        "ABB26DECFUT": 7410.0,
        "ABB26DEC7400CE": 120.0,
        "ABB26DEC7400PE": 90.0,
    }
    mc = FakeMConnect(prices=prices)
    live_state_path = str(tmp_path / "laxmi_live_state.json")
    mgr = LaxmiStrategyManager(
        mc,
        base_cfg,
        instrument_csv=sample_csv,
        state_file=live_state_path,
        now_fn=lambda: datetime(2026, 12, 23, 10, 0, tzinfo=IST),
    )
    bridge = LaxmiOpenChartsBridge(mgr)

    # Open a LIVE S2 Call
    ok_live, _ = mgr.enter_manual_option("ABB", "CE", lots=1)
    assert ok_live and "S2:ABB" in mgr.positions
    assert mgr.positions["S2:ABB"]["main_leg"]["opt_type"] == "CE"
    live_orders_before = len(mc.orders)

    # Switch to PAPER via bridge action -> LIVE positions isolated out of memory
    ok_sw1, _ = bridge.handle_strategy_action({"action": "paper", "enabled": True})
    assert ok_sw1 and mgr.paper_trading is True
    assert mgr.positions == {}

    # Open a PAPER S2 Put -> does NOT touch mConnect live orders
    ok_pap, _ = mgr.enter_manual_option("ABB", "PE", lots=1)
    assert ok_pap and "S2:ABB" in mgr.positions
    assert mgr.positions["S2:ABB"]["main_leg"]["opt_type"] == "PE"
    assert len(mc.orders) == live_orders_before

    # Switch back to LIVE -> PAPER position disappears and original LIVE CE position restores cleanly
    ok_sw2, _ = bridge.handle_strategy_action({"action": "paper", "enabled": False})
    assert ok_sw2 and mgr.paper_trading is False
    assert "S2:ABB" in mgr.positions
    assert mgr.positions["S2:ABB"]["main_leg"]["opt_type"] == "CE"


def test_handle_close_position_closes_exact_strategy_only(sample_csv, base_cfg, tmp_path):
    """Closing S2:ABB via bridge must NOT close S1:ABB for the same underlying symbol."""
    from laxmi_opencharts_bridge import LaxmiOpenChartsBridge

    base_cfg["defaults"]["paper_trading"] = True
    prices = {
        "ABB-EQ": 7400.0,
        "ABB26DECFUT": 7410.0,
        "ABB26DEC7400CE": 120.0,
    }
    mc = FakeMConnect(prices=prices)
    mgr = LaxmiStrategyManager(
        mc,
        base_cfg,
        instrument_csv=sample_csv,
        state_file=str(tmp_path / "exact_close.json"),
        now_fn=lambda: datetime(2026, 12, 23, 10, 5, tzinfo=IST),
    )
    mgr.positions["S1:ABB"] = {
        "id": "S1:ABB",
        "strategy": "S1",
        "symbol": "ABB",
        "lots": 1,
        "capital_deployed": 15000.0,
        "realized_pnl": 0.0,
        "entry_ts": 1000.0,
        "main_leg": {
            "exchange": "NFO",
            "tradingsymbol": "ABB26DEC7400CE",
            "token": 70131,
            "tick_size": 0.05,
            "opt_type": "CE",
            "side": "BUY",
            "qty": 125,
            "entry_price": 120.0,
            "last_ltp": 120.0,
        },
        "hedge_leg": None,
    }
    ok_s2, _ = mgr.enter_manual_option("ABB", "CE", lots=1)
    assert ok_s2 and "S2:ABB" in mgr.positions

    bridge = LaxmiOpenChartsBridge(mgr)
    ok_cl, _ = bridge.handle_close_position("S2:ABB::main_leg")
    assert ok_cl
    assert "S2:ABB" not in mgr.positions
    assert "S1:ABB" in mgr.positions


def test_s2_and_s3_rotation_disabled_and_failed_leg2_cleanup(sample_csv, base_cfg, tmp_path):
    """Verify rotation_enabled=False halts rotations and failed Leg 2 cleanup prevents duplicate SELLs."""
    base_cfg["defaults"]["paper_trading"] = False
    base_cfg["strategy_2_manual_option"]["rotation_enabled"] = False
    base_cfg["strategy_3_hedge_position"]["rotation_enabled"] = False

    # Bearish crossover candles at last completed bar
    t0 = datetime(2026, 12, 23, 10, 0, tzinfo=IST)
    closes = [7400.0] * 26 + [7415.0, 7420.0, 7360.0, 7355.0]
    candles = [
        [(t0 + timedelta(minutes=5 * i)).isoformat(), c, c + 3.0, c - 3.0, c, 1000]
        for i, c in enumerate(closes)
    ]
    prices = {
        "ABB-EQ": 7360.0,
        "ABB26DECFUT": 7365.0,
        "ABB26DEC7400CE": 100.0,
        "ABB26DEC7400PE": 140.0,
        "ABB26DEC7600PE": 280.0,
        "ABB26DEC7200PE": 50.0,
    }
    mc = FakeMConnect(prices=prices, candles=candles)
    mgr = LaxmiStrategyManager(
        mc,
        base_cfg,
        instrument_csv=sample_csv,
        state_file=str(tmp_path / "rot_cleanup.json"),
        now_fn=lambda: datetime(2026, 12, 23, 10, 30, tzinfo=IST),
    )

    ok_s2, _ = mgr.enter_manual_option("ABB", "CE", lots=1)
    ok_s3, _ = mgr.enter_hedge_position("ABB", "LONG", lots=1)
    assert ok_s2 and ok_s3
    orders_before = len(mc.orders)

    # With rotation_enabled=False, neither S2 nor S3 rotates on bearish crossover
    mgr._monitor_strategy_2(mgr.positions["S2:ABB"], net_pct=0.0)
    mgr._monitor_strategy_3(mgr.positions["S3:ABB"], net_pct=0.0)
    assert len(mc.orders) == orders_before

    # Enable rotation, but fail Leg 2 BUY of PE/REV future
    mgr.s2_cfg["rotation_enabled"] = True
    mgr.s3_cfg["rotation_enabled"] = True
    mc.fail_symbol = "ABB26DEC7400PE"
    mgr._monitor_strategy_2(mgr.positions["S2:ABB"], net_pct=0.0)
    # S2 closed main_leg and failed re-entry -> position must be popped (no stale main_leg left to double-sell!)
    assert "S2:ABB" not in mgr.positions

    # Fail S3 Leg 2 SELL reversal on future
    mc.fail_symbol = "ABB26DECFUT"
    mgr.last_candle_ts.pop("S3:ABB", None)
    # Make place_order fail only on the 2nd order (S3_FUT_REV)
    orig_orders_len = len(mc.orders)

    def fail_s3_rev(**kwargs):
        mc.orders.append(kwargs)
        if kwargs.get("_tag") == "S3_FUT_REV":
            return MockResp([{"status": "error", "message": "Simulated rev failure"}])
        return MockResp([{"status": "success", "data": {"order_id": f"OID_{len(mc.orders)}"}}])

    mc.place_order = fail_s3_rev
    mgr._monitor_strategy_3(mgr.positions["S3:ABB"], net_pct=0.0)
    assert len(mc.orders) == orig_orders_len + 2
    assert mgr.positions["S3:ABB"]["future_leg"] is None
    assert mgr.positions["S3:ABB"]["hedge_leg"] is not None


def test_strategy_toggle_persists_local_yaml_and_bridge_quote_uses_bid_ask(sample_csv, base_cfg, tmp_path):
    """Toggling S1..S4 persists to config.local.yaml and MarketDataBridgeCache reads live bid/ask depth."""
    from laxmi_opencharts_bridge import MarketDataBridgeCache

    local_cfg = tmp_path / "config.local.yaml"
    local_cfg.write_text("defaults:\n  paper_trading: true\n", encoding="utf-8")
    base_cfg["_config_local_path"] = str(local_cfg)

    mc = FakeMConnect(prices={"ABB-EQ": 7400.0})
    mgr = LaxmiStrategyManager(
        mc,
        base_cfg,
        instrument_csv=sample_csv,
        state_file=str(tmp_path / "toggle_state.json"),
    )
    ok_dis, _ = mgr.set_strategy_enabled("1,4", enabled=False)
    assert ok_dis
    assert mgr.get_strategy_states()["S1"] is False
    assert mgr.get_strategy_states()["S4"] is False

    import yaml
    saved_yaml = yaml.safe_load(local_cfg.read_text(encoding="utf-8"))
    assert saved_yaml["strategy_1_auto_call"]["enabled"] is False
    assert saved_yaml["strategy_4_afternoon_ratio"]["enabled"] is False

    # Verify MarketDataBridgeCache reads bid/ask depth keys cleanly
    mgr.ticks_by_token[13] = {
        "instrument_token": 13,
        "last_price": 7402.0,
        "depth": {
            "bid": [{"price": 7401.5, "quantity": 50}],
            "ask": [{"price": 7402.5, "quantity": 50}],
        },
    }
    cache = MarketDataBridgeCache(mgr)
    q = cache.get_quote("ABB")
    assert q is not None
    assert q["bid"] == 7401.5
    assert q["ask"] == 7402.5


def test_websocket_keepalive_ping_and_index_heartbeat_tokens(base_cfg, sample_csv, tmp_path):
    from types import SimpleNamespace
    import copy
    from tradingapi_a.mticker import MTickerClientProtocol
    from laxmi_opencharts_bridge import OfflineMConnect
    import laxmi_strategy_engine as eng

    # 1. MTickerClientProtocol._loop_ping transmits sendPing() when STATE_OPEN and stops when closed
    pings = []
    scheduled = []

    class _DummyReactor:
        def callLater(self, delay, fn):
            scheduled.append((delay, fn))
            return "TIMER"

    proto = MTickerClientProtocol.__new__(MTickerClientProtocol)
    proto.state = MTickerClientProtocol.STATE_OPEN
    proto.factory = SimpleNamespace(debug=False, reactor=_DummyReactor())
    proto.sendPing = lambda payload=b"": pings.append(payload)
    proto._loop_ping()
    assert len(pings) == 1
    assert scheduled and scheduled[0][0] == MTickerClientProtocol.PING_INTERVAL

    proto.state = MTickerClientProtocol.STATE_CLOSED
    proto._loop_ping()
    assert len(pings) == 1

    # 2. Manager keeps NIFTY & BANKNIFTY futures subscribed even with 0 open positions
    exp = (datetime.now(tz=IST).date() + timedelta(days=15)).strftime("%Y-%m-%d")
    csv_p = tmp_path / "inst_idx.csv"
    csv_p.write_text(
        "\n".join([
            "instrument_token,exchange_token,tradingsymbol,name,last_price,expiry,strike,tick_size,lot_size,instrument_type,segment,exchange",
            f"58875,58875,NIFTY26DECFUT,NIFTY,,{exp},0,0.1,65,XX,NFO,NFO",
            f"58872,58872,BANKNIFTY26DECFUT,BANKNIFTY,,{exp},0,0.2,30,XX,NFO,NFO",
        ]),
        encoding="utf-8",
    )
    mgr = eng.LaxmiStrategyManager(
        FakeMConnect(prices={}),
        copy.deepcopy(base_cfg),
        instrument_csv=str(csv_p),
        state_file=str(tmp_path / "ws_state.json"),
    )
    assert mgr.get_active_tokens() == [58872, 58875]

    # 3. CLI paper flags & OfflineMConnect stub guard
    c_cli = copy.deepcopy(base_cfg)
    main.apply_cli_overrides(c_cli, ["--paper=on"])
    assert c_cli["defaults"]["paper_trading"] is True
    main.apply_cli_overrides(c_cli, ["--paper=off"])
    assert c_cli["defaults"]["paper_trading"] is False

    stub_cfg = copy.deepcopy(base_cfg)
    stub_cfg["defaults"]["paper_trading"] = True
    stub = OfflineMConnect(stub_cfg)
    mgr_stub = eng.LaxmiStrategyManager(
        stub,
        stub_cfg,
        instrument_csv=sample_csv,
        state_file=str(tmp_path / "stub_state.json"),
    )
    ok_stub, msg_stub = mgr_stub.set_paper_trading(False)
    assert ok_stub is False and "OfflineMConnect" in msg_stub
    assert mgr_stub.paper_trading is True


def test_strategy_1_next_month_atm_fallback_on_broker_rejection(base_cfg, tmp_path, monkeypatch):
    """If current-month ATM CE/PE is rejected by broker, S1 retries next-month ATM CE/PE automatically."""
    import copy
    import laxmi_strategy_engine as eng

    exp_cur = (datetime.now(tz=IST).date() + timedelta(days=1)).strftime("%Y-%m-%d")
    exp_nxt = (datetime.now(tz=IST).date() + timedelta(days=30)).strftime("%Y-%m-%d")
    csv_p = tmp_path / "inst_2exp.csv"
    csv_p.write_text(
        "\n".join([
            "instrument_token,exchange_token,tradingsymbol,name,last_price,expiry,strike,tick_size,lot_size,instrument_type,segment,exchange",
            "13,13,ABB-EQ,ABB INDIA LTD,, , ,0.05,1,EQ,NSE,NSE",
            f"58879,58879,ABB26DECFUT,ABB,,{exp_cur},0,0.05,125,XX,NFO,NFO",
            f"70131,70131,ABB26DEC7400CE,ABB,,{exp_cur},7400,0.05,125,CE,NFO,NFO",
            f"70152,70152,ABB26DEC7500PE,ABB,,{exp_cur},7500,0.05,125,PE,NFO,NFO",
            f"80131,80131,ABB27JAN7400CE,ABB,,{exp_nxt},7400,0.05,125,CE,NFO,NFO",
            f"80152,80152,ABB27JAN7500PE,ABB,,{exp_nxt},7500,0.05,125,PE,NFO,NFO",
        ]),
        encoding="utf-8",
    )

    cfg = copy.deepcopy(base_cfg)
    cfg["defaults"]["paper_trading"] = False
    cfg["strategy_1_auto_call"].update({
        "enabled": True,
        "option_strike_order": ["ATM"],
        "next_month_fallback_on_reject": True,
        "lots_per_position": 2,
        "require_rising_adx": False,
        "adx_lot_scaling": False,
        "max_entry_adx": 0.0,
        "min_entry_atr_pct": 0.0,
        "hedge_enabled": True,
        "hedge_trigger_drop_pct": 11.5,
        "nifty_regime_filter_enabled": False,
    })

    prices = {
        "ABB-EQ": 7400.0,
        "ABB26DECFUT": 7405.0,
        "ABB26DEC7400CE": 100.0,
        "ABB26DEC7500PE": 50.0,
        "ABB27JAN7400CE": 160.0,
        "ABB27JAN7500PE": 90.0,
    }
    mc = FakeMConnect(prices=prices, candles=_trend_candles(7400.0, 2.0, 5.0))
    calls = []

    def _reject_cur_month_ord(**kw):
        ts = kw["tradingsymbol"]
        calls.append(ts)
        if "26DEC" in ts:
            return False, "", 0.0, "RMS: Expiry week physical delivery contract restricted"
        return True, f"OID_{len(calls)}", float(kw["price"]), "OK"

    monkeypatch.setattr(eng, "place_strategy_order", _reject_cur_month_ord)
    mgr = eng.LaxmiStrategyManager(
        mc,
        cfg,
        instrument_csv=str(csv_p),
        state_file=str(tmp_path / "nxt_exp_state.json"),
        now_fn=lambda: datetime(2026, 12, 28, 10, 0, tzinfo=IST),
    )
    fut = mgr.catalog.get_current_month_future("ABB")
    ok, msg = mgr._enter_strategy_1_option("ABB", fut, "CE")
    assert ok is True, msg
    assert calls == ["ABB26DEC7400CE", "ABB27JAN7400CE"]
    pos = mgr.positions["S1:ABB"]
    assert pos["main_leg"]["tradingsymbol"] == "ABB27JAN7400CE"
    assert pos["main_leg"]["expiry"] == exp_nxt

    # When main_leg drops >= 11.5%, mirror hedge stays aligned in next month (ABB27JAN7500PE)
    prices["ABB27JAN7400CE"] = 135.0
    mgr.evaluate_once()
    assert pos["hedge_leg"] is not None
    assert pos["hedge_leg"]["tradingsymbol"] == "ABB27JAN7500PE"
    assert pos["hedge_leg"]["expiry"] == exp_nxt

    # When broker auth is blocked (AWAITING_OTP), next-month retry must NOT fire
    mgr2 = eng.LaxmiStrategyManager(
        mc,
        cfg,
        instrument_csv=str(csv_p),
        state_file=str(tmp_path / "otp_blk_state.json"),
        now_fn=lambda: datetime(2026, 12, 28, 10, 5, tzinfo=IST),
    )
    mgr2.broker_auth_state = "AWAITING_OTP"
    calls.clear()
    ok2, msg2 = mgr2._enter_strategy_1_option("ABB", fut, "PE")
    assert ok2 is False and "OTP" in msg2
    assert calls == []


def test_s3_rotational_profit_lock_and_btst_0940_margin_release(sample_csv, base_cfg, tmp_path):
    """S3 stays rotational + applies profit-lock booking, carries BTST past 15:15 EOD, reloads next day, and exits at 09:40 so margin is free for S1."""
    cfg = {
        **base_cfg,
        "defaults": {
            **base_cfg["defaults"],
            "total_capital_limit": 200000.0,
            "square_off_time": "15:15",
            "max_hold_minutes": 60,
            "min_hold_continue_profit_pct": 0.0,
        },
        "strategy_1_auto_call": {
            **base_cfg["strategy_1_auto_call"],
            "enabled": False,
        },
        "strategy_3_hedge_position": {
            "enabled": True,
            "lots": 1,
            "hedge_itm_depth": 1,
            "long_hedge_option_type": "PE",
            "short_hedge_option_type": "CE",
            "keep_original_hedge_on_rotation": True,
            "rotation_enabled": True,
            "rotation_leg": "FUTURE_ONLY",
            "rotation_mode": "LONG_SHORT_REVERSAL",
            "apply_max_hold_rule": True,
            "profit_lock": {
                "enabled": True,
                "breakeven_trigger_pct": 12.0,
                "breakeven_floor_pct": 2.0,
                "peak_trail_trigger_pct": 15.0,
                "peak_trail_keep_frac": 0.55,
            },
            "btst": {
                "enabled": True,
                "next_day_exit_time": "09:40",
                "max_overnight_days": 1,
                "disable_max_hold_rule": True,
            },
        },
    }

    prices = {
        "ABB-EQ": 7405.0,
        "ABB26DECFUT": 7430.0,
        "ABB26DEC7600PE": 400.0,  # capital = 400 * 125 = 50,000
        "ABB26DEC7200CE": 350.0,
        "ABB26DEC7400CE": 200.0,
    }
    mc = FakeMConnect(prices, candles=[])
    sim_now = [datetime(2026, 12, 28, 15, 0, tzinfo=IST)]
    state_path = str(tmp_path / "s3_btst_state.json")

    mgr = LaxmiStrategyManager(
        mc,
        cfg,
        instrument_csv=sample_csv,
        state_file=state_path,
        now_fn=lambda: sim_now[0],
        time_fn=lambda: sim_now[0].timestamp(),
    )

    # 1) Day 1 15:00 -> Enter S3 BTST via console + also S2 intraday position
    assert main.handle_console_command("long abb", mgr)
    assert main.handle_console_command("buy call abb", mgr)
    assert "S3:ABB" in mgr.positions and mgr.positions["S3:ABB"]["btst"] is True
    assert mgr.positions["S3:ABB"]["entry_date"] == "2026-12-28"
    assert mgr._current_deployed_capital() > 50000.0

    # 2) Day 1 15:15 EOD -> S2 closes cleanly, S3 BTST carries overnight!
    sim_now[0] = datetime(2026, 12, 28, 15, 15, tzinfo=IST)
    mgr.evaluate_once()
    assert mgr.eod_done_today is True
    assert "S2:ABB" not in mgr.positions
    assert "S3:ABB" in mgr.positions

    # 3) Day 2 09:05 simulated bot restart -> _load_state restores S3:ABB BTST across date boundary
    sim_now[0] = datetime(2026, 12, 29, 9, 5, tzinfo=IST)
    mgr2 = LaxmiStrategyManager(
        mc,
        cfg,
        instrument_csv=sample_csv,
        state_file=state_path,
        now_fn=lambda: sim_now[0],
        time_fn=lambda: sim_now[0].timestamp(),
    )
    assert list(mgr2.positions.keys()) == ["S3:ABB"]
    assert mgr2.positions["S3:ABB"]["btst"] is True
    assert mgr2.positions["S3:ABB"]["entry_date"] == "2026-12-28"
    s3_cap = float(mgr2.positions["S3:ABB"]["capital_deployed"])
    assert mgr2._current_deployed_capital("S3") == pytest.approx(s3_cap)
    assert mgr2._available_budget_for_strategy(cfg["strategy_1_auto_call"], "S1") == pytest.approx(200000.0 - s3_cap)

    # 4) Day 2 09:20 (>18 hrs held, slightly red -2% MTM) -> disable_max_hold_rule keeps BTST open,
    #    and bearish EMA crossover STILL rotates Future BUY -> SELL!
    sim_now[0] = datetime(2026, 12, 29, 9, 20, tzinfo=IST)
    fut_epx_1 = float(mgr2.positions["S3:ABB"]["future_leg"]["entry_price"])
    prices["ABB26DECFUT"] = round(fut_epx_1 - 8.0, 2)  # -8 * 125 = -1000 (-2% on ~50,250)
    mc.candles = _make_crossover_candles("BEARISH")
    mgr2.evaluate_once()
    assert "S3:ABB" in mgr2.positions
    assert mgr2.positions["S3:ABB"]["future_leg"]["side"] == "SELL"
    assert mgr2.positions["S3:ABB"]["hedge_leg"]["tradingsymbol"] == "ABB26DEC7600PE"

    # 5) Day 2 09:40 -> BTST square-off releases ALL margin before S1 starts at 09:45
    sim_now[0] = datetime(2026, 12, 29, 9, 40, tzinfo=IST)
    mgr2.evaluate_once()
    assert "S3:ABB" not in mgr2.positions
    assert mgr2._current_deployed_capital() == 0.0
    assert mgr2._available_budget_for_strategy(cfg["strategy_1_auto_call"], "S1") == pytest.approx(200000.0)

    # 6) Verify S3 profit-lock booking style (+15%+ peak -> 55% trail floor) & 'intra' override EOD exit
    sim_now[0] = datetime(2026, 12, 29, 10, 0, tzinfo=IST)
    prices["ABB26DECFUT"] = 7430.0
    prices["ABB26DEC7600PE"] = 400.0
    mc.candles = []
    assert main.handle_console_command("long abb", mgr2)
    assert "S3:ABB" in mgr2.positions
    cap2 = float(mgr2.positions["S3:ABB"]["capital_deployed"])
    fut_epx_2 = float(mgr2.positions["S3:ABB"]["future_leg"]["entry_price"])
    hedge_epx_2 = float(mgr2.positions["S3:ABB"]["hedge_leg"]["entry_price"])
    prices["ABB26DEC7600PE"] = hedge_epx_2  # keep hedge leg flat for clean net_pct calculation

    # Peak +20% on cap2 -> floor locks at +11.0% (20 * 0.55)
    sim_now[0] = datetime(2026, 12, 29, 10, 10, tzinfo=IST)
    prices["ABB26DECFUT"] = round(fut_epx_2 + (cap2 * 0.20) / 125.0, 2)
    mgr2.evaluate_once()
    assert mgr2.positions["S3:ABB"]["peak_profit_pct"] == pytest.approx(20.0, abs=0.2)
    assert mgr2.positions["S3:ABB"]["profit_lock_floor_pct"] == pytest.approx(11.0, abs=0.2)

    # Pull back to +10% <= +11% floor -> books out in green!
    sim_now[0] = datetime(2026, 12, 29, 10, 15, tzinfo=IST)
    prices["ABB26DECFUT"] = round(fut_epx_2 + (cap2 * 0.10) / 125.0, 2)
    pnl_before = mgr2.daily_realized_pnl
    mgr2.evaluate_once()
    assert "S3:ABB" not in mgr2.positions
    assert mgr2.daily_realized_pnl > pnl_before

    # Manual 'intra' flag disables BTST carry and squares off at 15:15 EOD
    sim_now[0] = datetime(2026, 12, 29, 14, 0, tzinfo=IST)
    prices["ABB26DECFUT"] = 7430.0
    assert main.handle_console_command("long abb intra", mgr2)
    assert mgr2.positions["S3:ABB"]["btst"] is False
    sim_now[0] = datetime(2026, 12, 29, 15, 15, tzinfo=IST)
    mgr2.evaluate_once()
    assert "S3:ABB" not in mgr2.positions


def test_s3_auto_btst_mode_with_all_guard_measures(base_cfg, tmp_path, monkeypatch):
    """Verify Option-3 Auto-BTST scanner enforces time, regime, day-loss, DTE, duplicate, %Chg, ADX/ATR, EMA, quote/budget, and EOD carry guards."""
    exp_near = "2026-12-29"   # 1 DTE on Dec 28 -> triggers <= 2 DTE guard!
    exp_next = "2027-01-28"   # 31 DTE -> safe rollover target
    csv_p = tmp_path / "inst_s3_auto.csv"
    csv_p.write_text("\n".join([
        "instrument_token,exchange_token,tradingsymbol,name,last_price,expiry,strike,tick_size,lot_size,instrument_type,segment,exchange",
        "990,990,NIFTY-EQ,NIFTY,, , ,0.05,1,EQ,NSE,NSE",
        f"99901,99901,NIFTY26DECFUT,NIFTY,,{exp_next},0,0.05,65,XX,NFO,NFO",
        "13,13,ABB-EQ,ABB INDIA LTD,, , ,0.05,1,EQ,NSE,NSE",
        f"58879,58879,ABB26DECFUT,ABB,,{exp_next},0,0.05,125,XX,NFO,NFO",
        f"70152,70152,ABB26DEC7600PE,ABB,,{exp_next},7600,0.05,125,PE,NFO,NFO",
        "14,14,HAL-EQ,HINDUSTAN AERO,, , ,0.05,1,EQ,NSE,NSE",
        f"60001,60001,HAL26DECFUT,HAL,,{exp_near},0,0.05,150,XX,NFO,NFO",
        f"60002,60002,HAL27JANFUT,HAL,,{exp_next},0,0.05,150,XX,NFO,NFO",
        f"61001,61001,HAL26DEC4100PE,HAL,,{exp_near},4100,0.05,150,PE,NFO,NFO",
        f"61002,61002,HAL27JAN4100PE,HAL,,{exp_next},4100,0.05,150,PE,NFO,NFO",
        "15,15,TCS-EQ,TCS,, , ,0.05,1,EQ,NSE,NSE",
        f"62001,62001,TCS26DECFUT,TCS,,{exp_near},0,0.05,175,XX,NFO,NFO",
        f"62002,62002,TCS26DEC3600PE,TCS,,{exp_near},3600,0.05,175,PE,NFO,NFO",
        "16,16,RELIANCE-EQ,RELIANCE,, , ,0.05,1,EQ,NSE,NSE",
        f"63001,63001,RELIANCE27JANFUT,RELIANCE,,{exp_next},0,0.05,500,XX,NFO,NFO",
        f"63002,63002,RELIANCE27JAN1300PE,RELIANCE,,{exp_next},1300,0.05,500,PE,NFO,NFO",
    ]), encoding="utf-8")

    def _mk_ohlc_trend(bullish: bool, dt_end: datetime, base: float = 4000.0, slope: float = 8.0, spread: float = 10.0):
        rows = []
        # 30 flat bars then 10 steadily expanding directional bars so ADX rises cleanly (~22-35) without exhausting
        for i in range(40):
            if i < 28:
                c = base + (2.0 if i % 2 == 0 else -2.0)
                h, l = c + spread * 0.4, c - spread * 0.4
            else:
                step = i - 27
                c = base + (step * slope if bullish else -step * slope)
                h, l = c + spread * 0.7, c - spread * 0.5
            rows.append({"dt": dt_end - timedelta(minutes=5 * (39 - i)), "open": c - 1.0, "high": h, "low": l, "close": c, "volume": 1000.0})
        df = pd.DataFrame(rows)
        df["ema_c5"] = df["close"].ewm(span=5, adjust=False).mean()
        df["ema_h14"] = df["high"].ewm(span=14, adjust=False).mean()
        df["ema_c20"] = df["close"].ewm(span=20, adjust=False).mean()
        df["ema_l14"] = df["low"].ewm(span=14, adjust=False).mean()
        return compute_wilder_adx_atr(df, period=14, slope_bars=3)

    cfg = {
        **base_cfg,
        "defaults": {
            **base_cfg["defaults"],
            "total_capital_limit": 200000.0,
            "square_off_time": "15:15",
            "max_hold_minutes": 60,
            "min_hold_continue_profit_pct": 0.0,
            "scanner": {"call_links": ["https://chartink.com/screener/btst-ce"], "put_links": ["https://chartink.com/screener/btst-pe"]},
        },
        "strategy_1_auto_call": {**base_cfg["strategy_1_auto_call"], "enabled": False},
        "strategy_3_hedge_position": {
            "enabled": True,
            "entry_mode": "AUTO_BTST",
            "lots": 1,
            "hedge_itm_depth": 1,
            "long_hedge_option_type": "PE",
            "short_hedge_option_type": "CE",
            "keep_original_hedge_on_rotation": True,
            "rotation_enabled": True,
            "max_loss_pct": 15.0,
            "max_total_capital_budget": 100000.0,
            "apply_max_hold_rule": True,
            "profit_lock": {"enabled": True, "breakeven_trigger_pct": 12.0, "breakeven_floor_pct": 2.0, "peak_trail_trigger_pct": 15.0, "peak_trail_keep_frac": 0.55},
            "btst": {
                "enabled": True,
                "next_day_exit_time": "09:40",
                "max_overnight_days": 1,
                "disable_max_hold_rule": True,
                "auto_enabled": True,
                "auto_entry_start_time": "14:55",
                "auto_entry_cutoff_time": "15:10",
                "max_open_positions": 1,
                "max_auto_entries_per_day": 1,
                "look_top_n": 5,
                "sort_by_pct_change": True,
                "nifty_regime_filter_enabled": True,
                "nifty_regime_symbol": "NIFTY",
                "nifty_fast_ema_period": 5,
                "nifty_slow_ema_period": 20,
                "nifty_bearish_buffer_pct": 0.05,
                "allow_short_btst": True,
                "require_stock_ema_alignment": True,
                "require_rising_adx": True,
                "min_entry_adx": 15.0,
                "max_entry_adx": 45.0,
                "min_entry_atr_pct": 0.15,
                "max_entry_atr_pct": 1.50,
                "min_pct_change": 0.5,
                "max_pct_change": 5.0,
                "skip_within_dte_days": 2,
                "auto_roll_near_expiry_next_month": True,
                "max_hedge_capital_per_trade": 65000.0,
                "avoid_duplicate_s1_s2_symbol": True,
                "max_day_loss_to_enter_pct": 10.0,
                "carry_only_if_mtm_above_pct": -5.0,
            },
        },
    }

    prices = {
        "NIFTY-EQ": 25500.0,
        "NIFTY26DECFUT": 25550.0,
        "ABB-EQ": 7405.0,
        "ABB26DECFUT": 7430.0,
        "ABB26DEC7600PE": 400.0,
        "HAL-EQ": 4005.0,
        "HAL26DECFUT": 4010.0,
        "HAL27JANFUT": 4025.0,
        "HAL26DEC4100PE": 180.0,
        "HAL27JAN4100PE": 220.0,  # 220 * 150 = 33,000 <= 65,000 cap!
        "TCS-EQ": 3500.0,
        "TCS26DECFUT": 3510.0,
        "TCS26DEC3600PE": 140.0,
        "RELIANCE-EQ": 1250.0,
        "RELIANCE27JANFUT": 1255.0,
        "RELIANCE27JAN1300PE": 150.0,  # 150 * 500 = 75,000 > 65,000 cap!
    }
    mc = FakeMConnect(prices)
    # Give clean bid/ask depth on HAL contracts so simulated EOD MTM stays well above -5% carry threshold
    orig_get_ohlc = mc.get_ohlc

    def _get_ohlc_with_depth(keys):
        res = orig_get_ohlc(keys).json()
        for k, d in res["data"].items():
            tsym = k.split(":", 1)[1]
            lp = float(d["last_price"])
            d["depth"] = {"bid": [{"price": lp}], "ask": [{"price": lp}]} if tsym.startswith("HAL") else {}
        return MockResp(res)

    mc.get_ohlc = _get_ohlc_with_depth
    mc.get_ltp = _get_ohlc_with_depth

    sim_now = [datetime(2026, 12, 28, 14, 40, tzinfo=IST)]
    mgr = LaxmiStrategyManager(
        mc,
        cfg,
        instrument_csv=str(csv_p),
        state_file=str(tmp_path / "s3_auto_state.json"),
        now_fn=lambda: sim_now[0],
        time_fn=lambda: sim_now[0].timestamp(),
    )

    import laxmi_strategy_engine as eng
    candle_state = {"nifty_bull": True, "hal_bull": True}

    def _fake_candles(m, exch, tok):
        if int(tok) == 99901:
            return _mk_ohlc_trend(candle_state["nifty_bull"], sim_now[0], base=25400.0, slope=10.0, spread=22.0)
        if int(tok) in (60001, 60002):
            return _mk_ohlc_trend(candle_state["hal_bull"], sim_now[0], base=3980.0, slope=10.0, spread=12.0)
        return _mk_ohlc_trend(True, sim_now[0], base=3500.0, slope=8.0, spread=10.0)

    monkeypatch.setattr(eng, "fetch_5m_candles", _fake_candles)

    # Mock Chartink returning:
    # - NIFTY (excluded index)
    # - ABB (simulated as active in S1 -> duplicate guard rejects)
    # - TCS (+1.5% but 1 DTE and no next-month rollover -> DTE guard rejects)
    # - RELIANCE (+2.0%, 31 DTE, but hedge 75k > 65k cap -> hedge cap guard rejects)
    # - HAL (if +7.5% skipped for overextension; if +1.8% and 1 DTE -> rolls to HAL27JANFUT + HAL27JAN4100PE & passes!)
    scan_rows = [
        {"nsecode": "NIFTY", "per_chg": 2.5},
        {"nsecode": "ABB", "per_chg": 3.0},
        {"nsecode": "RELIANCE", "per_chg": 2.0},
        {"nsecode": "TCS", "per_chg": 1.5},
        {"nsecode": "HAL", "per_chg": 1.8},
    ]
    monkeypatch.setattr(mgr.chartink, "fetch_screener_candidates", lambda url: list(scan_rows))

    # Guard 1: Outside window (14:40 < 14:55) blocked unless forced
    ok_early, msg_early = mgr.run_strategy_3_scan(force=False)
    assert not ok_early and "Outside Strategy 3 Auto-BTST window" in msg_early

    # Move inside Auto-BTST window (15:00)
    sim_now[0] = datetime(2026, 12, 28, 15, 0, tzinfo=IST)

    # Guard 2: Day loss guard (-12% > -10% max_day_loss_to_enter_pct) blocks fresh overnight entry
    mgr.daily_realized_pnl = -24000.0
    ok_dl, msg_dl = mgr.run_strategy_3_scan(force=False)
    assert not ok_dl and "net day P&L" in msg_dl
    mgr.daily_realized_pnl = 0.0

    # Inject S1:ABB active -> ABB rejected by duplicate S1/S2 guard
    mgr.positions["S1:ABB"] = {"id": "S1:ABB", "strategy": "S1", "symbol": "ABB", "capital_deployed": 25000.0, "realized_pnl": 0.0}

    # Guard 3: Stock counter-trend 5m EMA blocks HAL when hal_bull=False
    candle_state["hal_bull"] = False
    ok_ct, msg_ct = mgr.run_strategy_3_scan(force=False)
    assert not ok_ct and "HAL" in msg_ct
    candle_state["hal_bull"] = True

    # Guard 4: All guards pass -> picks HAL, automatically rolls near-expiry (1 DTE) to next month (HAL27JAN*)!
    ok_auto, msg_auto = mgr.run_strategy_3_scan(force=False)
    assert ok_auto is True, msg_auto
    assert "S3:HAL" in mgr.positions
    pos_hal = mgr.positions["S3:HAL"]
    assert pos_hal["btst"] is True and pos_hal["auto_btst"] is True
    assert pos_hal["future_leg"]["tradingsymbol"] == "HAL27JANFUT"
    assert pos_hal["hedge_leg"]["tradingsymbol"] == "HAL27JAN4100PE"
    assert mgr.s3_auto_entries_today == 1

    # Guard 5: Second call same day blocked by max_open_positions / max_auto_entries_per_day = 1
    ok_dup, msg_dup = mgr.run_strategy_3_scan(force=False)
    assert not ok_dup and ("max open positions" in msg_dup or "daily limit" in msg_dup)

    # Guard 6: At 15:15 EOD, S1:ABB closes while healthy S3:HAL carries overnight -> freed next day at 09:40!
    sim_now[0] = datetime(2026, 12, 28, 15, 15, tzinfo=IST)
    mgr.evaluate_once()
    assert "S1:ABB" not in mgr.positions
    assert "S3:HAL" in mgr.positions

    # Verify weak carry filter: if a BTST loses worse than carry_only_if_mtm_above_pct (-5%) BEFORE 15:15 EOD, close at EOD
    mgr.eod_done_today = False
    prices["HAL27JANFUT"] = 3980.0  # -45 * 150 = -6,750 (~ -20% on 33,000 hedge cap < -5%)
    mgr.evaluate_once()
    assert "S3:HAL" not in mgr.positions


def test_s3_all_5_recommendations_guards_and_trail_extension(base_cfg, tmp_path, monkeypatch):
    """Verify all 5 S3 improvements: Rec#1 NIFTY day move, Rec#2 20k min ticket & -8% carry, Rec#3 25x leverage guard, Rec#4 09:40 trail ext, Rec#5 Friday 0.20% guard."""
    exp_ok = "2027-01-28"
    csv_p = tmp_path / "inst_s3_5rec.csv"
    csv_p.write_text("\n".join([
        "instrument_token,exchange_token,tradingsymbol,name,last_price,expiry,strike,tick_size,lot_size,instrument_type,segment,exchange",
        "990,990,NIFTY-EQ,NIFTY,, , ,0.05,1,EQ,NSE,NSE",
        f"99901,99901,NIFTY27JANFUT,NIFTY,,{exp_ok},0,0.05,65,XX,NFO,NFO",
        "14,14,HAL-EQ,HINDUSTAN AERO,, , ,0.05,1,EQ,NSE,NSE",
        f"60002,60002,HAL27JANFUT,HAL,,{exp_ok},0,0.05,150,XX,NFO,NFO",
        f"61002,61002,HAL27JAN4100PE,HAL,,{exp_ok},4100,0.05,150,PE,NFO,NFO",
        "17,17,DABUR-EQ,DABUR,, , ,0.05,1,EQ,NSE,NSE",
        f"64001,64001,DABUR27JANFUT,DABUR,,{exp_ok},0,0.05,1250,XX,NFO,NFO",
        f"64002,64002,DABUR27JAN400PE,DABUR,,{exp_ok},400,0.05,1250,PE,NFO,NFO",
        "18,18,MARUTI-EQ,MARUTI,, , ,0.05,1,EQ,NSE,NSE",
        f"65001,65001,MARUTI27JANFUT,MARUTI,,{exp_ok},0,0.05,50,XX,NFO,NFO",
        f"65002,65002,MARUTI27JAN12200PE,MARUTI,,{exp_ok},12200,0.05,50,PE,NFO,NFO",
    ]), encoding="utf-8")

    def _mk_df(dt_end: datetime, day_open: float, close_now: float, base: float = 4000.0, slope: float = 10.0):
        rows = []
        d_str = dt_end.strftime("%Y-%m-%d")
        for i in range(40):
            if i < 28:
                c = base + (2.0 if i % 2 == 0 else -2.0)
                h, l = c + 5.0, c - 5.0
                dt_i = dt_end - timedelta(minutes=5 * (39 - i))
                if dt_i.strftime("%Y-%m-%d") == d_str:
                    # Keep prior dates distinct so today's open matches day_open cleanly
                    dt_i = dt_i - timedelta(days=1)
                o = c - 1.0
            elif i == 28:
                dt_i = datetime.combine(dt_end.date(), datetime.strptime("09:15", "%H:%M").time(), tzinfo=IST)
                o = day_open
                c = day_open + 2.0
                h, l = max(o, c) + 4.0, min(o, c) - 4.0
            else:
                step = i - 28
                dt_i = dt_end - timedelta(minutes=5 * (39 - i))
                o = day_open + (step - 1) * slope
                c = close_now if i >= 38 else (day_open + step * slope)
                h, l = max(o, c) + 6.0, min(o, c) - 4.0
            rows.append({"dt": dt_i, "open": o, "high": h, "low": l, "close": c, "volume": 1000.0})
        df = pd.DataFrame(rows)
        df["ema_c5"] = df["close"].ewm(span=5, adjust=False).mean()
        df["ema_h14"] = df["high"].ewm(span=14, adjust=False).mean()
        df["ema_c20"] = df["close"].ewm(span=20, adjust=False).mean()
        df["ema_l14"] = df["low"].ewm(span=14, adjust=False).mean()
        return compute_wilder_adx_atr(df, period=14, slope_bars=3)

    cfg = {
        **base_cfg,
        "defaults": {
            **base_cfg["defaults"],
            "total_capital_limit": 200000.0,
            "square_off_time": "15:15",
            "max_hold_minutes": 60,
            "scanner": {"call_links": ["https://chartink.com/screener/btst-ce"], "put_links": ["https://chartink.com/screener/btst-pe"]},
        },
        "strategy_1_auto_call": {**base_cfg["strategy_1_auto_call"], "enabled": False},
        "strategy_3_hedge_position": {
            "enabled": True,
            "entry_mode": "AUTO_BTST",
            "lots": 1,
            "hedge_itm_depth": 1,
            "long_hedge_option_type": "PE",
            "short_hedge_option_type": "CE",
            "keep_original_hedge_on_rotation": True,
            "rotation_enabled": True,
            "max_loss_pct": 15.0,
            "max_total_capital_budget": 100000.0,
            "profit_lock": {"enabled": True, "breakeven_trigger_pct": 20.0, "breakeven_floor_pct": 3.0, "peak_trail_trigger_pct": 25.0, "peak_trail_keep_frac": 0.55},
            "btst": {
                "enabled": True,
                "next_day_exit_time": "09:40",
                "max_overnight_days": 1,
                "disable_max_hold_rule": True,
                "auto_enabled": True,
                "auto_entry_start_time": "14:55",
                "auto_entry_cutoff_time": "15:10",
                "max_open_positions": 1,
                "max_auto_entries_per_day": 1,
                "look_top_n": 5,
                "sort_by_pct_change": True,
                "nifty_regime_filter_enabled": True,
                "nifty_regime_symbol": "NIFTY",
                "nifty_fast_ema_period": 5,
                "nifty_slow_ema_period": 20,
                "nifty_bearish_buffer_pct": 0.05,
                "require_stock_ema_alignment": True,
                "require_rising_adx": True,
                "min_entry_adx": 15.0,
                "max_entry_adx": 45.0,
                "min_entry_atr_pct": 0.15,
                "max_entry_atr_pct": 1.50,
                "min_pct_change": 0.5,
                "max_pct_change": 6.5,
                "skip_within_dte_days": 2,
                "min_hedge_capital_per_trade": 20000.0,
                "max_hedge_capital_per_trade": 50000.0,
                "max_fut_to_hedge_leverage_ratio": 25.0,
                "min_nifty_day_move_pct": 0.10,
                "friday_min_nifty_move_pct": 0.20,
                "carry_only_if_mtm_above_pct": -8.0,
                "allow_0940_trail_extension_above_pct": 35.0,
                "trail_extension_min_s1_free_budget": 150000.0,
                "trail_extension_max_exit_time": "10:00",
            },
        },
    }

    prices = {
        "NIFTY-EQ": 25000.0, "NIFTY27JANFUT": 25050.0,
        "DABUR-EQ": 395.0, "DABUR27JANFUT": 395.0, "DABUR27JAN400PE": 9.0,         # 9*1250 = Rs.11,250 (< 20k min ticket)
        "MARUTI-EQ": 12000.0, "MARUTI27JANFUT": 12000.0, "MARUTI27JAN12200PE": 420.0, # Fut 600k / Hedge 21k = 28.6x (> 25x lev)
        "HAL-EQ": 4000.0, "HAL27JANFUT": 4000.0, "HAL27JAN4100PE": 220.0,            # Hedge 33k (20k-50k), Fut 600k / 33k = 18.2x
    }
    mc = FakeMConnect(prices)
    orig_ohlc = mc.get_ohlc
    mc.get_ohlc = lambda keys: MockResp({
        "status": "success",
        "data": {k: {**v, "depth": {"bid": [{"price": v["last_price"]}], "ask": [{"price": v["last_price"]}]}} for k, v in orig_ohlc(keys).json()["data"].items()},
    })
    mc.get_ltp = mc.get_ohlc

    # Start on Friday 2026-12-18 15:00
    sim_now = [datetime(2026, 12, 18, 15, 0, tzinfo=IST)]
    mgr = LaxmiStrategyManager(
        mc, cfg, instrument_csv=str(csv_p), state_file=str(tmp_path / "s3_5rec.json"),
        now_fn=lambda: sim_now[0], time_fn=lambda: sim_now[0].timestamp(),
    )

    import laxmi_strategy_engine as eng
    nf_move = {"open": 25000.0, "close": 25035.0}  # +0.14% on Friday (< 0.20% Friday theta guard!)
    monkeypatch.setattr(
        eng, "fetch_5m_candles",
        lambda m, e, t: _mk_df(sim_now[0], nf_move["open"], nf_move["close"], base=24900.0, slope=5.0)
        if int(t) == 99901 else _mk_df(sim_now[0], 3960.0, 4050.0, base=3940.0, slope=9.0),
    )
    monkeypatch.setattr(
        mgr.chartink, "fetch_screener_candidates",
        lambda url: [{"nsecode": "DABUR", "per_chg": 2.1}, {"nsecode": "MARUTI", "per_chg": 2.0}, {"nsecode": "HAL", "per_chg": 1.8}],
    )

    # Rec #5 Friday guard: +0.14% blocked (< 0.20%)
    ok_fri, msg_fri = mgr.run_strategy_3_scan(force=False)
    assert not ok_fri and "Friday theta guard" in msg_fri

    # Move to Monday 2026-12-21 15:00: +0.05% blocked by Rec #1 (min_nifty_day_move_pct=0.10%)
    sim_now[0] = datetime(2026, 12, 21, 15, 0, tzinfo=IST)
    nf_move["close"] = 25012.5  # +0.05%
    ok_flat, msg_flat = mgr.run_strategy_3_scan(force=False)
    assert not ok_flat and "+0.10%" in msg_flat

    # Raise NIFTY move to +0.25% -> passes Rec #1!
    # DABUR rejected by Rec #2 (Rs.11,250 < Rs.20,000), MARUTI rejected by Rec #3 (28.6x > 25x), HAL passes all!
    nf_move["close"] = 25062.5  # +0.25%
    ok_go, msg_go = mgr.run_strategy_3_scan(force=False)
    assert ok_go is True, msg_go
    assert "S3:HAL" in mgr.positions

    # Rec #2 EOD carry: -6.8% stays open overnight (> -8.0% floor!)
    sim_now[0] = datetime(2026, 12, 21, 15, 15, tzinfo=IST)
    prices["HAL27JANFUT"] = 3985.0  # -15 * 150 = -2,250 (-6.8% on Rs.33,000)
    mgr.evaluate_once()
    assert "S3:HAL" in mgr.positions

    # Rec #4 Next day 09:40 -> Mega-winner (+45% MTM, floor locked +24.75%) EXTENDS past 09:40 when S1 budget free >= 1.5L!
    sim_now[0] = datetime(2026, 12, 22, 9, 35, tzinfo=IST)
    prices["HAL27JANFUT"] = 4100.0  # +100 * 150 = +15,000 (+45.45% on Rs.33,000)
    mgr.evaluate_once()
    assert mgr.positions["S3:HAL"]["profit_lock_floor_pct"] == pytest.approx(25.0, abs=0.2)

    sim_now[0] = datetime(2026, 12, 22, 9, 42, tzinfo=IST)
    mgr.evaluate_once()
    assert "S3:HAL" in mgr.positions  # Extended past 09:40 cleanly!

    # Hard ceiling 10:00 closes extended mega-winner cleanly to release margin!
    sim_now[0] = datetime(2026, 12, 22, 10, 0, tzinfo=IST)
    mgr.evaluate_once()
    assert "S3:HAL" not in mgr.positions


def test_s3_option1_multi_slot_and_halt_on_intraday_sl(base_cfg, tmp_path, monkeypatch):
    """Verify Option 1: fills 2 concurrent S3 BTST slots from free capital budget, and halt_on_intraday_sl blocks further entries after MAX_LOSS exit."""
    exp_ok = "2027-01-28"
    csv_p = tmp_path / "inst_s3_opt1.csv"
    csv_p.write_text("\n".join([
        "instrument_token,exchange_token,tradingsymbol,name,last_price,expiry,strike,tick_size,lot_size,instrument_type,segment,exchange",
        "990,990,NIFTY-EQ,NIFTY,, , ,0.05,1,EQ,NSE,NSE",
        f"99901,99901,NIFTY27JANFUT,NIFTY,,{exp_ok},0,0.05,65,XX,NFO,NFO",
        "14,14,HAL-EQ,HINDUSTAN AERO,, , ,0.05,1,EQ,NSE,NSE",
        f"60002,60002,HAL27JANFUT,HAL,,{exp_ok},0,0.05,150,XX,NFO,NFO",
        f"61002,61002,HAL27JAN4100PE,HAL,,{exp_ok},4100,0.05,150,PE,NFO,NFO",
        "13,13,ABB-EQ,ABB INDIA,, , ,0.05,1,EQ,NSE,NSE",
        f"58879,58879,ABB27JANFUT,ABB,,{exp_ok},0,0.05,125,XX,NFO,NFO",
        f"70152,70152,ABB27JAN7600PE,ABB,,{exp_ok},7600,0.05,125,PE,NFO,NFO",
        "19,19,BEL-EQ,BEL,, , ,0.05,1,EQ,NSE,NSE",
        f"66001,66001,BEL27JANFUT,BEL,,{exp_ok},0,0.05,1000,XX,NFO,NFO",
        f"66002,66002,BEL27JAN320PE,BEL,,{exp_ok},320,0.05,1000,PE,NFO,NFO",
    ]), encoding="utf-8")

    def _mk_trend(dt_end: datetime, base: float = 4000.0):
        rows = []
        for i in range(40):
            c = base + (2.0 if i % 2 == 0 else -2.0) if i < 28 else base + (i - 27) * 10.0
            rows.append({"dt": dt_end - timedelta(minutes=5 * (39 - i)), "open": c - 1.0, "high": c + 6.0, "low": c - 4.0, "close": c, "volume": 1000.0})
        df = pd.DataFrame(rows)
        df["ema_c5"] = df["close"].ewm(span=5, adjust=False).mean()
        df["ema_h14"] = df["high"].ewm(span=14, adjust=False).mean()
        df["ema_c20"] = df["close"].ewm(span=20, adjust=False).mean()
        df["ema_l14"] = df["low"].ewm(span=14, adjust=False).mean()
        return compute_wilder_adx_atr(df, period=14, slope_bars=3)

    cfg = {
        **base_cfg,
        "defaults": {**base_cfg["defaults"], "total_capital_limit": 200000.0, "square_off_time": "15:15", "scanner": {"call_links": ["https://chartink.com/screener/btst-ce"]}},
        "strategy_1_auto_call": {**base_cfg["strategy_1_auto_call"], "enabled": False},
        "strategy_3_hedge_position": {
            "enabled": True, "entry_mode": "AUTO_BTST", "lots": 1, "hedge_itm_depth": 1,
            "long_hedge_option_type": "PE", "short_hedge_option_type": "CE",
            "keep_original_hedge_on_rotation": True, "rotation_enabled": True,
            "max_loss_pct": 15.0, "max_total_capital_budget": 200000.0,
            "profit_lock": {"enabled": True, "breakeven_trigger_pct": 20.0, "breakeven_floor_pct": 3.0, "peak_trail_trigger_pct": 25.0, "peak_trail_keep_frac": 0.55},
            "btst": {
                "enabled": True, "next_day_exit_time": "09:40", "max_overnight_days": 1, "disable_max_hold_rule": True,
                "auto_enabled": True, "auto_entry_start_time": "14:55", "auto_entry_cutoff_time": "15:10",
                "max_open_positions": 2, "max_auto_entries_per_day": 3, "look_top_n": 8, "halt_on_intraday_sl": True,
                "sort_by_pct_change": True, "nifty_regime_filter_enabled": True, "nifty_regime_symbol": "NIFTY",
                "nifty_fast_ema_period": 5, "nifty_slow_ema_period": 20, "nifty_bearish_buffer_pct": 0.05,
                "require_stock_ema_alignment": True, "require_rising_adx": True,
                "min_entry_adx": 15.0, "max_entry_adx": 45.0, "min_entry_atr_pct": 0.15, "max_entry_atr_pct": 1.50,
                "min_pct_change": 0.5, "max_pct_change": 6.5, "skip_within_dte_days": 2,
                "min_hedge_capital_per_trade": 20000.0, "max_hedge_capital_per_trade": 50000.0,
                "max_fut_to_hedge_leverage_ratio": 40.0, "carry_only_if_mtm_above_pct": -8.0,
            },
        },
    }
    prices = {
        "NIFTY-EQ": 25000.0, "NIFTY27JANFUT": 25050.0,
        "HAL-EQ": 4000.0, "HAL27JANFUT": 4000.0, "HAL27JAN4100PE": 200.0,  # 30,000 cap
        "ABB-EQ": 7400.0, "ABB27JANFUT": 7400.0, "ABB27JAN7600PE": 320.0,  # 40,000 cap
        "BEL-EQ": 300.0,  "BEL27JANFUT": 300.0,  "BEL27JAN320PE": 25.0,    # 25,000 cap
    }
    mc = FakeMConnect(prices)
    orig_ohlc = mc.get_ohlc
    mc.get_ohlc = lambda keys: MockResp({
        "status": "success",
        "data": {k: {**v, "depth": {"bid": [{"price": v["last_price"]}], "ask": [{"price": v["last_price"]}]}} for k, v in orig_ohlc(keys).json()["data"].items()},
    })
    mc.get_ltp = mc.get_ohlc

    sim_now = [datetime(2026, 12, 28, 14, 55, tzinfo=IST)]
    mgr = LaxmiStrategyManager(
        mc, cfg, instrument_csv=str(csv_p), state_file=str(tmp_path / "s3_opt1.json"),
        now_fn=lambda: sim_now[0], time_fn=lambda: sim_now[0].timestamp(),
    )
    import laxmi_strategy_engine as eng
    monkeypatch.setattr(eng, "fetch_5m_candles", lambda m, e, t: _mk_trend(sim_now[0], base=25000.0 if int(t) == 99901 else 4000.0))
    monkeypatch.setattr(
        mgr.chartink, "fetch_screener_candidates",
        lambda url: [{"nsecode": "HAL", "per_chg": 2.4}, {"nsecode": "ABB", "per_chg": 1.9}, {"nsecode": "BEL", "per_chg": 1.5}],
    )

    # Single scan fills BOTH open S3 slots (HAL + ABB) up to max_open_positions=2!
    ok1, msg1 = mgr.run_strategy_3_scan(force=False)
    assert ok1 is True, msg1
    assert set(mgr.positions.keys()) == {"S3:HAL", "S3:ABB"}
    assert mgr.s3_auto_entries_today == 2

    # Simulate HAL hitting -15% MAX_LOSS intraday -> triggers s3_sl_hit_today and blocks 3rd slot BEL!
    sim_now[0] = datetime(2026, 12, 28, 15, 0, tzinfo=IST)
    prices["HAL27JANFUT"] = 3960.0  # -40 * 150 = -6,000 (-20% on Rs.30,000 -> MAX_LOSS_15PCT)
    mgr.evaluate_once()
    assert "S3:HAL" not in mgr.positions
    assert mgr.s3_sl_hit_today is True
    assert "S3:BEL" not in mgr.positions
    ok2, msg2 = mgr.run_strategy_3_scan(force=False)
    assert not ok2 and "halted" in msg2.lower()


def test_nfo_preferred_over_bfo_for_dual_listed_stocks_and_rollovers(base_cfg, tmp_path, monkeypatch):
    """Dual-listed stocks must never mix BFO expiries (e.g. 31Dec) into NFO expiries/rollovers, while SENSEX stays BFO."""
    import copy
    from datetime import date
    import laxmi_strategy_engine as eng

    csv_p = tmp_path / "inst_nfo_bfo.csv"
    csv_p.write_text(
        "\n".join([
            "instrument_token,exchange_token,tradingsymbol,name,last_price,expiry,strike,tick_size,lot_size,instrument_type,segment,exchange",
            "100,100,POLICYBZR-EQ,POLICYBZR INDIA LTD,, , ,0.05,1,EQ,NSE,NSE",
            # NFO Dec-29 & Jan-25
            "201,201,POLICYBZR26DECFUT,POLICYBZR,,2026-12-29,0,0.05,700,XX,NFO,NFO",
            "202,202,POLICYBZR27JANFUT,POLICYBZR,,2027-01-25,0,0.05,700,XX,NFO,NFO",
            "301,301,POLICYBZR26DEC1260CE,POLICYBZR,,2026-12-29,1260,0.05,700,CE,NFO,NFO",
            "302,302,POLICYBZR26DEC1280PE,POLICYBZR,,2026-12-29,1280,0.05,700,PE,NFO,NFO",
            "303,303,POLICYBZR27JAN1260CE,POLICYBZR,,2027-01-25,1260,0.05,700,CE,NFO,NFO",
            "304,304,POLICYBZR27JAN1280PE,POLICYBZR,,2027-01-25,1280,0.05,700,PE,NFO,NFO",
            # BFO Dec-31 & Jan-28 with colliding tradingsymbol AFTER NFO rows
            "401,401,POLICYBZR26DECFUT,POLICYBZR,,2026-12-31,0,0.05,700,XX,BFO,BFO",
            "402,402,POLICYBZR27JANFUT,POLICYBZR,,2027-01-28,0,0.05,700,XX,BFO,BFO",
            "501,501,POLICYBZR26DEC1260CE,POLICYBZR,,2026-12-31,1260,0.05,700,CE,BFO,BFO",
            "502,502,POLICYBZR26DEC1280PE,POLICYBZR,,2026-12-31,1280,0.05,700,PE,BFO,BFO",
            "503,503,POLICYBZR27JAN1260CE,POLICYBZR,,2027-01-28,1260,0.05,700,CE,BFO,BFO",
            "504,504,POLICYBZR27JAN1280PE,POLICYBZR,,2027-01-28,1280,0.05,700,PE,BFO,BFO",
            # Pure BFO index stays intact
            "901,901,SENSEX26DECFUT,SENSEX,,2026-12-31,0,0.20,20,XX,BFO,BFO",
            "902,902,SENSEX26DEC84000CE,SENSEX,,2026-12-31,84000,0.05,20,CE,BFO,BFO",
        ]),
        encoding="utf-8",
    )

    cat = InstrumentCatalog(str(csv_p), today=date(2026, 12, 28))
    assert cat.get_option_expiries("POLICYBZR") == ["2026-12-29", "2027-01-25"]
    assert all(r["exchange"] == "NFO" for r in cat.futures_by_name["POLICYBZR"])
    assert all(r["exchange"] == "NFO" for r in cat.options_by_name["POLICYBZR"])
    assert cat.get_by_tradingsymbol("POLICYBZR26DEC1260CE")["exchange"] == "NFO"
    assert cat.get_by_tradingsymbol("POLICYBZR26DEC1260CE")["instrument_token"] == 301
    # Pure BFO index unaffected
    assert cat.get_current_month_future("SENSEX")["exchange"] == "BFO"
    assert cat.get_option_expiries("SENSEX") == ["2026-12-31"]

    # S1 rejection fallback jumps straight from NFO 2026-12-29 to NFO 2027-01-25 (never BFO 2026-12-31)
    cfg = copy.deepcopy(base_cfg)
    cfg["defaults"]["paper_trading"] = False
    cfg["strategy_1_auto_call"].update({
        "enabled": True,
        "option_strike_order": ["ATM"],
        "next_month_fallback_on_reject": True,
        "lots_per_position": 1,
        "max_capital_per_lot": 30000.0,
        "max_capital_per_trade": 30000.0,
        "require_rising_adx": False,
        "adx_lot_scaling": False,
        "max_entry_adx": 0.0,
        "min_entry_atr_pct": 0.0,
        "hedge_enabled": True,
        "hedge_trigger_drop_pct": 11.5,
        "nifty_regime_filter_enabled": False,
    })
    prices = {
        "POLICYBZR-EQ": 1260.0,
        "POLICYBZR26DECFUT": 1262.0,
        "POLICYBZR27JANFUT": 1268.0,
        "POLICYBZR26DEC1260CE": 10.0,
        "POLICYBZR27JAN1260CE": 28.0,
        "POLICYBZR27JAN1280PE": 30.0,
    }
    mc = FakeMConnect(prices=prices, candles=_trend_candles(1260.0, 2.0, 5.0))
    order_attempts = []

    def _reject_nfo_dec(**kw):
        order_attempts.append((kw["exchange"], kw["tradingsymbol"]))
        if kw["tradingsymbol"] == "POLICYBZR26DEC1260CE":
            return False, "", 0.0, "RMS: physical settlement blocked"
        return True, f"OID_{len(order_attempts)}", float(kw["price"]), "OK"

    monkeypatch.setattr(eng, "place_strategy_order", _reject_nfo_dec)
    mgr = eng.LaxmiStrategyManager(
        mc,
        cfg,
        instrument_csv=str(csv_p),
        state_file=str(tmp_path / "nfo_bfo_state.json"),
        now_fn=lambda: datetime(2026, 12, 29, 10, 0, tzinfo=IST),
    )
    # Force catalog today to 2026-12-29 matching simulated clock
    mgr.catalog = InstrumentCatalog(str(csv_p), today=date(2026, 12, 29))

    fut = mgr.catalog.get_current_month_future("POLICYBZR")
    ok, msg = mgr._enter_strategy_1_option("POLICYBZR", fut, "CE")
    assert ok is True, msg
    assert order_attempts == [
        ("NFO", "POLICYBZR26DEC1260CE"),
        ("NFO", "POLICYBZR27JAN1260CE"),
    ]
    pos = mgr.positions["S1:POLICYBZR"]
    assert pos["main_leg"]["exchange"] == "NFO"
    assert pos["main_leg"]["expiry"] == "2027-01-25"

    # S3 Auto-BTST on 2026-12-28 (NFO Dec-29 = 1 DTE, BFO Dec-31 = 3 DTE) rolls to NFO Jan-25, never BFO Dec-31
    mgr.catalog = InstrumentCatalog(str(csv_p), today=date(2026, 12, 28))
    s3_fut, s3_hedge, _, s3_err = mgr._resolve_s3_contracts(
        "POLICYBZR", "LONG", 1260.0, "2026-12-28", is_btst=True, min_dte_days=2, allow_next_month_roll=True
    )
    assert s3_err is None
    assert s3_fut["exchange"] == "NFO" and s3_fut["expiry"] == "2027-01-25"
    assert s3_hedge["exchange"] == "NFO" and s3_hedge["expiry"] == "2027-01-25"


def test_catalog_refreshes_expiry_on_ist_day_rollover(base_cfg, tmp_path):
    """Ensure midnight IST day rollover refreshes InstrumentCatalog.today and drops newly expired contracts."""
    from datetime import date

    csv_p = tmp_path / "inst_rollover.csv"
    csv_p.write_text(
        "\n".join([
            "instrument_token,exchange_token,tradingsymbol,name,last_price,expiry,strike,tick_size,lot_size,instrument_type,segment,exchange",
            "13,13,ABB-EQ,ABB INDIA LTD,,,0,0.05,1,EQ,NSE,NSE",
            "101,101,ABB26DECFUT,ABB,,2026-12-29,0,0.05,125,XX,NFO,NFO",
            "102,102,ABB27JANFUT,ABB,,2027-01-25,0,0.05,125,XX,NFO,NFO",
            "201,201,ABB26DEC7400CE,ABB,,2026-12-29,7400,0.05,125,CE,NFO,NFO",
            "202,202,ABB27JAN7400CE,ABB,,2027-01-25,7400,0.05,125,CE,NFO,NFO",
        ]),
        encoding="utf-8",
    )
    sim_now = [datetime(2026, 12, 29, 15, 20, tzinfo=IST)]
    mgr = LaxmiStrategyManager(
        FakeMConnect({}),
        base_cfg,
        instrument_csv=str(csv_p),
        state_file=str(tmp_path / "rollover_state.json"),
        now_fn=lambda: sim_now[0],
        time_fn=lambda: sim_now[0].timestamp(),
    )
    assert mgr.catalog.today == date(2026, 12, 29)
    assert mgr.catalog.get_option_expiries("ABB") == ["2026-12-29", "2027-01-25"]

    # Roll past midnight to 2026-12-30 -> catalog reloads and drops expired 2026-12-29 contracts
    sim_now[0] = datetime(2026, 12, 30, 9, 15, tzinfo=IST)
    mgr._rollover_ist_day_if_needed(sim_now[0])
    assert mgr.catalog.today == date(2026, 12, 30)
    assert mgr.catalog.get_option_expiries("ABB") == ["2027-01-25"]
    assert mgr.catalog.get_current_month_future("ABB")["expiry"] == "2027-01-25"












def test_extract_execution_price_sell_uses_bid_minus_buffer_and_atp_helper():
    from market_utils import extract_execution_price, extract_option_atp, round_down_to_tick

    tick = {"last_price": 100.0, "depth": {"bid": [{"price": 99.0}], "ask": [{"price": 100.5}]}, "average_price": 95.0}
    # SELL under BEST_BID must NOT sit passively at best_ask (100.5); must cross below best_bid
    sell_best = extract_execution_price(tick, "SELL", "BEST_BID", tick_size=0.05, fallback_buffer_pct=0.005)
    assert sell_best == round_down_to_tick(99.0 * 0.995, 0.05)
    assert sell_best < 99.0
    # SELL under MARKETABLE_IOC also applies buffer cushion below best_bid
    sell_mkt = extract_execution_price(tick, "SELL", "MARKETABLE_IOC", tick_size=0.05, fallback_buffer_pct=0.015)
    assert sell_mkt == round_down_to_tick(99.0 * 0.985, 0.05)
    # BUY BEST_BID stays passive bid; BUY MARKETABLE_IOC crosses ask + buffer
    assert extract_execution_price(tick, "BUY", "BEST_BID", 0.05, 0.005) == 99.0
    assert extract_execution_price(tick, "BUY", "MARKETABLE_IOC", 0.05, 0.005) == 101.0

    assert extract_option_atp(tick) == 95.0
    assert extract_option_atp({"avg_price": 88.5}) == 88.5
    assert extract_option_atp({"ohlc": {"average_price": 91.2}}) == 91.2
    assert extract_option_atp({"last_price": 100.0}) == 0.0


def test_escalating_exit_ladder_partial_fills_and_transient_ioc_no_permanent_halt(sample_csv, base_cfg, tmp_path, monkeypatch):
    from market_utils import verify_order_fill_detail

    base_cfg["defaults"]["paper_trading"] = False
    base_cfg["strategy_1_auto_call"].update({"enabled": False, "hedge_enabled": False})

    prices = {"ABB-EQ": 7400.0, "ABB26DECFUT": 7410.0, "ABB26DEC7400CE": 100.0}
    mc = FakeMConnect(prices=prices)
    # verify_order_fill_detail captures partial fill even when broker status is CANCELLED
    mc.get_order_book = lambda: MockResp({
        "status": "success",
        "data": [{"order_id": "OID_P", "status": "CANCELLED", "filled_quantity": 125, "average_price": 98.5, "status_message": "IOC partial"}],
    })
    fqty, avg_px, st_msg, term = verify_order_fill_detail(mc, "OID_P", 99.0, 250)
    assert fqty == 125 and avg_px == 98.5 and term is True and st_msg.startswith("PARTIAL_FILLED:125:")

    t_now = [3000.0]
    mgr = LaxmiStrategyManager(
        mc,
        base_cfg,
        instrument_csv=sample_csv,
        state_file=str(tmp_path / "escalate.json"),
        now_fn=lambda: datetime(2027, 1, 1, 10, 15, tzinfo=IST),
        time_fn=lambda: t_now[0],
    )
    mgr.positions["S1:ABB"] = {
        "id": "S1:ABB", "strategy": "S1", "symbol": "ABB", "opt_type": "CE",
        "fut_token": 58879, "fut_symbol": "ABB26DECFUT", "lots": 2, "lot_size": 125,
        "capital_deployed": 25000.0, "realized_pnl": 0.0, "entry_ts": 2900.0, "entry_time": "10:10",
        "main_leg": {
            "exchange": "NFO", "tradingsymbol": "ABB26DEC7400CE", "token": 70131, "tick_size": 0.05,
            "opt_type": "CE", "side": "BUY", "lot_size": 125, "qty": 250, "entry_price": 100.0, "last_ltp": 100.0,
        },
        "hedge_leg": None,
    }

    # Simulate: step 1 IOC unfilled -> step 2 IOC partial fill (125 of 250) -> step 3 DAY fills remaining 125
    calls = []

    def fake_place(**kw):
        calls.append((kw["validity"], kw["quantity"], kw["price"]))
        if len(calls) == 1:
            return False, "O1", 0.0, "IOC unfilled (CANCELLED: IOC)"
        if len(calls) == 2:
            return True, "O2", 98.5, "[LIVE] SELL 250 (PARTIAL_FILLED:125:IOC)"
        return True, "O3", 98.0, "[LIVE] SELL 125 (COMPLETE)"

    import laxmi_strategy_engine as eng
    monkeypatch.setattr(eng, "place_strategy_order", fake_place)

    ok, msg = mgr.exit_position("S1:ABB", reason="SL_TEST", manual=False)
    assert ok and "S1:ABB" not in mgr.positions
    assert [c[0] for c in calls] == ["IOC", "IOC", "DAY"]
    assert [c[1] for c in calls] == [250, 250, 125]
    # Strictly descending sell limits as buffer escalates 0.5% -> 1.5% -> 2.5%
    assert calls[0][2] > calls[1][2] > calls[2][2]

    # Transient IOC unfilled must NOT permanently halt urgent auto-exits
    mgr.positions["S1:ABB"] = {
        "id": "S1:ABB", "strategy": "S1", "symbol": "ABB", "opt_type": "CE",
        "fut_token": 58879, "fut_symbol": "ABB26DECFUT", "lots": 1, "lot_size": 125,
        "capital_deployed": 12500.0, "realized_pnl": 0.0, "entry_ts": 2900.0, "entry_time": "10:10",
        "main_leg": {
            "exchange": "NFO", "tradingsymbol": "ABB26DEC7400CE", "token": 70131, "tick_size": 0.05,
            "opt_type": "CE", "side": "BUY", "lot_size": 125, "qty": 125, "entry_price": 100.0, "last_ltp": 70.0,
        },
        "hedge_leg": None,
    }
    monkeypatch.setattr(eng, "place_strategy_order", lambda **kw: (False, "OX", 0.0, "IOC unfilled (CANCELLED)"))
    for i in range(4):
        t_now[0] = 4000.0 + i * 35.0
        ok_x, _ = mgr.exit_position("S1:ABB", reason="SL_RETRY", manual=False)
        assert not ok_x
    assert mgr._auto_exit_failures["S1:ABB"]["blocked"] is False
    assert any(e.get("type") == "order.exit_retry" for e in mgr.get_events_since(0))


def test_broker_position_reconciliation_startup_and_mismatch_alert(sample_csv, base_cfg, tmp_path):
    base_cfg["defaults"]["paper_trading"] = False
    base_cfg["defaults"]["broker_reconcile_interval_seconds"] = 300
    prices = {"ABB-EQ": 7400.0, "ABB26DECFUT": 7410.0, "ABB26DEC7400CE": 100.0}
    mc = FakeMConnect(prices=prices)
    t_now = [5000.0]
    mgr = LaxmiStrategyManager(
        mc, base_cfg, instrument_csv=sample_csv, state_file=str(tmp_path / "rec.json"),
        now_fn=lambda: datetime(2027, 1, 1, 10, 30, tzinfo=IST), time_fn=lambda: t_now[0],
    )
    mgr.positions["S1:ABB"] = {
        "id": "S1:ABB", "strategy": "S1", "symbol": "ABB", "opt_type": "CE",
        "fut_token": 58879, "fut_symbol": "ABB26DECFUT", "lots": 2, "lot_size": 125,
        "capital_deployed": 25000.0, "realized_pnl": 0.0, "entry_ts": 4900.0, "entry_time": "10:25",
        "main_leg": {
            "exchange": "NFO", "tradingsymbol": "ABB26DEC7400CE", "token": 70131, "tick_size": 0.05,
            "opt_type": "CE", "side": "BUY", "lot_size": 125, "qty": 250, "entry_price": 100.0, "last_ltp": 100.0,
        },
        "hedge_leg": None,
    }

    mc.get_net_position = lambda: MockResp({"status": "success", "data": {"net": [{"exchange": "NFO", "tradingsymbol": "ABB26DEC7400CE", "net_quantity": 250}]}})
    rec_ok = mgr.reconcile_broker_positions()
    assert rec_ok["ok"] is True and rec_ok["mismatches"] == []

    # Simulate qty mismatch + untracked broker position
    mc.get_net_position = lambda: MockResp({"status": "success", "data": {"net": [
        {"exchange": "NFO", "tradingsymbol": "ABB26DEC7400CE", "net_quantity": 125},
        {"exchange": "NFO", "tradingsymbol": "HAL26DEC4000PE", "net_quantity": 150},
    ]}})
    t_now[0] += 305.0
    mgr.evaluate_once()
    assert mgr.last_reconciliation["ok"] is False
    types = {m["tradingsymbol"]: m["type"] for m in mgr.last_reconciliation["mismatches"]}
    assert types["ABB26DEC7400CE"] == "QTY_MISMATCH"
    assert types["HAL26DEC4000PE"] == "UNTRACKED_AT_BROKER"
    assert any(e.get("type") == "reconciliation.alert" for e in mgr.get_events_since(0))
    # Safe read-only reconciliation must NOT delete local state
    assert "S1:ABB" in mgr.positions


def test_s1_fixed_rs_profit_lock_replaces_pct_lock_only_on_s1(sample_csv, base_cfg, tmp_path, monkeypatch):
    import laxmi_strategy_engine as eng

    base_cfg["defaults"]["profit_lock"] = {
        "enabled": True, "breakeven_trigger_pct": 12.0, "breakeven_sl_multiplier": 1.02,
        "peak_trail_trigger_pct": 15.0, "peak_trail_keep_frac": 0.55,
    }
    base_cfg["strategy_1_auto_call"]["profit_lock"] = {
        "enabled": True, "mode": "FIXED_RS", "trigger_rs": 2000.0, "lock_floor_rs": 500.0,
    }
    prices = {"ABB-EQ": 7400.0, "ABB26DECFUT": 7410.0, "ABB26DEC7400CE": 100.0}
    mc = FakeMConnect(prices=prices)
    mgr = LaxmiStrategyManager(
        mc, base_cfg, instrument_csv=sample_csv, state_file=str(tmp_path / "s1_rslock.json"),
        now_fn=lambda: datetime(2027, 1, 1, 10, 15, tzinfo=IST),
    )
    monkeypatch.setattr(eng, "place_strategy_order", lambda **kw: (True, "OID_1", float(kw["price"]), "OK"))

    # S1: 125 qty * +Rs.20 = +Rs.2,500 (>= 2,000 triggers Rs.500 lock)
    mgr.positions["S1:ABB"] = {
        "id": "S1:ABB", "strategy": "S1", "symbol": "ABB", "opt_type": "CE",
        "fut_token": 58879, "fut_symbol": "ABB26DECFUT", "lots": 1, "lot_size": 125,
        "capital_deployed": 12500.0, "realized_pnl": 0.0, "entry_ts": 1000.0, "entry_time": "10:00",
        "main_leg": {
            "exchange": "NFO", "tradingsymbol": "ABB26DEC7400CE", "token": 70131, "tick_size": 0.05,
            "opt_type": "CE", "side": "BUY", "lot_size": 125, "qty": 125, "entry_price": 100.0, "last_ltp": 120.0,
        },
        "hedge_leg": None,
    }
    assert mgr._update_and_check_profit_lock(mgr.positions["S1:ABB"]) is False
    assert mgr.positions["S1:ABB"]["profit_lock_floor_rs"] == 500.0
    assert mgr.positions["S1:ABB"].get("runner_sl_price") is None  # % lock replaced on S1

    # Drop to +Rs.500 (104.0 * 125 - 100 * 125 = +500) -> exits on S1_PROFIT_LOCK_RS_500
    mgr.positions["S1:ABB"]["main_leg"]["last_ltp"] = 104.0
    assert mgr._update_and_check_profit_lock(mgr.positions["S1:ABB"]) is True
    assert "S1:ABB" not in mgr.positions

    # S4 must STILL use percentage defaults.profit_lock (+12% -> 1.02x BE)
    mgr.positions["S4:BANKNIFTY"] = {
        "id": "S4:BANKNIFTY", "strategy": "S4", "symbol": "BANKNIFTY", "opt_type": "CE",
        "fut_token": 0, "fut_symbol": "", "lots": 1, "lot_size": 30,
        "capital_deployed": 3000.0, "realized_pnl": 0.0, "entry_ts": 1000.0, "entry_time": "12:30",
        "main_leg": {
            "exchange": "NFO", "tradingsymbol": "BANKNIFTY26DEC62500CE", "token": 99999, "tick_size": 0.05,
            "opt_type": "CE", "side": "BUY", "lot_size": 30, "qty": 30, "entry_price": 100.0, "last_ltp": 113.0,
        },
    }
    assert mgr._update_and_check_profit_lock(mgr.positions["S4:BANKNIFTY"]) is False
    assert mgr.positions["S4:BANKNIFTY"]["runner_sl_price"] == 102.0
    assert mgr.positions["S4:BANKNIFTY"].get("profit_lock_floor_rs") is None


def test_s1_atp_option_lot_scaler_3_near_2_extended(sample_csv, base_cfg, tmp_path, monkeypatch):
    base_cfg["strategy_1_auto_call"].update({
        "atp_lot_scaling": True,
        "atp_scale_max_ext_pct": 10.0,
        "atp_scale_near_lots": 3,
        "atp_scale_extended_lots": 2,
        "max_lots_per_position": 3,
        "max_capital_per_lot": 25000.0,
    })
    prices = {"ABB-EQ": 7405.0, "ABB26DECFUT": 7410.0, "ABB26DEC7400CE": 100.0}
    mc = FakeMConnect(prices=prices)
    mgr = LaxmiStrategyManager(mc, base_cfg, instrument_csv=sample_csv, state_file=str(tmp_path / "atp.json"))
    exp = mgr.catalog.get_option_expiries("ABB")[0]

    # Case 1: px=100 vs ATP=95 (+5.3% <= +10%) -> 3 lots
    monkeypatch.setattr(mgr, "_get_live_quote", lambda exch, tsym, tok: ({"last_price": 100.0, "average_price": 95.0, "received_at": time.time()}, "WS"))
    c1, _, _, lots1 = mgr._pick_s1_contract_for_expiry("ABB", "CE", 7405.0, ["ATM"], 2, 100000.0, 25000.0, True, exp)
    assert c1 is not None and lots1 == 3

    # Case 2: px=100 vs ATP=88 (+13.6% > +10%) -> 2 lots
    monkeypatch.setattr(mgr, "_get_live_quote", lambda exch, tsym, tok: ({"last_price": 100.0, "average_price": 88.0, "received_at": time.time()}, "WS"))
    c2, _, _, lots2 = mgr._pick_s1_contract_for_expiry("ABB", "CE", 7405.0, ["ATM"], 3, 100000.0, 25000.0, True, exp)
    assert c2 is not None and lots2 == 2

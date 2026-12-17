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
    def __init__(self, prices: dict[str, float], candles: list | None = None, fail_symbol: str | None = None):
        self.prices = prices
        self.candles = candles or []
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
        return MockResp({"status": "success", "data": {"candles": self.candles}})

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


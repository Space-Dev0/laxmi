"""
laxmi_opencharts_bridge.py - HTTP/SSE Backend Bridge integrating OpenCharts with LaxmiStrategyManager.

Provides:
  - /api/opencharts/health, /symbols, /candles, /quote, /stream (SSE)
  - /api/opencharts/accounts, /positions, /orders, /closed, /positions/<id>
  - /api/opencharts/strategy-action (Chartink S1 scan, S1/S2/S3 toggles, pause/resume, paper toggle, quick trade, exit_all)
  - Static UI serving from opencharts/dist (or seamless dev proxy via Vite on :5173)

Can run attached to live `main.py` OR standalone (`uv run laxmi_opencharts_bridge.py`) in paper/Yahoo mode without OTP.
"""

from __future__ import annotations

import copy
import hmac
import json
import logging
import mimetypes
import os
import queue
import re
import threading
import time
import urllib.parse
from datetime import datetime
from http import HTTPStatus
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from zoneinfo import ZoneInfo

import pandas as pd
import requests
import yaml

from chartink_client import get_chartink_client
from market_utils import (
    CandleCache,
    compute_chart_indicators,
    compute_wilder_adx_atr,
    extract_latest_adx_atr,
    fetch_5m_candles,
    fetch_rest_quote,
)

log = logging.getLogger(__name__)
IST = ZoneInfo("Asia/Kolkata")

LIVE_ACCOUNT_ID = "00000000-0000-4000-8000-000000000001"
PAPER_ACCOUNT_ID = "00000000-0000-4000-8000-000000000002"

CORE_WATCHLIST = [
    "JSWSTEEL",
    "TITAN",
    "VOLTAS",
    "PIIND",
    "RELIANCE",
    "HDFCBANK",
    "ICICIBANK",
    "SBIN",
    "INFY",
    "TCS",
    "CIPLA",
    "BEL",
    "ABB",
    "BANDHANBNK",
    "BAJFINANCE",
    "AUBANK",
    "HAL",
    "CGPOWER",
    "DABUR",
    "HEROMOTOCO",
]

TF_TO_YAHOO: dict[str, tuple[str, str, str | None]] = {
    "1m": ("1m", "5d", None),
    "5m": ("5m", "1mo", None),
    "15m": ("15m", "1mo", None),
    "30m": ("30m", "1mo", None),
    "1h": ("60m", "3mo", None),
    "4h": ("60m", "6mo", "4h"),
    "1d": ("1d", "2y", None),
    "1w": ("1wk", "5y", None),
}

RESAMPLE_RULES: dict[str, str] = {
    "5m": "5min",
    "15m": "15min",
    "30m": "30min",
    "1h": "1h",
    "4h": "4h",
    "1d": "1D",
}


def _strip_fno_root(symbol: str) -> str:
    """Resolve an NSE equity/NIFTY index or NFO contract name back to its underlying symbol."""
    s = str(symbol or "").strip().upper()
    if s in ("NIFTY", "NIFTY50", "NIFTY 50", "^NSEI"):
        return "NIFTY"
    if s in ("BANKNIFTY", "NIFTY BANK", "^NSEBANK"):
        return "BANKNIFTY"
    m = re.match(r"^([A-Z0-9&-]+?)\d{2}[A-Z]{3}(?:FUT|\d+(?:\.\d+)?(?:CE|PE))$", s)
    if m:
        return m.group(1)
    return s


def _yahoo_ticker(root_symbol: str) -> str:
    root = _strip_fno_root(root_symbol)
    if root == "NIFTY":
        return "^NSEI"
    if root == "BANKNIFTY":
        return "^NSEBANK"
    return f"{root}.NS"


def _df_to_opencharts_candles(
    df: pd.DataFrame | None,
    limit: int | None = None,
    from_ms: int | None = None,
    to_ms: int | None = None,
) -> list[dict]:
    """Convert a DataFrame with UTC/IST `dt` + OHLCV into sorted OpenCharts Candle dicts (seconds, toMs exclusive)."""
    if df is None or df.empty or "dt" not in df.columns:
        return []
    work = df.dropna(subset=["dt", "open", "high", "low", "close"]).copy()
    if work.empty:
        return []
    dt_utc = pd.to_datetime(work["dt"], utc=True)
    work["ts_sec"] = (dt_utc.astype("int64") // 10**9).astype("int64")
    work = work.drop_duplicates(subset=["ts_sec"]).sort_values("ts_sec")

    if from_ms is not None:
        work = work[(work["ts_sec"] * 1000) >= int(from_ms)]
    if to_ms is not None:
        work = work[(work["ts_sec"] * 1000) < int(to_ms)]
    if limit is not None and int(limit) > 0:
        work = work.tail(int(limit))

    candles = []
    for row in work.itertuples(index=False):
        o, h, l, c = float(row.open), float(row.high), float(row.low), float(row.close)
        v = float(getattr(row, "volume", 0.0) or 0.0)
        if not all(pd.notna(x) for x in (o, h, l, c)):
            continue
        candles.append({
            "time": int(row.ts_sec),
            "open": round(o, 2),
            "high": round(max(h, o, c), 2),
            "low": round(min(l, o, c), 2),
            "close": round(c, 2),
            "volume": max(0.0, round(v, 2)),
        })
    return candles


def _resample_candles(df: pd.DataFrame | None, rule: str) -> pd.DataFrame | None:
    if df is None or df.empty:
        return None
    indexed = df.set_index(pd.to_datetime(df["dt"], utc=True)).sort_index()
    agg = indexed.resample(rule, label="left", closed="left").agg({
        "open": "first",
        "high": "max",
        "low": "min",
        "close": "last",
        "volume": "sum",
    }).dropna(subset=["open", "high", "low", "close"])
    if agg.empty:
        return None
    out = agg.reset_index().rename(columns={"index": "dt"})
    return out


_ORIG_BRIDGE_FETCH_5M = fetch_5m_candles


class MarketDataBridgeCache:
    """Thread-safe market data fetcher combining live mConnect feeds with Yahoo Finance fallback."""

    def __init__(self, mgr):
        self.mgr = mgr
        self._lock = threading.RLock()
        self._cache: dict[tuple[str, str, str], tuple[float, pd.DataFrame]] = {}
        self._live_candle_cache = CandleCache(refresh_seconds=15.0)

    def fetch_yahoo_df(self, root_symbol: str, yf_interval: str, yf_range: str, resample_rule: str | None = None) -> pd.DataFrame | None:
        key = (root_symbol, yf_interval, yf_range)
        ttl = 30.0 if yf_interval in ("1m", "5m", "15m", "30m", "60m") else 300.0
        now = time.time()
        with self._lock:
            cached = self._cache.get(key)
            if cached and (now - cached[0]) < ttl:
                df = cached[1]
                return _resample_candles(df, resample_rule) if resample_rule else df

        yf_sym = urllib.parse.quote(_yahoo_ticker(root_symbol), safe="^.&-")
        url = f"https://query1.finance.yahoo.com/v8/finance/chart/{yf_sym}"
        df = None
        for _ in range(2):
            try:
                resp = requests.get(
                    url,
                    params={"interval": yf_interval, "range": yf_range},
                    headers={"User-Agent": "Mozilla/5.0"},
                    timeout=12,
                )
                if resp.status_code != 200:
                    continue
                result = (resp.json().get("chart", {}).get("result") or [None])[0]
                if not result:
                    continue
                ts = result.get("timestamp") or []
                quote = (result.get("indicators", {}).get("quote") or [{}])[0]
                raw = pd.DataFrame({
                    "dt": pd.to_datetime(ts, unit="s", utc=True).tz_convert(IST),
                    "open": quote.get("open"),
                    "high": quote.get("high"),
                    "low": quote.get("low"),
                    "close": quote.get("close"),
                    "volume": quote.get("volume"),
                }).dropna(subset=["open", "high", "low", "close"])
                if not raw.empty:
                    df = raw.drop_duplicates(subset=["dt"]).sort_values("dt").reset_index(drop=True)
                    break
            except Exception as exc:
                log.debug(f"[OpenCharts] Yahoo fetch warning for {root_symbol}: {exc}")

        if df is not None and not df.empty:
            with self._lock:
                self._cache[key] = (time.time(), df)
            return _resample_candles(df, resample_rule) if resample_rule else df
        return None

    def get_candles_df(self, symbol: str, timeframe: str = "5m") -> pd.DataFrame | None:
        tf = timeframe if timeframe in TF_TO_YAHOO else "5m"
        root = _strip_fno_root(symbol)

        mc = getattr(self.mgr, "mconnect", None)
        if mc is not None and not getattr(mc, "is_offline_stub", False) and not getattr(mc, "awaiting_otp", False) and tf in RESAMPLE_RULES:
            token_ex = self._resolve_token(symbol)
            if token_ex is not None:
                exch, tok = token_ex
                if fetch_5m_candles is _ORIG_BRIDGE_FETCH_5M:
                    with self.mgr.lock:
                        tick = self.mgr.ticks_by_token.get(int(tok))
                    ws_ltp = float(tick["last_price"]) if tick and float(tick.get("last_price") or 0) > 0 else None
                    df_live = self._live_candle_cache.get_5m_candles(
                        mc,
                        exch,
                        int(tok),
                        lookback_days=5,
                        live_ltp=ws_ltp,
                        fetch_fn=fetch_5m_candles,
                    )
                else:
                    df_live = fetch_5m_candles(mc, exch, tok, lookback_days=5)
                if df_live is not None and not df_live.empty:
                    df_tf = df_live if tf == "5m" else _resample_candles(df_live, RESAMPLE_RULES[tf])
                    if df_tf is not None and not df_tf.empty:
                        return df_tf

        yf_int, yf_rng, res_rule = TF_TO_YAHOO[tf]
        return self.fetch_yahoo_df(root, yf_int, yf_rng, res_rule)

    def get_candles(
        self,
        symbol: str,
        timeframe: str = "5m",
        limit: int | None = 300,
        from_ms: int | None = None,
        to_ms: int | None = None,
    ) -> list[dict]:
        df = self.get_candles_df(symbol, timeframe=timeframe)
        return _df_to_opencharts_candles(df, limit=limit, from_ms=from_ms, to_ms=to_ms)

    def _resolve_token(self, symbol: str) -> tuple[str, int] | None:
        sym = str(symbol or "").strip().upper()
        cat = self.mgr.catalog
        if sym in cat.eq_by_symbol:
            eq = cat.eq_by_symbol[sym]
            return eq.get("exchange", "NSE"), int(eq["instrument_token"])
        fut = cat.get_current_month_future(_strip_fno_root(sym))
        if fut and _strip_fno_root(sym) == sym:
            return fut.get("exchange", "NFO"), int(fut["instrument_token"])
        by_ts = cat.get_by_tradingsymbol(sym) if hasattr(cat, "get_by_tradingsymbol") else None
        if by_ts:
            return by_ts.get("exchange", "NFO"), int(by_ts["instrument_token"])
        return None

    def get_quote(self, symbol: str) -> dict | None:
        sym = str(symbol or "").strip().upper()
        tick_sz = self.get_tick_size(sym)
        tok_ex = self._resolve_token(sym)
        if tok_ex is not None and not getattr(self.mgr.mconnect, "is_offline_stub", False):
            exch, tok = tok_ex
            with self.mgr.lock:
                tick = self.mgr.ticks_by_token.get(tok)
            if not tick:
                tick = fetch_rest_quote(self.mgr.mconnect, exch, sym)
            if tick and float(tick.get("last_price") or 0) > 0:
                ltp = float(tick["last_price"])
                depth = tick.get("depth") or {}
                buys = depth.get("buy") or []
                sells = depth.get("sell") or []
                bid = float(buys[0].get("price") or 0) if buys and float(buys[0].get("price") or 0) > 0 else ltp
                ask = float(sells[0].get("price") or 0) if sells and float(sells[0].get("price") or 0) > 0 else round(ltp + tick_sz, 2)
                return {"symbol": sym, "bid": bid, "ask": ask, "timestamp": int(time.time() * 1000)}

        bars = self.get_candles(sym, "5m", limit=1)
        if bars:
            last = float(bars[-1]["close"])
            return {
                "symbol": sym,
                "bid": round(last, 2),
                "ask": round(last + tick_sz, 2),
                "timestamp": int(time.time() * 1000),
            }
        return None

    def get_tick_size(self, symbol: str) -> float:
        sym = str(symbol or "").strip().upper()
        cat = self.mgr.catalog
        if hasattr(cat, "get_by_tradingsymbol"):
            by_ts = cat.get_by_tradingsymbol(sym)
            if by_ts and float(by_ts.get("tick_size") or 0.0) > 0:
                return float(by_ts["tick_size"])
        fut = cat.get_current_month_future(_strip_fno_root(sym))
        if fut:
            return float(fut.get("tick_size") or 0.05)
        return 0.05

    def compute_nifty_regime_snapshot(self) -> dict:
        with self.mgr.lock:
            existing = dict(getattr(self.mgr, "s1_nifty_regime", {}) or {})
        if existing.get("opt_type"):
            return existing
        df = self.fetch_yahoo_df("NIFTY", "5m", "5d")
        if df is None or len(df) < 26:
            return existing
        s1_cfg = self.mgr.s1_cfg
        fast_p = int(s1_cfg.get("nifty_fast_ema_period", 5))
        slow_p = int(s1_cfg.get("nifty_slow_ema_period", 25))
        buf_frac = float(s1_cfg.get("nifty_bearish_buffer_pct", 0.05)) / 100.0
        df = compute_wilder_adx_atr(df, period=14, slope_bars=3)
        ema_f = float(df["close"].ewm(span=fast_p, adjust=False).mean().iloc[-1])
        ema_s = float(df["close"].ewm(span=slow_p, adjust=False).mean().iloc[-1])
        metrics = extract_latest_adx_atr(df, period=14, slope_bars=3) or {}
        if ema_f > ema_s:
            opt = "CE"
        elif ema_f < ema_s * (1.0 - buf_frac):
            opt = "PE"
        else:
            opt = "NEUTRAL"
        return {
            "symbol": "NIFTY",
            "opt_type": opt,
            "ema_fast": round(ema_f, 2),
            "ema_slow": round(ema_s, 2),
            "adx14": metrics.get("adx14"),
            "atr14_pct": metrics.get("atr14_pct"),
            "updated_at": datetime.now(tz=IST).strftime("%H:%M:%S"),
        }


class _DummyResponse:
    def __init__(self, payload: dict):
        self._payload = payload

    def json(self) -> dict:
        return self._payload


class OfflineMConnect:
    """Offline/paper-mode mConnect stub backed by Yahoo 5m data so OpenCharts runs standalone without OTP."""

    is_offline_stub = True
    awaiting_otp = False

    def __init__(self, config: dict):
        self.config = config
        self._cache = MarketDataBridgeCache(self)
        self.catalog = None
        self.s1_cfg = config.get("strategy_1_auto_call", {})
        self.mconnect = self
        self.lock = threading.RLock()
        self.ticks_by_token: dict = {}

    def attach_catalog(self, catalog) -> None:
        self.catalog = catalog

    def _quote_for_key(self, key: str) -> dict | None:
        exch, _, tsym = key.partition(":")
        root = _strip_fno_root(tsym)
        bars = self._cache.fetch_yahoo_df(root, "5m", "5d")
        if bars is None or bars.empty:
            return None
        spot = float(bars["close"].iloc[-1])
        is_opt = bool(re.search(r"(?:CE|PE)$", tsym))
        px = round(max(5.0, spot * 0.022), 2) if is_opt else round(spot, 2)
        return {
            "last_price": px,
            "depth": {
                "buy": [{"price": round(px, 2), "quantity": 500}],
                "sell": [{"price": round(px + 0.05, 2), "quantity": 500}],
            },
            "ohlc": {"open": px, "high": px, "low": px, "close": px},
            "timestamp": datetime.now(tz=IST).strftime("%Y-%m-%d %H:%M:%S"),
        }

    def get_ohlc(self, keys: list[str]) -> _DummyResponse:
        data = {}
        for k in keys:
            q = self._quote_for_key(k)
            if q:
                data[k] = q
        return _DummyResponse({"status": "success", "data": data})

    def get_ltp(self, keys: list[str]) -> _DummyResponse:
        return self.get_ohlc(keys)

    def get_historical_chart(self, exchange: str, token: str, interval: str, from_dt: str, to_dt: str) -> _DummyResponse:
        root = "NIFTY"
        if self.catalog is not None:
            c = self.catalog.by_token.get(int(token)) if str(token).isdigit() else None
            if c:
                root = c.get("name") or c.get("symbol") or "NIFTY"
        df = self._cache.fetch_yahoo_df(root, "5m", "5d")
        candles = []
        if df is not None and not df.empty:
            for r in df.itertuples(index=False):
                candles.append([r.dt.isoformat(), float(r.open), float(r.high), float(r.low), float(r.close), float(r.volume or 0)])
        return _DummyResponse({"status": "success", "data": {"candles": candles}})

    def get_intraday_chart(self, seg_id: str, token: str, interval: str) -> _DummyResponse:
        return _DummyResponse({"status": "success", "data": {"candles": []}})

    def place_order(self, *args, **kwargs) -> _DummyResponse:
        return _DummyResponse({"status": "success", "data": {"order_id": f"OFFLINE-{int(time.time())}"}})


def create_standalone_manager(config_path: str = "config.yaml", instrument_csv: str = "instrument_master.csv"):
    """Boot LaxmiStrategyManager in safe PAPER standalone mode for local OpenCharts UI testing."""
    from laxmi_strategy_engine import LaxmiStrategyManager

    with open(config_path, "r", encoding="utf-8") as f:
        cfg = yaml.safe_load(f) or {}
    cfg = copy.deepcopy(cfg)
    local_path = os.environ.get("LAXMI_CONFIG_LOCAL", "config.local.yaml")
    if os.path.exists(local_path):
        with open(local_path, "r", encoding="utf-8") as f:
            local_cfg = yaml.safe_load(f) or {}
        for k, v in local_cfg.items():
            if isinstance(v, dict) and isinstance(cfg.get(k), dict):
                cfg[k].update(v)
            else:
                cfg[k] = v
    cfg.setdefault("defaults", {})["paper_trading"] = True
    if cfg.get("chartink_auth", {}).get("enabled"):
        get_chartink_client(cfg)
    stub = OfflineMConnect(cfg)
    mgr = LaxmiStrategyManager(stub, cfg, instrument_csv=instrument_csv)
    stub.attach_catalog(mgr.catalog)
    return mgr


class LaxmiOpenChartsBridge:
    """Thread-safe HTTP + SSE bridge connecting OpenCharts to LaxmiStrategyManager."""

    def __init__(
        self,
        mgr,
        host: str = "127.0.0.1",
        port: int = 8787,
        static_dir: str | None = None,
        api_token: str | None = None,
        auth_handlers: dict | None = None,
    ):
        self.mgr = mgr
        self.host = host
        self.port = int(port)
        self.static_dir = static_dir or os.path.join(os.path.dirname(os.path.abspath(__file__)), "opencharts", "dist")
        self.api_token = (api_token if api_token is not None else os.environ.get("LAXMI_API_TOKEN", "")).strip() or None
        self.auth_handlers = auth_handlers or {}
        self.market_cache = MarketDataBridgeCache(mgr)
        self._server: ThreadingHTTPServer | None = None
        self._thread: threading.Thread | None = None

    def is_authorized(self, headers, qs: dict) -> bool:
        if not self.api_token:
            return True
        auth_hdr = str(headers.get("Authorization") or "").strip()
        if auth_hdr.lower().startswith("bearer "):
            tok = auth_hdr[7:].strip()
            if hmac.compare_digest(tok, self.api_token):
                return True
        x_tok = str(headers.get("X-Laxmi-Token") or "").strip()
        if x_tok and hmac.compare_digest(x_tok, self.api_token):
            return True
        q_tok = str((qs.get("token") or [""])[0]).strip()
        if q_tok and hmac.compare_digest(q_tok, self.api_token):
            return True
        return False

    def get_symbols_payload(self) -> list[dict]:
        syms: dict[str, dict] = {}
        cat = self.mgr.catalog

        def _add_symbol(sym_id: str, display: str, category: str, contract_size: int, tick_size: float) -> None:
            if sym_id in syms:
                return
            syms[sym_id] = {
                "id": sym_id,
                "name": sym_id,
                "displayName": display,
                "category": category,
                "contractSize": int(contract_size),
                "tickSize": float(tick_size),
                "tickValue": float(tick_size),
                "marginPercent": 100.0 if category == "EQUITIES" else 20.0,
                "maxLeverage": 5,
                "commission": 0.0,
                "swapLong": 0.0,
                "swapShort": 0.0,
                "tradingHoursStart": "09:15",
                "tradingHoursEnd": "15:30",
                "isActive": True,
            }

        _add_symbol("NIFTY", "NIFTY 50 Index", "INDICES", 75, 0.05)

        extra_watch: list[str] = []
        with self.mgr.lock:
            for pos in self.mgr.positions.values():
                extra_watch.append(pos["symbol"])
                for leg_k in ("main_leg", "hedge_leg", "future_leg"):
                    leg = pos.get(leg_k)
                    if leg:
                        _add_symbol(
                            leg["tradingsymbol"],
                            f"{pos['strategy']} {leg['tradingsymbol']}",
                            "FUTURES" if leg_k == "future_leg" else "OPTIONS",
                            int(leg.get("lot_size") or leg.get("qty") or 1),
                            float(leg.get("tick_size") or 0.05),
                        )
            extra_watch.extend(getattr(self.mgr, "s1_last_scan_candidates", []) or [])

        for sym in list(dict.fromkeys([*extra_watch, *CORE_WATCHLIST])):
            fut = cat.get_current_month_future(sym)
            if fut:
                _add_symbol(
                    sym,
                    f"{sym} ({fut['tradingsymbol']})",
                    "FUTURES",
                    int(fut.get("lot_size") or 1),
                    float(fut.get("tick_size") or 0.05),
                )
            elif sym in cat.eq_by_symbol:
                eq = cat.eq_by_symbol[sym]
                _add_symbol(sym, f"{sym} NSE", "EQUITIES", 1, float(eq.get("tick_size") or 0.05))

        return list(syms.values())

    def get_accounts_payload(self) -> list[dict]:
        st = self.mgr.get_status()
        is_paper = st["mode"] == "PAPER"
        acc_id = PAPER_ACCOUNT_ID if is_paper else LIVE_ACCOUNT_ID
        base_bal = float(self.mgr.s1_cfg.get("max_capital_per_lot", 25000.0)) * float(
            self.mgr.s1_cfg.get("lots_per_position", 3)
        ) * float(self.mgr.s1_cfg.get("max_open_positions", 2))
        margin_used = 0.0
        with self.mgr.lock:
            for pos in self.mgr.positions.values():
                for leg_k in ("main_leg", "hedge_leg", "future_leg"):
                    leg = pos.get(leg_k)
                    if leg:
                        margin_used += float(leg["entry_price"]) * int(leg["qty"])
        realized = float(st["daily_realized_pnl"])
        unrealized = float(st["unrealized_pnl"])
        balance = round(base_bal + realized, 2)
        equity = round(balance + unrealized, 2)
        now_iso = datetime.now(tz=IST).isoformat()
        return [{
            "id": acc_id,
            "userId": "laxmi-trader",
            "templateId": "laxmi-s1-s2-s3",
            "label": f"Laxmi Bot ({st['mode']})",
            "status": "LOSS_CAP_REACHED" if st["daily_loss_cap_reached"] else ("PAUSED" if st["paused"] else "ACTIVE"),
            "balance": balance,
            "equity": equity,
            "margin": round(margin_used, 2),
            "freeMargin": round(max(0.0, equity - margin_used), 2),
            "phase": "LIVE" if not is_paper else "PAPER",
            "startDate": now_iso,
            "createdAt": now_iso,
            "updatedAt": now_iso,
            "isHftMode": False,
            "template": {
                "name": "Laxmi Multi-Strategy (S1+S2+S3)",
                "startingBalance": round(base_bal, 2),
                "instrumentType": "FUTURES",
            },
        }]

    def get_positions_payload(self) -> list[dict]:
        is_paper = self.mgr.paper_trading
        acc_id = PAPER_ACCOUNT_ID if is_paper else LIVE_ACCOUNT_ID
        rows: list[dict] = []
        with self.mgr.lock:
            for pid, pos in self.mgr.positions.items():
                opened_iso = datetime.now(tz=IST).isoformat()
                for leg_k in ("main_leg", "hedge_leg", "future_leg"):
                    leg = pos.get(leg_k)
                    if not leg:
                        continue
                    ltp = float(leg.get("last_ltp") or leg["entry_price"])
                    qty = int(leg["qty"])
                    entry_px = float(leg["entry_price"])
                    side = "LONG" if leg["side"] == "BUY" else "SHORT"
                    upnl = (ltp - entry_px) * qty if side == "LONG" else (entry_px - ltp) * qty
                    rows.append({
                        "id": f"{pid}::{leg_k}",
                        "accountId": acc_id,
                        "symbolName": leg["tradingsymbol"],
                        "side": side,
                        "quantity": qty,
                        "entryPrice": round(entry_px, 2),
                        "currentPrice": round(ltp, 2),
                        "unrealizedPnl": round(upnl, 2),
                        "margin": round(entry_px * qty, 2),
                        "contractSize": 1,
                        "openedAt": opened_iso,
                        "takeProfit": None,
                        "stopLoss": float(pos.get("runner_sl_price")) if pos.get("runner_sl_price") and leg_k == "main_leg" else None,
                    })
        return rows

    def get_orders_payload(self) -> list[dict]:
        is_paper = self.mgr.paper_trading
        acc_id = PAPER_ACCOUNT_ID if is_paper else LIVE_ACCOUNT_ID
        with self.mgr.lock:
            raw = list(getattr(self.mgr, "recent_orders_log", []) or [])
        return [{**o, "accountId": acc_id} for o in raw]

    def get_closed_payload(self, page: int = 1, page_size: int = 50) -> dict:
        is_paper = self.mgr.paper_trading
        acc_id = PAPER_ACCOUNT_ID if is_paper else LIVE_ACCOUNT_ID
        with self.mgr.lock:
            raw = list(getattr(self.mgr, "closed_trades_log", []) or [])
        total = len(raw)
        start = max(0, (page - 1) * page_size)
        chunk = [{**c, "accountId": acc_id, "commission": 0.0, "swap": 0.0} for c in raw[start:start + page_size]]
        return {
            "data": chunk,
            "total": total,
            "page": page,
            "pageSize": page_size,
            "totalPages": max(1, (total + page_size - 1) // page_size),
        }

    def get_health_payload(self) -> dict:
        st = self.mgr.get_status()
        regime = self.market_cache.compute_nifty_regime_snapshot()
        running_syms = ["NIFTY"]
        for p in st.get("positions", []):
            sym = _strip_fno_root(p.get("symbol", ""))
            if sym and sym not in running_syms:
                running_syms.append(sym)
        return {
            **st,
            "s1_nifty_regime": regime,
            "s1_last_scan_candidates": st.get("s1_last_scan_candidates", []),
            "s1_last_scan_time": st.get("s1_last_scan_time"),
            "running_symbols": running_syms,
            "server_time_ist": datetime.now(tz=IST).isoformat(),
            "auth_required": bool(self.api_token),
        }

    def get_chart_bundle_payload(
        self,
        symbol: str,
        timeframe: str = "5m",
        limit: int = 200,
    ) -> dict:
        root = _strip_fno_root(symbol)
        df = self.market_cache.get_candles_df(symbol, timeframe=timeframe)
        candles = _df_to_opencharts_candles(df, limit=limit)
        slow_p = int(self.mgr.s1_cfg.get("nifty_slow_ema_period", 25)) if root == "NIFTY" else 20
        indicators_full = compute_chart_indicators(df, slow_ema_period=slow_p)
        if limit and len(indicators_full["times"]) > limit:
            slice_idx = len(indicators_full["times"]) - limit
            indicators = {k: v[slice_idx:] for k, v in indicators_full.items()}
        else:
            indicators = indicators_full

        markers = self.mgr.get_trade_markers(root) if hasattr(self.mgr, "get_trade_markers") else []
        if candles:
            min_t = candles[0]["time"]
            markers = [m for m in markers if int(m.get("time") or 0) >= min_t - 3600]

        active_pos = None
        with self.mgr.lock:
            for p in self.mgr.positions.values():
                if _strip_fno_root(p.get("symbol", "")) == root:
                    active_pos = {
                        "id": p["id"],
                        "strategy": p["strategy"],
                        "symbol": p["symbol"],
                        "entry_time": p.get("entry_time"),
                        "lots": int(p.get("lots") or 1),
                        "runner_sl_price": p.get("runner_sl_price"),
                        "realized_pnl": round(float(p.get("realized_pnl", 0.0)), 2),
                    }
                    break

        return {
            "symbol": symbol.upper(),
            "rootSymbol": root,
            "timeframe": timeframe,
            "candles": candles,
            "indicators": indicators,
            "markers": markers,
            "quote": self.market_cache.get_quote(symbol),
            "activePosition": active_pos,
        }

    def handle_auth_action(self, action: str, body: dict) -> tuple[bool, dict]:
        act = action.lower().strip()
        if act == "status":
            return True, {
                "broker_auth_state": getattr(self.mgr, "broker_auth_state", "UNKNOWN"),
                "broker_auth_error": getattr(self.mgr, "broker_auth_error", None),
                "paper_trading": bool(self.mgr.paper_trading),
            }
        if act == "request-otp":
            fn = self.auth_handlers.get("request_otp")
            if not fn:
                return False, {"error": "OTP request handler not configured in this mode."}
            ok, msg = fn()
            return ok, {"ok": ok, "message": msg, "broker_auth_state": getattr(self.mgr, "broker_auth_state", "UNKNOWN")}
        if act == "verify-otp":
            fn = self.auth_handlers.get("verify_otp")
            if not fn:
                return False, {"error": "OTP verification handler not configured in this mode."}
            otp = str(body.get("otp") or "").strip()
            mode = str(body.get("mode") or "otp").strip().lower()
            if not otp:
                return False, {"error": "OTP / TOTP value is required."}
            ok, msg = fn(otp, mode=mode)
            return ok, {"ok": ok, "message": msg, "broker_auth_state": getattr(self.mgr, "broker_auth_state", "UNKNOWN")}
        if act == "chartink-cookie":
            cookie = str(body.get("ci_session") or "").strip()
            if not cookie:
                return False, {"error": "ci_session cookie value is required."}
            if "ci_session=" in cookie:
                cookie = cookie.split("ci_session=")[-1].split(";")[0].strip()
            self.mgr.chartink.set_ci_session(cookie)
            return True, {"ok": True, "message": "Chartink ci_session cookie updated."}
        return False, {"error": f"Unknown auth action: {action}"}

    def handle_place_order(self, body: dict) -> tuple[bool, dict]:
        sym = _strip_fno_root(body.get("symbol", ""))
        side = str(body.get("side", "BUY")).upper()
        qty_raw = float(body.get("quantity") or 1)
        lots = max(1, int(round(qty_raw)))
        strategy_mode = str(body.get("strategyMode") or "S2_OPTION").upper()

        if sym in ("NIFTY", "BANKNIFTY"):
            return False, {"error": f"{sym} index cannot be traded directly via Strategy 2/3; pick an F&O stock (e.g. JSWSTEEL, ABB, RELIANCE)."}

        if strategy_mode == "S3_HEDGE":
            direction = "LONG" if side == "BUY" else "SHORT"
            ok, msg = self.mgr.enter_hedge_position(sym, direction, lots=lots)
        else:
            opt_type = "CE" if side == "BUY" else "PE"
            ok, msg = self.mgr.enter_manual_option(sym, opt_type, lots=lots)

        if not ok:
            return False, {"error": msg}

        now_iso = datetime.now(tz=IST).isoformat()
        acc_id = PAPER_ACCOUNT_ID if self.mgr.paper_trading else LIVE_ACCOUNT_ID
        orders = self.get_orders_payload()
        order = orders[0] if orders else {
            "id": f"ord-{int(time.time() * 1000)}",
            "accountId": acc_id,
            "symbolName": sym,
            "side": side,
            "type": str(body.get("type") or "MARKET"),
            "quantity": lots,
            "price": None,
            "stopPrice": None,
            "takeProfit": None,
            "stopLoss": None,
            "status": "FILLED",
            "filledQuantity": lots,
            "avgFillPrice": None,
            "comment": msg,
            "createdAt": now_iso,
            "updatedAt": now_iso,
        }
        return True, {"order": order, "message": msg}

    def handle_close_position(self, pos_id: str) -> tuple[bool, str]:
        decoded = urllib.parse.unquote(pos_id)
        base_pid = decoded.split("::", 1)[0]
        target = base_pid.split(":", 1)[1] if ":" in base_pid else base_pid
        return self.mgr.exit_position(target, reason="OPENCHARTS_CLOSE")

    def handle_strategy_action(self, body: dict) -> tuple[bool, str]:
        action = str(body.get("action") or "").lower().strip()
        if action == "scan":
            return self.mgr.run_strategy_1_scan(force=True)
        if action == "pause":
            self.mgr.paused = True
            return True, "Bot paused."
        if action == "resume":
            self.mgr.paused = False
            return True, "Bot resumed."
        if action == "paper":
            self.mgr.paper_trading = bool(body.get("enabled", True))
            return True, f"Mode set to {'PAPER' if self.mgr.paper_trading else 'LIVE'}."
        if action in ("enable", "disable"):
            return self.mgr.set_strategy_enabled(str(body.get("target") or "all"), enabled=(action == "enable"))
        if action == "exit_all":
            return self.mgr.exit_position("ALL", reason="OPENCHARTS_EXIT_ALL")
        if action == "quick_trade":
            cmd = str(body.get("command") or "").lower().strip()
            sym = _strip_fno_root(body.get("symbol") or "")
            lots = int(body.get("lots")) if body.get("lots") else None
            if cmd == "buy_call":
                return self.mgr.enter_manual_option(sym, "CE", lots=lots)
            if cmd == "buy_put":
                return self.mgr.enter_manual_option(sym, "PE", lots=lots)
            if cmd == "long":
                return self.mgr.enter_hedge_position(sym, "LONG", lots=lots)
            if cmd == "short":
                return self.mgr.enter_hedge_position(sym, "SHORT", lots=lots)
            return False, f"Unknown quick_trade command: {cmd}"
        return False, f"Unsupported action: {action}"

    def make_handler(self):
        bridge = self

        class BridgeHandler(BaseHTTPRequestHandler):
            protocol_version = "HTTP/1.1"

            def log_message(self, format: str, *args) -> None:
                log.debug("[OpenCharts HTTP] " + (format % args))

            def _send_json(self, code: int, payload: object) -> None:
                raw = json.dumps(payload).encode("utf-8")
                self.send_response(code)
                self.send_header("Content-Type", "application/json; charset=utf-8")
                self.send_header("Content-Length", str(len(raw)))
                self.send_header("Cache-Control", "no-store")
                self.end_headers()
                self.wfile.write(raw)

            def _read_json(self) -> dict:
                clen = int(self.headers.get("Content-Length") or 0)
                if clen <= 0:
                    return {}
                raw = self.rfile.read(clen)
                try:
                    return json.loads(raw.decode("utf-8"))
                except Exception:
                    return {}

            def do_OPTIONS(self) -> None:
                self.send_response(HTTPStatus.NO_CONTENT)
                self.send_header("Access-Control-Allow-Origin", "*")
                self.send_header("Access-Control-Allow-Methods", "GET, POST, DELETE, OPTIONS")
                self.send_header("Access-Control-Allow-Headers", "Content-Type, Authorization, X-Laxmi-Token")
                self.send_header("Content-Length", "0")
                self.end_headers()

            def _require_auth(self, qs: dict) -> bool:
                if bridge.is_authorized(self.headers, qs):
                    return True
                self._send_json(401, {"error": "Unauthorized: valid Bearer token required."})
                return False

            def do_GET(self) -> None:
                parsed = urllib.parse.urlparse(self.path)
                path = parsed.path
                qs = urllib.parse.parse_qs(parsed.query)

                if path == "/api/healthz":
                    return self._send_json(200, {"ok": True, "server_time_ist": datetime.now(tz=IST).isoformat()})

                if path.startswith("/api/opencharts/"):
                    if not self._require_auth(qs):
                        return

                if path == "/api/opencharts/health":
                    return self._send_json(200, bridge.get_health_payload())
                if path == "/api/opencharts/symbols":
                    return self._send_json(200, bridge.get_symbols_payload())
                if path == "/api/opencharts/candles":
                    sym = (qs.get("symbol") or ["NIFTY"])[0]
                    tf = (qs.get("timeframe") or ["5m"])[0]
                    lim_s = (qs.get("limit") or ["300"])[0]
                    from_s = (qs.get("fromMs") or [None])[0]
                    to_s = (qs.get("toMs") or [None])[0]
                    candles = bridge.market_cache.get_candles(
                        sym,
                        timeframe=tf,
                        limit=int(lim_s) if lim_s else 300,
                        from_ms=int(from_s) if from_s else None,
                        to_ms=int(to_s) if to_s else None,
                    )
                    return self._send_json(200, candles)
                if path == "/api/opencharts/chart-bundle":
                    sym = (qs.get("symbol") or ["NIFTY"])[0]
                    tf = (qs.get("timeframe") or ["5m"])[0]
                    lim_s = (qs.get("limit") or ["200"])[0]
                    return self._send_json(
                        200,
                        bridge.get_chart_bundle_payload(sym, timeframe=tf, limit=int(lim_s) if lim_s else 200),
                    )
                if path == "/api/opencharts/markers":
                    sym = (qs.get("symbol") or [None])[0]
                    markers = bridge.mgr.get_trade_markers(sym) if hasattr(bridge.mgr, "get_trade_markers") else []
                    return self._send_json(200, markers)
                if path == "/api/opencharts/events":
                    since_id = int((qs.get("since_id") or ["0"])[0] or 0)
                    events = bridge.mgr.get_events_since(since_id) if hasattr(bridge.mgr, "get_events_since") else []
                    return self._send_json(200, {"events": events, "latest_event_id": bridge.get_health_payload().get("latest_event_id", 0)})
                if path == "/api/opencharts/config":
                    cfg = bridge.mgr.get_editable_config() if hasattr(bridge.mgr, "get_editable_config") else {}
                    return self._send_json(200, cfg)
                if path == "/api/opencharts/auth/status":
                    ok, res = bridge.handle_auth_action("status", {})
                    return self._send_json(200 if ok else 400, res)
                if path == "/api/opencharts/quote":
                    sym = (qs.get("symbol") or ["NIFTY"])[0]
                    q = bridge.market_cache.get_quote(sym)
                    return self._send_json(200, q)
                if path == "/api/opencharts/accounts":
                    return self._send_json(200, bridge.get_accounts_payload())
                if path == "/api/opencharts/positions":
                    return self._send_json(200, bridge.get_positions_payload())
                if path == "/api/opencharts/orders":
                    return self._send_json(200, bridge.get_orders_payload())
                if path == "/api/opencharts/closed":
                    page = int((qs.get("page") or ["1"])[0])
                    return self._send_json(200, bridge.get_closed_payload(page=page))
                if path == "/api/opencharts/stream":
                    return self._serve_sse(qs)

                return self._serve_static(path)

            def do_POST(self) -> None:
                parsed = urllib.parse.urlparse(self.path)
                path = parsed.path
                qs = urllib.parse.parse_qs(parsed.query)
                if path.startswith("/api/opencharts/") and not self._require_auth(qs):
                    return
                body = self._read_json()

                if path == "/api/opencharts/orders":
                    ok, res = bridge.handle_place_order(body)
                    return self._send_json(200 if ok else 400, res)
                if path == "/api/opencharts/strategy-action":
                    ok, msg = bridge.handle_strategy_action(body)
                    return self._send_json(200 if ok else 400, {"ok": ok, "message": msg, "health": bridge.get_health_payload()})
                if path == "/api/opencharts/config":
                    ok, msg, cfg = bridge.mgr.update_editable_config(body)
                    return self._send_json(200 if ok else 400, {"ok": ok, "message": msg, "config": cfg, "health": bridge.get_health_payload()})
                if path.startswith("/api/opencharts/auth/"):
                    act = path[len("/api/opencharts/auth/"):]
                    ok, res = bridge.handle_auth_action(act, body)
                    return self._send_json(200 if ok else 400, res)
                return self._send_json(404, {"error": f"Unknown endpoint {path}"})

            def do_DELETE(self) -> None:
                parsed = urllib.parse.urlparse(self.path)
                path = parsed.path
                qs = urllib.parse.parse_qs(parsed.query)
                if path.startswith("/api/opencharts/") and not self._require_auth(qs):
                    return
                if path == "/api/opencharts/positions":
                    ok, msg = bridge.mgr.exit_position("ALL", reason="OPENCHARTS_CLOSE_ALL")
                    return self._send_json(200 if ok else 400, {"ok": ok, "message": msg})
                if path.startswith("/api/opencharts/positions/"):
                    pid = path[len("/api/opencharts/positions/"):]
                    ok, msg = bridge.handle_close_position(pid)
                    return self._send_json(200 if ok else 400, {"ok": ok, "message": msg})
                return self._send_json(404, {"error": f"Unknown DELETE endpoint {path}"})

            def _serve_sse(self, qs: dict) -> None:
                sym_csv = (qs.get("symbols") or ["NIFTY"])[0]
                watched = [s.strip().upper() for s in sym_csv.split(",") if s.strip()][:8] or ["NIFTY"]
                watched_roots = {_strip_fno_root(s) for s in watched}
                self.send_response(200)
                self.send_header("Content-Type", "text/event-stream")
                self.send_header("Cache-Control", "no-cache")
                self.send_header("Connection", "keep-alive")
                self.send_header("X-Accel-Buffering", "no")
                self.end_headers()

                sub_q = bridge.mgr.subscribe_events() if hasattr(bridge.mgr, "subscribe_events") else None
                last_sig = ""
                last_snapshot_ts = 0.0
                last_keepalive_ts = time.time()
                try:
                    # Immediate initial snapshot
                    pos = bridge.get_positions_payload()
                    acc = bridge.get_accounts_payload()[0]
                    last_sig = json.dumps(pos, sort_keys=True)
                    snap = json.dumps({"type": "snapshot", "positions": pos, "account": acc})
                    self.wfile.write(f"data: {snap}\n\n".encode("utf-8"))
                    self.wfile.flush()

                    while True:
                        ev = None
                        if sub_q is not None:
                            try:
                                ev = sub_q.get(timeout=1.5)
                            except queue.Empty:
                                ev = None
                        else:
                            time.sleep(1.0)

                        if ev is not None:
                            etype = ev.get("type")
                            if etype == "tick":
                                sym_u = str(ev.get("symbol") or "").upper()
                                if sym_u not in watched and _strip_fno_root(sym_u) not in watched_roots:
                                    ev = None
                            if ev is not None:
                                eid = ev.get("id")
                                frame = f"id: {eid}\n" if eid is not None else ""
                                frame += f"data: {json.dumps(ev)}\n\n"
                                self.wfile.write(frame.encode("utf-8"))
                                self.wfile.flush()

                        now = time.time()
                        # Refresh position/account snapshot every 3s (only builds payload from cached ticks)
                        if (now - last_snapshot_ts) >= 3.0:
                            last_snapshot_ts = now
                            pos = bridge.get_positions_payload()
                            sig = json.dumps(pos, sort_keys=True)
                            if sig != last_sig:
                                last_sig = sig
                                acc = bridge.get_accounts_payload()[0]
                                snap = json.dumps({"type": "snapshot", "positions": pos, "account": acc})
                                self.wfile.write(f"data: {snap}\n\n".encode("utf-8"))
                                self.wfile.flush()

                        if (now - last_keepalive_ts) >= 15.0:
                            last_keepalive_ts = now
                            self.wfile.write(b": keepalive\n\n")
                            self.wfile.flush()
                except (BrokenPipeError, ConnectionResetError, ConnectionAbortedError, OSError):
                    return
                finally:
                    if sub_q is not None and hasattr(bridge.mgr, "unsubscribe_events"):
                        bridge.mgr.unsubscribe_events(sub_q)

            def _serve_static(self, url_path: str) -> None:
                root = os.path.abspath(bridge.static_dir)
                if not os.path.isdir(root):
                    return self._send_json(
                        404,
                        {"error": "OpenCharts UI build not found in opencharts/dist. Run 'npm run dev' in opencharts/ or 'npm run build'."},
                    )
                rel = url_path.lstrip("/") or "index.html"
                full = os.path.abspath(os.path.join(root, rel))
                if not full.startswith(root) or not os.path.isfile(full):
                    full = os.path.join(root, "index.html")
                ctype, _ = mimetypes.guess_type(full)
                with open(full, "rb") as f:
                    data = f.read()
                self.send_response(200)
                self.send_header("Content-Type", ctype or "application/octet-stream")
                self.send_header("Content-Length", str(len(data)))
                self.end_headers()
                self.wfile.write(data)

        return BridgeHandler

    def start(self, blocking: bool = False) -> None:
        if self._server is not None:
            return
        self._server = ThreadingHTTPServer((self.host, self.port), self.make_handler())
        url = f"http://{self.host}:{self.port}"
        log.info(f"[OpenCharts] Bridge listening at {url}")
        if blocking:
            try:
                self._server.serve_forever()
            except KeyboardInterrupt:
                self.stop()
        else:
            self._thread = threading.Thread(target=self._server.serve_forever, daemon=True, name="OpenChartsBridge")
            self._thread.start()

    def stop(self) -> None:
        if self._server is not None:
            self._server.shutdown()
            self._server.server_close()
            self._server = None


if __name__ == "__main__":
    logging.basicConfig(level=logging.INFO, format="%(asctime)s - %(levelname)s - %(message)s")
    host = os.environ.get("LAXMI_OPENCHARTS_HOST", "127.0.0.1")
    port = int(os.environ.get("LAXMI_OPENCHARTS_PORT", "8787"))
    manager = create_standalone_manager()
    bridge = LaxmiOpenChartsBridge(manager, host=host, port=port)
    print(f">> [OpenCharts Standalone Bridge (PAPER)] Running at http://{host}:{port}")
    bridge.start(blocking=True)

"""
market_utils.py - Shared quote checks, 5-min EMA crossover engine, and order execution helpers.
"""

import logging
import math
import threading
import time
from datetime import datetime, timedelta
from decimal import Decimal, ROUND_FLOOR, ROUND_HALF_UP
from zoneinfo import ZoneInfo
import pandas as pd

log = logging.getLogger(__name__)
IST = ZoneInfo("Asia/Kolkata")


def map_product(product_type: str, exchange: str) -> str:
    """Map user-facing product ('INVEST' / 'MIS') to broker API product codes."""
    p = str(product_type or "INVEST").strip().upper()
    ex = str(exchange or "NFO").strip().upper()
    if p == "INVEST":
        return "CNC" if ex in ("NSE", "BSE") else "NRML"
    if p in ("NRML", "CNC", "MIS", "MTF"):
        return p
    return "NRML" if ex == "NFO" else "CNC"


def round_to_tick(price: float, tick_size: float = 0.05) -> float:
    """Round price cleanly to the contract's exact tick_size using Decimal arithmetic."""
    tick_val = float(tick_size) if tick_size and float(tick_size) > 0 else 0.05
    d_tick = Decimal(str(tick_val))
    d_price = Decimal(str(round(float(price), 6)))
    steps = (d_price / d_tick).quantize(Decimal("1"), rounding=ROUND_HALF_UP)
    res = steps * d_tick
    if res < d_tick:
        res = d_tick
    return float(round(res, 2))


def round_down_to_tick(price: float, tick_size: float = 0.05) -> float:
    """Round price down to the contract's exact tick_size (conservative floor for marketable SELLs)."""
    tick_val = float(tick_size) if tick_size and float(tick_size) > 0 else 0.05
    d_tick = Decimal(str(tick_val))
    d_price = Decimal(str(round(float(price), 6)))
    steps = (d_price / d_tick).quantize(Decimal("1"), rounding=ROUND_FLOOR)
    res = steps * d_tick
    if res < d_tick:
        res = d_tick
    return float(round(res, 2))


def extract_option_atp(tick: dict | None) -> float:
    """Extract Average Traded Price (ATP / VWAP) from broker quote/ticker payload if available."""
    if not isinstance(tick, dict):
        return 0.0
    for key in ("average_price", "average_traded_price", "avg_price", "atp", "ATP"):
        val = tick.get(key)
        try:
            fval = float(val or 0.0)
            if fval > 0:
                return fval
        except (TypeError, ValueError):
            continue
    ohlc = tick.get("ohlc")
    if isinstance(ohlc, dict):
        for key in ("average_price", "avg_price", "atp"):
            val = ohlc.get(key)
            try:
                fval = float(val or 0.0)
                if fval > 0:
                    return fval
            except (TypeError, ValueError):
                continue
    return 0.0


def parse_tick_timestamp(ts_str: str | None) -> float | None:
    """Parse mStock ticker timestamp string into epoch seconds."""
    if not ts_str:
        return None
    for fmt in ("%Y-%m-%dT%I:%M:%S%p", "%Y-%m-%d %H:%M:%S", "%Y-%m-%dT%H:%M:%S%z"):
        try:
            dt = datetime.strptime(str(ts_str), fmt)
            if dt.tzinfo is None:
                dt = dt.replace(tzinfo=IST)
            return dt.timestamp()
        except ValueError:
            continue
    return None


def validate_quote_guard(
    tick: dict | None,
    max_spread_pct: float = 2.0,
    max_ltp_age_seconds: float = 100.0,
) -> tuple[bool, str]:
    """
    Validate bid-ask spread and LTP freshness when market depth / timestamp are available.
    Returns (is_valid, reason).
    """
    if not tick:
        return False, "No live quote available"

    ltp = float(tick.get("last_price") or 0.0)
    if ltp <= 0:
        return False, "Invalid LTP <= 0"

    # Freshness check
    ts_val = tick.get("received_at") or parse_tick_timestamp(tick.get("last_traded_timestamp"))
    if ts_val is not None:
        age = time.time() - float(ts_val)
        if age > max_ltp_age_seconds:
            return False, f"Stale quote (age={age:.1f}s > {max_ltp_age_seconds}s)"

    # Bid-Ask spread check from WebSocket full depth (if populated)
    depth = tick.get("depth")
    if isinstance(depth, dict):
        bids = depth.get("bid") or []
        asks = depth.get("ask") or []
        best_bid = float(bids[0].get("price", 0.0)) if bids else 0.0
        best_ask = float(asks[0].get("price", 0.0)) if asks else 0.0
        if best_bid > 0 and best_ask > 0:
            spread_pct = ((best_ask - best_bid) / best_bid) * 100.0
            if spread_pct > max_spread_pct:
                return False, f"Wide spread {spread_pct:.2f}% > {max_spread_pct:.2f}% (bid={best_bid}, ask={best_ask})"

    return True, "OK"


def extract_execution_price(
    tick: dict,
    side: str,
    order_price_type: str = "BEST_BID",
    tick_size: float = 0.05,
    fallback_buffer_pct: float = 0.005,
) -> float:
    """
    Determine limit price for entry/exit execution:
      - BUY + BEST_BID        : best_bid (passive entry bid when available)
      - BUY + MARKETABLE_IOC  : best_ask * (1 + buffer) (cross spread with cushion)
      - SELL (any mode)       : best_bid * (1 - buffer) rounded down to tick (never passive best_ask under IOC)
    """
    ltp = float(tick.get("last_price") or 0.0)
    depth = tick.get("depth") if isinstance(tick.get("depth"), dict) else {}
    bids = depth.get("bid") or []
    asks = depth.get("ask") or []
    best_bid = float(bids[0].get("price", 0.0)) if bids else 0.0
    best_ask = float(asks[0].get("price", 0.0)) if asks else 0.0

    side = side.upper()
    mode = str(order_price_type).upper()
    buf = max(0.0, float(fallback_buffer_pct or 0.0))

    if side == "SELL":
        base_px = best_bid if best_bid > 0 else ltp
        return round_down_to_tick(base_px * (1.0 - buf), tick_size)

    if mode == "BEST_BID" and best_bid > 0:
        return round_to_tick(best_bid, tick_size)
    if mode == "MARKETABLE_IOC":
        base_px = best_ask if best_ask > 0 else ltp
        return round_to_tick(base_px * (1.0 + buf), tick_size)

    return round_to_tick(ltp * (1.0 + buf), tick_size)


def fetch_rest_quote(mconnect, exchange: str, tradingsymbol: str) -> dict | None:
    """Fetch snapshot quote via REST get_ohlc/get_ltp when WebSocket tick is not yet cached."""
    key = f"{exchange}:{tradingsymbol}"
    try:
        resp = mconnect.get_ohlc([key])
        js = resp.json() if hasattr(resp, "json") else resp
        data = (js or {}).get("data", {})
        if key in data and "last_price" in data[key]:
            item = dict(data[key])
            item["received_at"] = time.time()
            return item
    except Exception as e:
        log.debug(f"get_ohlc fallback error for {key}: {e}")

    try:
        resp = mconnect.get_ltp([key])
        js = resp.json() if hasattr(resp, "json") else resp
        data = (js or {}).get("data", {})
        if key in data and "last_price" in data[key]:
            item = dict(data[key])
            item["received_at"] = time.time()
            return item
    except Exception as e:
        log.error(f"REST quote fetch failed for {key}: {e}")
    return None


def _parse_candle_rows(raw_candles: list) -> list[dict]:
    rows = []
    for c in raw_candles or []:
        if len(c) < 5:
            continue
        ts_str = str(c[0])
        # Handle "+05" short offset from intraday_chart vs "+05:30"
        if ts_str.endswith("+05"):
            ts_str = ts_str + ":30"
        try:
            dt = pd.to_datetime(ts_str)
            if dt.tzinfo is None:
                dt = dt.tz_localize(IST)
            else:
                dt = dt.tz_convert(IST)
            rows.append({
                "dt": dt,
                "open": float(c[1]),
                "high": float(c[2]),
                "low": float(c[3]),
                "close": float(c[4]),
                "volume": float(c[5]) if len(c) > 5 else 0.0,
            })
        except Exception:
            continue
    return rows


def fetch_5m_candles(mconnect, exchange: str, token: int, lookback_days: int = 5) -> pd.DataFrame | None:
    """
    Fetch historical + today's intraday 5m candles from mStock, sort ascending,
    and compute rotation EMAs: EMA(C,5), EMA(H,14), EMA(C,20), EMA(L,14).
    """
    now = datetime.now(tz=IST)
    to_dt = now.strftime("%Y-%m-%d %H:%M:%S")
    from_dt = (now - timedelta(days=lookback_days)).strftime("%Y-%m-%d %H:%M:%S")

    rows = []
    try:
        r_hist = mconnect.get_historical_chart(exchange, str(token), "5minute", from_dt, to_dt)
        js = r_hist.json() if hasattr(r_hist, "json") else r_hist
        rows.extend(_parse_candle_rows((js or {}).get("data", {}).get("candles", [])))
    except Exception as e:
        log.debug(f"Historical chart fetch warning for {exchange}:{token}: {e}")

    seg_id = {"NSE": "1", "NFO": "2", "CDS": "3", "BSE": "4", "BFO": "5"}.get(exchange.upper(), "2")
    try:
        r_intra = mconnect.get_intraday_chart(seg_id, str(token), "5minute")
        js = r_intra.json() if hasattr(r_intra, "json") else r_intra
        rows.extend(_parse_candle_rows((js or {}).get("data", {}).get("candles", [])))
    except Exception as e:
        log.debug(f"Intraday chart fetch warning for {exchange}:{token}: {e}")

    if not rows:
        return None

    df = pd.DataFrame(rows).drop_duplicates(subset=["dt"]).sort_values("dt").reset_index(drop=True)
    if len(df) < 22:
        return None

    df["ema_c5"] = df["close"].ewm(span=5, adjust=False).mean()
    df["ema_h14"] = df["high"].ewm(span=14, adjust=False).mean()
    df["ema_c20"] = df["close"].ewm(span=20, adjust=False).mean()
    df["ema_l14"] = df["low"].ewm(span=14, adjust=False).mean()
    return compute_wilder_adx_atr(df, period=14, slope_bars=3)


class CandleCache:
    """
    Thread-safe 5m candle cache aligned to 5-minute bar boundaries.
    Prevents redundant historical+intraday REST round-trips on every 5s monitor tick,
    and optionally folds live WebSocket LTP into the current forming 5m candle.
    """

    def __init__(self, refresh_seconds: float = 20.0):
        self.refresh_seconds = max(5.0, float(refresh_seconds))
        self._lock = threading.RLock()
        self._entries: dict[tuple[str, int, int], tuple[float, int, pd.DataFrame]] = {}

    @staticmethod
    def _bar_bucket(now_ts: float) -> int:
        return int(now_ts // 300)

    def get_5m_candles(
        self,
        mconnect,
        exchange: str,
        token: int,
        lookback_days: int = 5,
        live_ltp: float | None = None,
        fetch_fn=None,
    ) -> pd.DataFrame | None:
        key = (str(exchange).upper(), int(token), int(lookback_days))
        now_ts = time.time()
        cur_bucket = self._bar_bucket(now_ts)
        fn = fetch_fn or fetch_5m_candles

        with self._lock:
            cached = self._entries.get(key)
            if cached is not None:
                fetched_at, cached_bucket, df = cached
                # Keep cache within same 5m bar (with small 2s grace after bar roll) and within refresh TTL
                bar_elapsed = now_ts - (cur_bucket * 300)
                same_bar = (cached_bucket == cur_bucket) or (bar_elapsed < 2.5)
                if same_bar and (now_ts - fetched_at) < self.refresh_seconds:
                    out = df
                    if live_ltp and live_ltp > 0 and not out.empty:
                        out = self._apply_live_ltp(out, float(live_ltp))
                    return out

        df_new = fn(mconnect, exchange, token, lookback_days=lookback_days) if fetch_fn is None else fn(mconnect, exchange, token)
        if df_new is not None and not df_new.empty:
            with self._lock:
                self._entries[key] = (time.time(), cur_bucket, df_new)
            if live_ltp and live_ltp > 0:
                return self._apply_live_ltp(df_new, float(live_ltp))
        return df_new

    @staticmethod
    def _apply_live_ltp(df: pd.DataFrame, ltp: float) -> pd.DataFrame:
        out = df.copy()
        idx = out.index[-1]
        out.at[idx, "close"] = ltp
        if ltp > float(out.at[idx, "high"]):
            out.at[idx, "high"] = ltp
        if ltp < float(out.at[idx, "low"]):
            out.at[idx, "low"] = ltp
        return out

    def clear(self) -> None:
        with self._lock:
            self._entries.clear()


def compute_chart_indicators(df: pd.DataFrame | None, slow_ema_period: int = 20) -> dict[str, list]:
    """
    Compute exact bot indicator series aligned to candle timestamps (epoch seconds).
    Returns dict with keys: times, ema_c5, ema_h14, ema_c20, ema_l14, ema_slow, adx14, atr14_pct.
    """
    empty = {
        "times": [],
        "ema_c5": [],
        "ema_h14": [],
        "ema_c20": [],
        "ema_l14": [],
        "ema_slow": [],
        "adx14": [],
        "atr14_pct": [],
    }
    if df is None or df.empty or "dt" not in df.columns:
        return empty

    work = df.dropna(subset=["dt", "open", "high", "low", "close"]).copy()
    if work.empty:
        return empty

    dt_utc = pd.to_datetime(work["dt"], utc=True)
    work["ts_sec"] = (dt_utc.astype("int64") // 10**9).astype("int64")
    work = work.drop_duplicates(subset=["ts_sec"]).sort_values("ts_sec").reset_index(drop=True)

    work["ema_c5"] = work["close"].ewm(span=5, adjust=False).mean()
    work["ema_h14"] = work["high"].ewm(span=14, adjust=False).mean()
    work["ema_c20"] = work["close"].ewm(span=20, adjust=False).mean()
    work["ema_l14"] = work["low"].ewm(span=14, adjust=False).mean()
    sp = max(2, int(slow_ema_period))
    work["ema_slow"] = work["close"].ewm(span=sp, adjust=False).mean()
    work = compute_wilder_adx_atr(work, period=14, slope_bars=3)

    return {
        "times": [int(v) for v in work["ts_sec"].tolist()],
        "ema_c5": [round(float(v), 2) for v in work["ema_c5"].tolist()],
        "ema_h14": [round(float(v), 2) for v in work["ema_h14"].tolist()],
        "ema_c20": [round(float(v), 2) for v in work["ema_c20"].tolist()],
        "ema_l14": [round(float(v), 2) for v in work["ema_l14"].tolist()],
        "ema_slow": [round(float(v), 2) for v in work["ema_slow"].tolist()],
        "adx14": [round(float(v), 2) for v in work["adx14"].tolist()],
        "atr14_pct": [round(float(v), 4) for v in work["atr14_pct"].tolist()],
    }


def compute_wilder_adx_atr(
    df: pd.DataFrame,
    period: int = 14,
    slope_bars: int = 3,
) -> pd.DataFrame:
    """
    Append Wilder-smoothed ATR(period), ATR% of close, ADX(period), DI+/DI-,
    and ADX slope over the last `slope_bars` candles.
    """
    if df is None or df.empty:
        return df

    out = df.copy()
    p = max(2, int(period))
    sb = max(1, int(slope_bars))
    slope_col = f"adx{p}_slope{sb}"

    prev_c = out["close"].shift(1)
    tr = pd.concat(
        [
            out["high"] - out["low"],
            (out["high"] - prev_c).abs(),
            (out["low"] - prev_c).abs(),
        ],
        axis=1,
    ).max(axis=1)
    alpha = 1.0 / p
    atr = tr.ewm(alpha=alpha, adjust=False).mean()

    up = out["high"].diff()
    down = -out["low"].diff()
    plus_dm = up.where((up > down) & (up > 0), 0.0).fillna(0.0)
    minus_dm = down.where((down > up) & (down > 0), 0.0).fillna(0.0)

    atr_nz = atr.replace(0.0, float("nan"))
    plus_di = 100.0 * plus_dm.ewm(alpha=alpha, adjust=False).mean() / atr_nz
    minus_di = 100.0 * minus_dm.ewm(alpha=alpha, adjust=False).mean() / atr_nz
    di_sum = (plus_di + minus_di).replace(0.0, float("nan"))
    dx = 100.0 * (plus_di - minus_di).abs() / di_sum
    adx = dx.ewm(alpha=alpha, adjust=False).mean().fillna(0.0)

    out[f"atr{p}"] = atr.fillna(0.0)
    out[f"atr{p}_pct"] = ((out[f"atr{p}"] / out["close"].replace(0.0, float("nan"))) * 100.0).fillna(0.0)
    out[f"plus_di{p}"] = plus_di.fillna(0.0)
    out[f"minus_di{p}"] = minus_di.fillna(0.0)
    out[f"adx{p}"] = adx
    out[slope_col] = (adx - adx.shift(sb)).fillna(0.0)
    return out


def extract_latest_adx_atr(
    df: pd.DataFrame | None,
    period: int = 14,
    slope_bars: int = 3,
) -> dict | None:
    """
    Read ADX, ADX slope, and ATR% from the last completed 5m candle (iloc[-2]).
    Returns None if fewer than 3 candles exist or required OHLC history is insufficient.
    """
    if df is None or len(df) < 3:
        return None

    p = max(2, int(period))
    sb = max(1, int(slope_bars))
    adx_col = f"adx{p}"
    atr_pct_col = f"atr{p}_pct"
    slope_col = f"adx{p}_slope{sb}"

    has_precomputed = {adx_col, atr_pct_col, slope_col}.issubset(df.columns)
    work = df
    if not has_precomputed:
        if not {"high", "low", "close"}.issubset(df.columns) or len(df) < p + sb + 1:
            return None
        work = compute_wilder_adx_atr(df, period=p, slope_bars=sb)

    row = work.iloc[-2]
    return {
        "adx14": float(row[adx_col]),
        "atr14_pct": float(row[atr_pct_col]),
        "adx14_slope": float(row[slope_col]),
        "atr14": float(row[f"atr{p}"]) if f"atr{p}" in work.columns else 0.0,
    }


def evaluate_ema_crossover(
    df: pd.DataFrame,
    confirm_mode: str = "FIRST_MET",
) -> tuple[str | None, str, str]:
    """
    Check the last completed 5m candle (iloc[-2] vs iloc[-3]) for crossover signals:
      - FIRST_MET  : EMA(Close,5) crosses EMA(H,14), EMA(C,20), or EMA(L,14)
      - H14_OR_L14 : EMA(Close,5) crosses EMA(H,14) or EMA(L,14)
      - C20_OR_L14 : EMA(Close,5) crosses EMA(C,20) or EMA(L,14)
      - L14_ONLY   : EMA(Close,5) crosses EMA(L,14)
      - H14_ONLY   : EMA(Close,5) crosses EMA(H,14)
      - H14_AND_C20: requires EMA(Close,5) past both EMA(H,14) and EMA(C,20) on crossover
    Returns (direction, reason, candle_time_iso).
    """
    if df is None or len(df) < 3:
        return None, "", ""

    prev_row = df.iloc[-3]
    curr_row = df.iloc[-2]
    bar_ts = curr_row["dt"].isoformat()
    mode = str(confirm_mode or "FIRST_MET").strip().upper()

    if mode == "C20_OR_L14":
        refs = [("ema_c20", "EMA(C,20)"), ("ema_l14", "EMA(L,14)")]
    elif mode == "H14_OR_L14":
        refs = [("ema_h14", "EMA(H,14)"), ("ema_l14", "EMA(L,14)")]
    elif mode == "L14_ONLY":
        refs = [("ema_l14", "EMA(L,14)")]
    elif mode == "H14_ONLY":
        refs = [("ema_h14", "EMA(H,14)")]
    else:
        refs = [
            ("ema_h14", "EMA(H,14)"),
            ("ema_c20", "EMA(C,20)"),
            ("ema_l14", "EMA(L,14)"),
        ]

    bear_hits = []
    bull_hits = []
    for col, label in refs:
        p_fast, c_fast = prev_row["ema_c5"], curr_row["ema_c5"]
        p_slow, c_slow = prev_row[col], curr_row[col]
        if p_fast >= p_slow and c_fast < c_slow:
            bear_hits.append(label)
        elif p_fast <= p_slow and c_fast > c_slow:
            bull_hits.append(label)

    direction = None
    reason = ""
    if bear_hits and not bull_hits:
        direction, reason = "BEARISH", f"Cross below {'/'.join(bear_hits)}"
    elif bull_hits and not bear_hits:
        direction, reason = "BULLISH", f"Cross above {'/'.join(bull_hits)}"
    elif bear_hits and bull_hits:
        direction = "BEARISH" if curr_row["close"] < prev_row["close"] else "BULLISH"
        hits = bear_hits if direction == "BEARISH" else bull_hits
        verb = "below" if direction == "BEARISH" else "above"
        reason = f"Cross {verb} {'/'.join(hits)}"

    if direction and mode == "H14_AND_C20":
        c5 = curr_row["ema_c5"]
        if direction == "BEARISH" and not (c5 < curr_row["ema_h14"] and c5 < curr_row["ema_c20"]):
            return None, "", bar_ts
        if direction == "BULLISH" and not (c5 > curr_row["ema_h14"] and c5 > curr_row["ema_c20"]):
            return None, "", bar_ts

    return direction, reason, bar_ts


def evaluate_ema_regime(
    df: pd.DataFrame,
    fast_period: int = 5,
    slow_period: int = 20,
    bearish_buffer_pct: float = 0.0,
) -> tuple[str | None, float, float, str]:
    """
    Compare fast vs slow EMA on the last completed 5m candle (iloc[-2]).
      - BULLISH if ema_fast > ema_slow
      - BEARISH if ema_fast < ema_slow * (1 - bearish_buffer_pct / 100)
    Returns (direction ['BULLISH'|'BEARISH'|None], fast_ema, slow_ema, candle_time_iso).
    """
    if df is None or len(df) < 3:
        return None, 0.0, 0.0, ""

    if int(fast_period) == 5 and "ema_c5" in df.columns:
        fast_series = df["ema_c5"]
    else:
        fast_series = df["close"].ewm(span=int(fast_period), adjust=False).mean()

    if int(slow_period) == 20 and "ema_c20" in df.columns:
        slow_series = df["ema_c20"]
    else:
        slow_series = df["close"].ewm(span=int(slow_period), adjust=False).mean()

    ema_fast = float(fast_series.iloc[-2])
    ema_slow = float(slow_series.iloc[-2])
    bar_ts = df.iloc[-2]["dt"].isoformat()
    bear_thresh = ema_slow * (1.0 - max(0.0, float(bearish_buffer_pct or 0.0)) / 100.0)

    if ema_fast > ema_slow:
        return "BULLISH", ema_fast, ema_slow, bar_ts
    if ema_fast < bear_thresh:
        return "BEARISH", ema_fast, ema_slow, bar_ts
    return None, ema_fast, ema_slow, bar_ts


def evaluate_30m_base_breakout(
    df: pd.DataFrame | None,
    max_base_range_pct: float | None = 0.35,
    min_bars_in_30m: int = 4,
) -> dict | None:
    """
    Evaluate previous completed 30m NSE bar (09:15-aligned) vs latest completed 5m candle (iloc[-2]):
      - Consolidation base: prev 30m range% ((H-L)/C * 100) <= max_base_range_pct
      - CE signal: is_base and 5m close > (prev30m_H + prev30m_C) / 2; SL ref = prev30m_L
      - PE signal: is_base and 5m close < (prev30m_L + prev30m_O) / 2; SL ref = prev30m_H
    Returns dict with signal, bar_ts, base_bucket_ts, close_5m, last_30m_low, last_30m_high, etc.
    """
    if df is None or len(df) < 3:
        return None

    completed = df.iloc[:-1].copy()
    completed["bucket30"] = (completed["dt"] - timedelta(minutes=15)).dt.floor("30min") + timedelta(minutes=15)
    completed["sess_date"] = completed["dt"].dt.date

    curr_row = completed.iloc[-1]
    curr_bucket = curr_row["bucket30"]
    curr_date = curr_row["sess_date"]
    close_5m = float(curr_row["close"])
    bar_ts = curr_row["dt"].isoformat()

    bars30 = (
        completed.groupby(["sess_date", "bucket30"], sort=True)
        .agg(
            open=("open", "first"),
            high=("high", "max"),
            low=("low", "min"),
            close=("close", "last"),
            bar_count=("close", "count"),
        )
        .reset_index()
    )
    valid_same_day = bars30[
        (bars30["sess_date"] == curr_date)
        & (bars30["bucket30"] < curr_bucket)
        & (bars30["bar_count"] >= max(1, int(min_bars_in_30m)))
    ]
    prev_30s = valid_same_day if not valid_same_day.empty else bars30[
        (bars30["bucket30"] < curr_bucket)
        & (bars30["bar_count"] >= max(1, int(min_bars_in_30m)))
    ]
    if prev_30s.empty:
        return None

    prev_30 = prev_30s.iloc[-1]
    o30 = float(prev_30["open"])
    h30 = float(prev_30["high"])
    l30 = float(prev_30["low"])
    c30 = float(prev_30["close"])
    base_range_pct = ((h30 - l30) / c30) * 100.0 if c30 > 0 else 999.0
    max_bp = float(max_base_range_pct) if max_base_range_pct is not None and float(max_base_range_pct) > 0 else None
    is_base = max_bp is None or base_range_pct <= max_bp

    bull_level = (h30 + c30) / 2.0
    bear_level = (l30 + o30) / 2.0
    signal = None
    if is_base and close_5m > bull_level:
        signal = "CE"
        reason = f"Base({base_range_pct:.2f}%<={max_bp:.2f}%) 5m close {close_5m:.2f} > 30m (H+C)/2 {bull_level:.2f}" if max_bp else f"5m close {close_5m:.2f} > 30m (H+C)/2 {bull_level:.2f}"
    elif is_base and close_5m < bear_level:
        signal = "PE"
        reason = f"Base({base_range_pct:.2f}%<={max_bp:.2f}%) 5m close {close_5m:.2f} < 30m (L+O)/2 {bear_level:.2f}" if max_bp else f"5m close {close_5m:.2f} < 30m (L+O)/2 {bear_level:.2f}"
    elif not is_base:
        reason = f"No base: prev 30m range {base_range_pct:.2f}% > {max_bp:.2f}%"
    else:
        reason = f"Inside prev 30m zone: bear<{bear_level:.2f} <= {close_5m:.2f} <= bull>{bull_level:.2f}"

    return {
        "signal": signal,
        "bar_ts": bar_ts,
        "base_bucket_ts": prev_30["bucket30"].isoformat(),
        "close_5m": close_5m,
        "base_open": o30,
        "base_high": h30,
        "base_low": l30,
        "base_close": c30,
        "base_range_pct": round(base_range_pct, 4),
        "is_base": is_base,
        "bull_level": round(bull_level, 2),
        "bear_level": round(bear_level, 2),
        "last_30m_high": h30,
        "last_30m_low": l30,
        "reason": reason,
    }


def verify_order_fill_detail(
    mconnect,
    order_id: str,
    fallback_price: float,
    expected_qty: int,
) -> tuple[int, float, str, bool]:
    """
    Poll order_book briefly for live orders to capture exact filled_quantity & average_price,
    safely handling partial IOC fills even when broker marks remaining qty CANCELLED.
    Returns (filled_qty, actual_fill_price, status_message, is_terminal).
    """
    exp_q = max(0, int(expected_qty))
    if not hasattr(mconnect, "get_order_book"):
        return exp_q, float(fallback_price), "Assumed filled (no order_book)", True
    if not order_id:
        return 0, 0.0, "Order failed: missing order_id from broker response", True

    last_filled = 0
    last_avg = 0.0
    for delay in (0.15, 0.30, 0.50):
        time.sleep(delay)
        try:
            resp = mconnect.get_order_book()
            js = resp.json() if hasattr(resp, "json") else resp
            orders = (js or {}).get("data") or []
            for ord_row in orders:
                if str(ord_row.get("order_id", "")) != str(order_id):
                    continue
                st = str(ord_row.get("status", "")).upper()
                filled_qty = int(float(ord_row.get("filled_quantity") or 0))
                avg_px = float(ord_row.get("average_price") or 0.0)
                if filled_qty > last_filled:
                    last_filled = filled_qty
                if avg_px > 0:
                    last_avg = avg_px
                if st in ("COMPLETE", "FILLED", "TRADED") or (exp_q > 0 and filled_qty >= exp_q):
                    return (
                        filled_qty if filled_qty > 0 else exp_q,
                        avg_px if avg_px > 0 else float(fallback_price),
                        st or "COMPLETE",
                        True,
                    )
                if st in ("CANCELLED", "REJECTED"):
                    msg = str(ord_row.get("status_message") or st)
                    if filled_qty > 0:
                        return filled_qty, (avg_px if avg_px > 0 else float(fallback_price)), f"PARTIAL_FILLED:{filled_qty}:{msg}", True
                    return 0, 0.0, f"{st}: {msg}", True
        except Exception as e:
            log.debug(f"verify_order_fill check error for {order_id}: {e}")
    if last_filled > 0 and last_filled < exp_q:
        return last_filled, (last_avg if last_avg > 0 else float(fallback_price)), f"PARTIAL_FILLED:{last_filled}:PENDING", False
    return exp_q, (last_avg if last_avg > 0 else float(fallback_price)), "PENDING_ASSUMED_SENT", False


def verify_order_fill(
    mconnect,
    order_id: str,
    fallback_price: float,
    expected_qty: int,
) -> tuple[bool, float, str]:
    """
    Backward-compatible wrapper returning (filled_ok, actual_fill_price, status_message).
    Partial fills return filled_ok=True with status_message prefixed 'PARTIAL_FILLED:<qty>:'.
    """
    filled_qty, avg_px, st_msg, _ = verify_order_fill_detail(mconnect, order_id, fallback_price, expected_qty)
    return filled_qty > 0, avg_px, st_msg


def place_strategy_order(
    mconnect,
    tradingsymbol: str,
    exchange: str,
    transaction_type: str,
    quantity: int,
    price: float,
    product_type: str = "INVEST",
    order_type: str = "LIMIT",
    validity: str = "IOC",
    tag: str = "LAXMI",
    paper_trading: bool = False,
) -> tuple[bool, str, float, str]:
    """
    Place an order via mConnect (or simulate cleanly in paper_trading mode).
    Returns (success, order_id, fill_price, message).
    """
    api_product = map_product(product_type, exchange)
    tx = transaction_type.strip().upper()
    otype = order_type.strip().upper()
    val = validity.strip().upper()
    px = round(float(price), 2) if otype == "LIMIT" else 0.0

    if paper_trading:
        oid = f"PAPER_{int(time.time() * 1000)}"
        msg = f"[PAPER] {tx} {quantity} {exchange}:{tradingsymbol} @ {px} ({api_product}/{otype}/{val})"
        log.info(msg)
        return True, oid, px, msg

    try:
        resp = mconnect.place_order(
            _variety="REGULAR",
            _tradingsymbol=tradingsymbol,
            _exchange=exchange,
            _transaction_type=tx,
            _order_type=otype,
            _quantity=int(quantity),
            _product=api_product,
            _validity=val,
            _price=px,
            _trigger_price=0,
            _disclosed_quantity=0,
            _tag=tag[:20],
        )
        js = resp.json() if hasattr(resp, "json") else resp
        if isinstance(js, list):
            js = js[0] if js else {}
        if isinstance(js, dict) and js.get("status") == "success":
            oid = str((js.get("data") or {}).get("order_id") or "")
            filled_ok, fill_px, st_msg = verify_order_fill(mconnect, oid, px, int(quantity))
            if not filled_ok:
                log.warning(f"[LIVE] Order {oid} ({tradingsymbol}) did not fill: {st_msg}")
                return False, oid, 0.0, f"IOC unfilled ({st_msg})"
            msg = f"[LIVE] {tx} {quantity} {exchange}:{tradingsymbol} @ {fill_px:.2f} ({api_product}, {st_msg}) -> order_id={oid}"
            log.info(msg)
            return True, oid, fill_px, msg
        err = js.get("message") if isinstance(js, dict) else str(js)
        log.error(f"Order rejected for {tradingsymbol}: {err}")
        return False, "", 0.0, f"Order rejected: {err}"
    except Exception as e:
        log.error(f"Order exception for {tradingsymbol}: {e}")
        return False, "", 0.0, f"Order error: {e}"

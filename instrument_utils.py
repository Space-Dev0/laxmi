"""
instrument_utils.py - Instrument master loading, staleness refresh, and F&O lookup.
"""

import csv
import logging
import os
from datetime import date, datetime
from zoneinfo import ZoneInfo

log = logging.getLogger(__name__)
IST = ZoneInfo("Asia/Kolkata")


def has_active_fo_contracts(csv_path: str, today: date | None = None) -> bool:
    """
    Return True if csv_path exists and contains active current NFO contracts
    (at least one NIFTY or non-test equity future expiring >= today).
    """
    if not os.path.exists(csv_path):
        return False
    today = today or datetime.now(tz=IST).date()
    real_futs = 0
    has_nifty_fut = False
    try:
        with open(csv_path, "r", encoding="utf-8") as f:
            reader = csv.DictReader(f)
            for row in reader:
                if row.get("exchange") != "NFO":
                    continue
                if row.get("instrument_type") != "XX":
                    continue
                name = (row.get("name") or "").strip().upper()
                if not name or name.endswith("NSETEST"):
                    continue
                exp_str = (row.get("expiry") or "").strip()
                if not exp_str:
                    continue
                try:
                    if datetime.strptime(exp_str, "%Y-%m-%d").date() >= today:
                        real_futs += 1
                        if name == "NIFTY":
                            has_nifty_fut = True
                        if has_nifty_fut and real_futs >= 5:
                            return True
                except ValueError:
                    continue
    except Exception as e:
        log.warning(f"Failed checking instrument master freshness: {e}")
    return real_futs >= 1


def ensure_fresh_instrument_master(mconnect, csv_path: str = "instrument_master.csv") -> bool:
    """Download a fresh instrument_master.csv via mConnect if missing or expired."""
    if has_active_fo_contracts(csv_path):
        return True
    log.info("Instrument master missing or expired; downloading latest from mStock...")
    try:
        csv_bytes = mconnect.get_instruments()
        if isinstance(csv_bytes, str):
            csv_bytes = csv_bytes.encode("utf-8")
        if not csv_bytes or len(csv_bytes) < 1000:
            log.error("Downloaded instrument master payload is unexpectedly empty.")
            return False
        with open(csv_path, "wb") as f:
            f.write(csv_bytes)
        log.info(f"Saved fresh instrument master ({len(csv_bytes):,} bytes) to {csv_path}.")
        return True
    except Exception as e:
        log.error(f"Failed refreshing instrument master: {e}")
        return False


def _parse_float(val, default=0.0) -> float:
    try:
        return float(val) if val not in (None, "", "nan", "NaN") else default
    except (TypeError, ValueError):
        return default


def _parse_int(val, default=1) -> int:
    try:
        return int(float(val)) if val not in (None, "", "nan", "NaN") else default
    except (TypeError, ValueError):
        return default


def resolve_nfo_tick_size(name: str, instrument_type: str, raw_tick: float, eq_tick: float | None = None) -> float:
    """
    Resolve exchange-compliant NFO tick size when instrument_master.csv leaves NFO tick_size NaN:
      - Stock Futures (XX): match underlying NSE EQ tick size (0.01, 0.05, 0.10, 0.50, 1.00, 5.00)
      - Stock Options (CE/PE): 0.01 if underlying EQ tick <= 0.01 (< Rs. 250), else 0.05
      - Index Futures/Options: 0.05 options; 0.10 NIFTY fut, 0.20 BANKNIFTY fut, 0.05 FINNIFTY/MIDCPNIFTY fut
    """
    if raw_tick and raw_tick > 0:
        return float(raw_tick)

    sym = (name or "").strip().upper()
    itype = (instrument_type or "").strip().upper()

    if itype in ("CE", "PE"):
        if eq_tick is not None and 0 < eq_tick <= 0.01:
            return 0.01
        return 0.05

    if itype == "XX":
        if sym == "NIFTY":
            return 0.10
        if sym in ("BANKNIFTY", "SENSEX"):
            return 0.20
        if sym in ("FINNIFTY", "MIDCPNIFTY"):
            return 0.05
        if eq_tick and eq_tick > 0:
            return float(eq_tick)
        return 0.05

    return float(eq_tick) if (eq_tick and eq_tick > 0) else 0.05


class InstrumentCatalog:
    """In-memory index of active NSE/NFO contracts loaded from instrument_master.csv."""

    def __init__(self, csv_path: str = "instrument_master.csv", today: date | None = None):
        self.csv_path = csv_path
        self.today = today or datetime.now(tz=IST).date()
        self.futures_by_name: dict[str, list[dict]] = {}
        self.options_by_name: dict[str, list[dict]] = {}
        self.eq_by_symbol: dict[str, dict] = {}
        self.by_token: dict[int, dict] = {}
        self.by_tradingsymbol: dict[str, dict] = {}
        self.reload()

    def reload(self) -> None:
        """Parse instrument_master.csv into futures, options, and equity lookup tables."""
        self.futures_by_name.clear()
        self.options_by_name.clear()
        self.eq_by_symbol.clear()
        self.by_token.clear()
        self.by_tradingsymbol.clear()

        if not os.path.exists(self.csv_path):
            log.warning(f"Instrument master not found at {self.csv_path}")
            return

        with open(self.csv_path, "r", encoding="utf-8") as f:
            reader = csv.DictReader(f)
            for row in reader:
                exch = (row.get("exchange") or "").strip()
                itype = (row.get("instrument_type") or "").strip()
                token = _parse_int(row.get("instrument_token"), 0)
                tsym = (row.get("tradingsymbol") or "").strip()
                name = (row.get("name") or "").strip().upper()
                raw_tick = _parse_float(row.get("tick_size"), 0.0)
                lot = _parse_int(row.get("lot_size"), 1)

                if exch == "NSE" and itype == "EQ":
                    clean_sym = tsym.replace("-EQ", "").upper()
                    eq_tick = raw_tick if raw_tick > 0 else 0.05
                    rec = {
                        "instrument_token": token,
                        "tradingsymbol": tsym,
                        "quote_symbol": f"{clean_sym}-EQ",
                        "symbol": clean_sym,
                        "exchange": "NSE",
                        "lot_size": lot,
                        "tick_size": eq_tick,
                        "instrument_type": "EQ",
                    }
                    self.eq_by_symbol[clean_sym] = rec
                    self.by_tradingsymbol[tsym.upper()] = rec
                    self.by_tradingsymbol[clean_sym] = rec
                    if token:
                        self.by_token[token] = rec
                    continue

                if exch not in ("NFO", "BFO") or itype not in ("XX", "CE", "PE"):
                    continue

                exp_str = (row.get("expiry") or "").strip()
                try:
                    exp_dt = datetime.strptime(exp_str, "%Y-%m-%d").date()
                except ValueError:
                    continue
                if exp_dt < self.today:
                    continue

                rec = {
                    "instrument_token": token,
                    "tradingsymbol": tsym,
                    "name": name,
                    "exchange": exch,
                    "expiry": exp_str,
                    "expiry_date": exp_dt,
                    "strike": _parse_float(row.get("strike"), 0.0),
                    "lot_size": lot,
                    "tick_size": raw_tick,
                    "instrument_type": itype,
                }
                if token:
                    self.by_token[token] = rec
                if tsym:
                    prev = self.by_tradingsymbol.get(tsym.upper())
                    # Prefer NFO over BFO when a tradingsymbol collides across exchanges
                    if prev is None or not (prev.get("exchange") == "NFO" and exch == "BFO"):
                        self.by_tradingsymbol[tsym.upper()] = rec
                if itype == "XX":
                    self.futures_by_name.setdefault(name, []).append(rec)
                else:
                    self.options_by_name.setdefault(name, []).append(rec)

        # Prefer NFO exclusively whenever a symbol lists on both NFO and BFO
        # (prevents BSE's 2-day-later BFO monthly expiry from hijacking expiries[1] / rollovers).
        # Pure BFO indices (SENSEX, BANKEX, SENSEX50) have no NFO contracts and stay intact.
        for sym, recs in self.futures_by_name.items():
            if any(r["exchange"] == "NFO" for r in recs):
                recs = [r for r in recs if r["exchange"] == "NFO"]
                self.futures_by_name[sym] = recs
            eq_tick = (self.eq_by_symbol.get(sym) or {}).get("tick_size")
            for rec in recs:
                rec["tick_size"] = resolve_nfo_tick_size(sym, rec["instrument_type"], rec["tick_size"], eq_tick)
            recs.sort(key=lambda r: r["expiry_date"])

        for sym, recs in self.options_by_name.items():
            if any(r["exchange"] == "NFO" for r in recs):
                recs = [r for r in recs if r["exchange"] == "NFO"]
                self.options_by_name[sym] = recs
            eq_tick = (self.eq_by_symbol.get(sym) or {}).get("tick_size")
            for rec in recs:
                rec["tick_size"] = resolve_nfo_tick_size(sym, rec["instrument_type"], rec["tick_size"], eq_tick)
            recs.sort(key=lambda r: (r["expiry_date"], r["strike"]))

    def get_tick_size(self, token: int | None = None, symbol: str | None = None, instrument_type: str = "XX") -> float:
        """Resolve tick_size cleanly by token or underlying symbol + instrument_type."""
        if token and int(token) in self.by_token:
            ts = float(self.by_token[int(token)].get("tick_size") or 0.0)
            if ts > 0:
                return ts
        if symbol:
            sym = symbol.strip().upper()
            by_ts = self.by_tradingsymbol.get(sym)
            if by_ts and float(by_ts.get("tick_size") or 0.0) > 0:
                return float(by_ts["tick_size"])
            eq_tick = (self.eq_by_symbol.get(sym) or {}).get("tick_size")
            return resolve_nfo_tick_size(sym, instrument_type, 0.0, eq_tick)
        return 0.05

    def get_by_tradingsymbol(self, tradingsymbol: str) -> dict | None:
        """O(1) lookup of an NSE/NFO contract by exact tradingsymbol."""
        return self.by_tradingsymbol.get(str(tradingsymbol or "").strip().upper())

    def get_current_month_future(self, symbol: str) -> dict | None:
        """Return nearest active current-month Future contract for symbol."""
        recs = self.futures_by_name.get(symbol.strip().upper(), [])
        return recs[0] if recs else None

    def get_active_option_expiry(self, symbol: str) -> str | None:
        """Return nearest active option expiry date string (YYYY-MM-DD)."""
        recs = self.options_by_name.get(symbol.strip().upper(), [])
        return recs[0]["expiry"] if recs else None

    def get_option_expiries(self, symbol: str) -> list[str]:
        """Return active option expiry date strings (YYYY-MM-DD) sorted earliest-first."""
        recs = self.options_by_name.get(symbol.strip().upper(), [])
        seen: list[str] = []
        for r in recs:
            exp = r.get("expiry")
            if exp and exp not in seen:
                seen.append(exp)
        return seen

    def pick_option_contract(
        self,
        symbol: str,
        opt_type: str,
        spot_price: float,
        moneyness: str = "ATM",
        expiry: str | None = None,
    ) -> dict | None:
        """
        Select an option contract matching moneyness (ITM2, ITM1, ATM, OTM1, OTM2, ...).
        For CE: ITM moves down in strike, OTM moves up in strike.
        For PE: ITM moves up in strike, OTM moves down in strike.
        """
        sym = symbol.strip().upper()
        opt_type = opt_type.strip().upper()
        moneyness = moneyness.strip().upper().replace("-", "")

        recs = self.options_by_name.get(sym, [])
        if not recs:
            return None
        target_exp = expiry or recs[0]["expiry"]
        chain = [r for r in recs if r["expiry"] == target_exp and r["instrument_type"] == opt_type]
        if not chain:
            return None

        strikes = sorted({r["strike"] for r in chain})
        atm_idx = min(range(len(strikes)), key=lambda i: abs(strikes[i] - spot_price))

        offset = 0
        if moneyness.startswith("ITM"):
            depth = int(moneyness[3:] or 1)
            offset = -depth if opt_type == "CE" else depth
        elif moneyness.startswith("OTM"):
            depth = int(moneyness[3:] or 1)
            offset = depth if opt_type == "CE" else -depth

        target_idx = max(0, min(len(strikes) - 1, atm_idx + offset))
        target_strike = strikes[target_idx]
        for r in chain:
            if r["strike"] == target_strike:
                return r
        return None

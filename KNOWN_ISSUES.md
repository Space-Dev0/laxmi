# Known Issues & Deferred Fixes

## 1. App Chart Data Differs from TradingView (`NIFTY`, Watchlist Stocks, `1h`/`4h`/`1d`)

**Reported:** 2026-12-18 (verified against live mStock feed + Yahoo Finance fallback at `00:35 IST`).  
**Files involved:**
- `laxmi_opencharts_bridge.py` (`_yahoo_ticker`, `_resample_candles`, `MarketDataBridgeCache.get_candles_df`, `MarketDataBridgeCache._resolve_token`)
- `market_utils.py` (`fetch_5m_candles`, `CandleCache`, `compute_chart_indicators`)

### Root Causes Observed

1. **`NIFTY` switches from Spot (`25,660.25`) to Futures (`25,728.0`) after OTP login**
   - When `AWAITING_OTP`, `get_candles_df("NIFTY")` falls back to Yahoo `^NSEI` (NIFTY 50 Spot Index).
   - Once OTP connects (`CONNECTED`), `_resolve_token("NIFTY")` looks in `catalog.eq_by_symbol`, finds no `NIFTY` equity row in `instrument_master.csv`, and falls through to `catalog.get_current_month_future("NIFTY")` (`NIFTY26DECFUT`, NFO token `58875`).
   - Result: `NIFTY` shifts ~68 points higher to the Futures contract and includes **`15:35`, `15:40`, `15:45` post-close settlement bars**, unlike TradingView's `NSE:NIFTY` Spot chart.

2. **mStock `get_historical_chart` can lag by a full trading day after midnight or return 0 bars**
   - After `00:00 IST`, `get_intraday_chart` resets to `0` bars for the new trading date while mStock's `get_historical_chart` was observed returning stale data ending `2026-12-16 15:25` (`218` bars instead of `293`) on `HAL`, `RELIANCE`, `TCS`, `NSE:26000`, and `0` bars on `INFY` — missing the entire `2026-12-17` session.
   - `ABB` also intermittently flipped between `218` (`Dec 16`) and `293` (`Dec 17`) across requests.

3. **`1h` and `4h` bars are aligned to UTC instead of NSE `09:15 IST` open**
   - `_resample_candles()` converts `dt` to UTC before calling `.resample(rule, label="left", closed="left")`.
   - Because IST is `UTC+05:30`, `1h` bars align to **`12:30`, `13:30`, `14:30`, `15:30 IST`** instead of TradingView / NSE's **`09:15`, `10:15`, `11:15`, `12:15`, `13:15`, `14:15`, `15:15 IST`** (`origin`/`offset` in `Asia/Kolkata`), changing every OHLC body, wick, and indicator value.

4. **`1d` (Daily) chart resamples only 5 days of `5m` data (`3–4` candles total)**
   - `get_candles_df()` only fetches `lookback_days=5` of `5m` candles when connected to mStock and resamples them for `15m`, `30m`, `1h`, `4h`, and `1d`.
   - On `1d`, this produces only `3–4` bars (timestamped `05:30 IST` / `00:00 UTC`), breaking `EMA(20)`, `H14/C20/L14`, and `ADX(14)` convergence compared to TradingView's multi-month history.

5. **Out-of-session / post-close bars skew candles and indicators**
   - Yahoo fallback (`^NSEI`, `*.NS`) appends a flat `15:30` closing-adjustment tick (`O=H=L=C`), while mStock NFO futures append `15:35–15:45` bars.

### Planned Fixes

- [ ] Map `"NIFTY"` and `"BANKNIFTY"` charts to **Spot Index** (`NSE:NIFTY 50` / `^NSEI` and `NSE:26009` / `^NSEBANK`) instead of `NIFTY26DECFUT` (optionally add explicit `NIFTY-FUT` chip if futures chart is desired).
- [ ] Add a freshness check in `MarketDataBridgeCache.get_candles_df()`: if mStock's latest timestamp is older than Yahoo Finance's latest trading bar (or empty), merge/fallback to Yahoo so an entire trading session is never missing.
- [ ] Trim post-`15:30` settlement ticks / flat Yahoo closing ticks outside regular NSE cash hours (`09:15–15:29 IST`) on cash/index charts.
- [ ] Update `_resample_candles()` to resample in `Asia/Kolkata` anchored to NSE market open `09:15 IST` for `1h` / `4h`, and `1D` midnight IST for daily bars.
- [ ] Fetch proper multi-week/multi-year history for `1h`, `4h`, and `1d` (via longer Yahoo/mStock `60minute`/`day` ranges + live today candle stitching) instead of resampling only `5d` of `5m` bars.

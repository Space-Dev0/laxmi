# Known Issues & Deferred Fixes

## 1. App Chart Data vs TradingView (`Watchlist Stocks`, `1h`/`4h`/`1d`)

**Reported:** 2026-12-18 (verified against live mStock feed + Yahoo Finance fallback at `00:35 IST`).  
**Files involved:**
- `laxmi_opencharts_bridge.py` (`_yahoo_ticker`, `_resample_candles`, `MarketDataBridgeCache.get_candles_df`, `MarketDataBridgeCache._resolve_token`)
- `market_utils.py` (`fetch_5m_candles`, `CandleCache`, `compute_chart_indicators`)

### By Design (Not a Bug)
- **NSE Futures (`NIFTY` -> `NIFTY...FUT`)**: When authenticated to mStock (`CONNECTED`), `_resolve_token("NIFTY")` resolves `"NIFTY"` to the active current-month future (e.g. `NIFTY26DECFUT`) intentionally by design, matching the NFO contracts used by the strategy engine (compare against TradingView continuous futures `NIFTY1!`, not Spot `NSE:NIFTY`).

### Real Issues Observed

1. **mStock `get_historical_chart` can lag by a full trading day after midnight or return 0 bars**
   - After `00:00 IST`, `get_intraday_chart` resets to `0` bars for the new trading date while mStock's `get_historical_chart` was observed returning stale data ending `2026-12-16 15:25` (`218` bars instead of `293`) on `HAL`, `RELIANCE`, `TCS`, `NSE:26000`, and `0` bars on `INFY` — missing the entire `2026-12-17` session.
   - `ABB` also intermittently flipped between `218` (`Dec 16`) and `293` (`Dec 17`) across requests.

2. **`1h` and `4h` bars are aligned to UTC instead of NSE `09:15 IST` open**
   - `_resample_candles()` converts `dt` to UTC before calling `.resample(rule, label="left", closed="left")`.
   - Because IST is `UTC+05:30`, `1h` bars align to **`12:30`, `13:30`, `14:30`, `15:30 IST`** instead of TradingView / NSE's **`09:15`, `10:15`, `11:15`, `12:15`, `13:15`, `14:15`, `15:15 IST`** (`origin`/`offset` in `Asia/Kolkata`), changing every OHLC body, wick, and indicator value.

3. **`1d` (Daily) chart resamples only 5 days of `5m` data (`3–4` candles total)**
   - `get_candles_df()` only fetches `lookback_days=5` of `5m` candles when connected to mStock and resamples them for `15m`, `30m`, `1h`, `4h`, and `1d`.
   - On `1d`, this produces only `3–4` bars (timestamped `05:30 IST` / `00:00 UTC`), breaking `EMA(20)`, `H14/C20/L14`, and `ADX(14)` convergence compared to TradingView's multi-month history.

4. **Flat Yahoo fallback `15:30` closing tick & post-`15:30` bars**
   - When falling back to Yahoo Finance (`*.NS`), Yahoo appends an untraded `15:30` flat closing tick (`O=H=L=C`), which can distort the final candle vs TradingView.

### Planned Fixes

- [ ] Add a freshness check in `MarketDataBridgeCache.get_candles_df()`: if mStock's latest timestamp is older than Yahoo Finance's latest trading bar (or empty), merge/fallback to Yahoo so an entire trading session is never missing.
- [ ] Trim flat untraded Yahoo `15:30` closing ticks outside `09:15–15:29 IST` when falling back to Yahoo.
- [ ] Update `_resample_candles()` to resample in `Asia/Kolkata` anchored to NSE market open `09:15 IST` for `1h` / `4h`, and `1D` midnight IST for daily bars.
- [ ] Fetch proper multi-week/multi-year history for `1h`, `4h`, and `1d` (via longer Yahoo/mStock `60minute`/`day` ranges + live today candle stitching) instead of resampling only `5d` of `5m` bars.

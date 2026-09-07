import pandas as pd
import numpy as np
import datetime
import logging
import time
from zoneinfo import ZoneInfo

# Configure Logger
log = logging.getLogger(__name__)

class SupertrendStrategy:
    def __init__(self, mconnect_obj, token_map, **settings):
        # API and Config
        self.api = mconnect_obj
        self.symbol = settings['symbol']
        self.exchange = settings['exchange']
        self.interval = int(settings.get('interval_minute', 3)) # Default 3 min
        self.product_type = settings['product_type']
        self.order_type = settings['order_type']
        self.quantity = str(settings['quantity']) # mStock expects string for quantity
        
        # Token Info
        if self.symbol not in token_map:
            raise ValueError(f"Token not found for symbol {self.symbol}")
        
        self.token_info = token_map[self.symbol]
        self.token_id = self.token_info['token'] 
        self.int_token = int(self.token_id)      
        
        # Supertrend Parameters
        self.period = int(settings.get('supertrend_period', 10))
        self.multiplier = float(settings.get('supertrend_multiplier', 3.0))
        self.reversal = bool(settings.get('supertrend_reversal', True))
        self.use_ha = bool(settings.get('supertrend_use_ha', False))
        
        # Risk & Trade Management
        self.sl_pct = float(settings.get('sl_percentage', 1.0))
        self.tp_pct = float(settings.get('tp_percentage', 2.0))
        self.square_off_time = settings.get('square_off_time', '15:15')
        self.required_confirmations = int(settings.get('confirmation_candles', 0))
        self.limit_buffer = float(settings.get('limit_buffer_percentage', 0.0))
        
        # State
        self.position = "FLAT" # FLAT, LONG, SHORT
        self.data = pd.DataFrame()
        self.current_candle = None
        
        # Confirmation Logic State
        self.pending_signal = None
        self.confirmation_count = 0

        # Memory Window (Keep sufficient bars for Wilder's RMA stabilization)
        self.keep_size = max(self.period * 15, 120)

        # Initial Setup
        candle_type = "Heikin Ashi" if self.use_ha else "Regular OHLC"
        log.info(
            f"[{self.symbol}] Initializing Supertrend Strategy "
            f"(Period:{self.period}, Multiplier:{self.multiplier}, Interval:{self.interval}m, "
            f"Type:{candle_type}, Reversal:{self.reversal}) with Token: {self.token_id}"
        )
        self.hist_df = pd.DataFrame()
        self.intra_df = pd.DataFrame()

    def _calculate_heikin_ashi(self, df):
        """Calculates Heikin Ashi candles from standard OHLC dataframe"""
        ha_df = df.copy()
        ha_df['ha_close'] = (df['open'] + df['high'] + df['low'] + df['close']) / 4.0
        
        ha_open = [float(df['open'].iloc[0])]
        for i in range(1, len(df)):
            ha_open.append((ha_open[-1] + float(ha_df['ha_close'].iloc[i-1])) / 2.0)
        ha_df['ha_open'] = ha_open
        ha_df['ha_high'] = ha_df[['high', 'ha_open', 'ha_close']].max(axis=1)
        ha_df['ha_low'] = ha_df[['low', 'ha_open', 'ha_close']].min(axis=1)
        
        cols = ['ha_open', 'ha_high', 'ha_low', 'ha_close']
        ha_df[cols] = ha_df[cols].round(2)
        return ha_df

    def _calculate_supertrend(self, df):
        """
        Calculates Supertrend indicator using standard Wilder's RMA smoothed ATR.
        Returns DataFrame with 'supertrend', 'trend' (1 for Bullish, -1 for Bearish),
        'atr', 'final_upper', and 'final_lower'.
        """
        if len(df) < self.period:
            df['supertrend'] = np.nan
            df['trend'] = 0
            df['atr'] = np.nan
            return df

        # Choose price source
        if self.use_ha and 'ha_close' in df.columns:
            high = df['ha_high'].values
            low = df['ha_low'].values
            close = df['ha_close'].values
        else:
            high = df['high'].values
            low = df['low'].values
            close = df['close'].values

        n = len(df)

        # 1. True Range (TR)
        tr = np.zeros(n)
        tr[0] = high[0] - low[0]
        for i in range(1, n):
            tr[i] = max(high[i] - low[i], abs(high[i] - close[i-1]), abs(low[i] - close[i-1]))

        # 2. ATR using Wilder's RMA (standard alpha = 1 / period)
        atr = np.full(n, np.nan)
        # Seed first ATR as simple average of first 'period' bars
        atr[self.period - 1] = np.mean(tr[:self.period])
        for i in range(self.period, n):
            atr[i] = (atr[i-1] * (self.period - 1) + tr[i]) / self.period

        # 3. Basic Bands
        hl2 = (high + low) / 2.0
        basic_upper = hl2 + (self.multiplier * atr)
        basic_lower = hl2 - (self.multiplier * atr)

        # 4. Final Bands & Trailing Logic
        final_upper = np.zeros(n)
        final_lower = np.zeros(n)
        supertrend = np.full(n, np.nan)
        trend = np.zeros(n, dtype=int)

        start_idx = self.period - 1
        final_upper[start_idx] = basic_upper[start_idx]
        final_lower[start_idx] = basic_lower[start_idx]
        trend[start_idx] = 1 if close[start_idx] > final_upper[start_idx] else -1
        supertrend[start_idx] = final_lower[start_idx] if trend[start_idx] == 1 else final_upper[start_idx]

        for i in range(start_idx + 1, n):
            # Final Upper Band
            if basic_upper[i] < final_upper[i-1] or close[i-1] > final_upper[i-1]:
                final_upper[i] = basic_upper[i]
            else:
                final_upper[i] = final_upper[i-1]

            # Final Lower Band
            if basic_lower[i] > final_lower[i-1] or close[i-1] < final_lower[i-1]:
                final_lower[i] = basic_lower[i]
            else:
                final_lower[i] = final_lower[i-1]

            # Trend direction & Supertrend Line
            if trend[i-1] == 1:
                if close[i] < final_lower[i]:
                    trend[i] = -1
                    supertrend[i] = final_upper[i]
                else:
                    trend[i] = 1
                    supertrend[i] = final_lower[i]
            else:
                if close[i] > final_upper[i]:
                    trend[i] = 1
                    supertrend[i] = final_lower[i]
                else:
                    trend[i] = -1
                    supertrend[i] = final_upper[i]

        df['atr'] = np.round(atr, 2)
        df['final_upper'] = np.round(final_upper, 2)
        df['final_lower'] = np.round(final_lower, 2)
        df['supertrend'] = np.round(supertrend, 2)
        df['trend'] = trend
        return df

    def fetch_data(self, fetch_hist=True, fetch_intra=True):
        """
        Fetches data based on flags and updates internal state.
        fetch_hist: Get past days data
        fetch_intra: Get today's data
        """
        try:
            if self.interval == 1:
                interval_str = "minute"
            else:
                interval_str = f"{self.interval}minute"

            # Step A: Get Historical Data (Yesterday and back)
            if fetch_hist:
                now = datetime.datetime.now(tz=ZoneInfo('Asia/Kolkata'))
                days_back = 4 if now.weekday() in [0, 1] else 2
                start_date = now - datetime.timedelta(days=days_back)
                
                f_str = start_date.strftime("%Y-%m-%d")
                t_str = now.strftime("%Y-%m-%d")

                log.info(f"[{self.symbol}] Fetching Historical ({interval_str}): {f_str} to {t_str}")
                try:
                    resp_hist = self.api.get_historical_chart(self.exchange, self.token_id, interval_str, f_str, t_str)
                    data_hist = resp_hist.json()
                    if data_hist.get('status') == 'success' and data_hist.get('data') and 'candles' in data_hist['data']:
                        self.hist_df = pd.DataFrame(data_hist['data']['candles'], columns=['time', 'open', 'high', 'low', 'close', 'volume'])
                        self.hist_df['time'] = pd.to_datetime(self.hist_df['time']).dt.tz_localize(None)
                except Exception as e:
                    log.warning(f"[{self.symbol}] Historical API failed: {e}")

            # Step B: Get Intraday Data (Today)
            if fetch_intra:
                log.info(f"[{self.symbol}] Fetching Intraday ({interval_str}) (Today)")
                exch_map = {"NSE": "1", "NFO": "2", "CDS": "3", "BSE": "4", "BFO": "5"}
                exch_id = exch_map.get(self.exchange, "1")
                try:
                    resp_intra = self.api.get_intraday_chart(exch_id, self.token_id, interval_str)
                    data_intra = resp_intra.json()
                    if data_intra.get('status') == 'success' and data_intra.get('data') and 'candles' in data_intra['data']:
                        self.intra_df = pd.DataFrame(data_intra['data']['candles'], columns=['time', 'open', 'high', 'low', 'close', 'volume'])
                        self.intra_df['time'] = pd.to_datetime(self.intra_df['time']).dt.tz_localize(None)
                except Exception as e:
                    log.warning(f"[{self.symbol}] Intraday API failed: {e}")

            # Step C: Merge, Clean, and Calculate Supertrend
            self._merge_and_calculate()

        except Exception as e:
            log.error(f"[{self.symbol}] Critical error in data fetch: {e}")

    def _merge_and_calculate(self):
        """Merges hist_df and intra_df and calculates Supertrend"""
        if self.hist_df.empty and self.intra_df.empty:
            log.warning(f"[{self.symbol}] No data found from either source.")
            return

        full_df = pd.concat([df.dropna(axis=1, how='all') for df in [self.hist_df, self.intra_df]], ignore_index=True)
        full_df = full_df.drop_duplicates(subset='time', keep='last')
        full_df = full_df.sort_values('time').reset_index(drop=True)
        
        cols = ['open', 'high', 'low', 'close', 'volume']
        full_df[cols] = full_df[cols].apply(pd.to_numeric)

        self.data = full_df.dropna().reset_index(drop=True)
        self.data = self.data[self.data['volume'] > 0].reset_index(drop=True)

        if self.use_ha:
            self.data = self._calculate_heikin_ashi(self.data).dropna().reset_index(drop=True)

        # Calculate Supertrend
        self.data = self._calculate_supertrend(self.data)

        # Truncate for memory optimization
        if len(self.data) > self.keep_size:
            self.data = self.data.tail(self.keep_size).copy().reset_index(drop=True)

        if not self.data.empty:
            last_row = self.data.iloc[-1]
            trend_str = "BULLISH (BUY)" if last_row['trend'] == 1 else ("BEARISH (SELL)" if last_row['trend'] == -1 else "NEUTRAL")
            log.info(
                f"[{self.symbol}] Data Loaded. Candles: {len(self.data)}. "
                f"Last Close: {last_row['close']:.2f} | Supertrend: {last_row['supertrend']} | Trend: {trend_str}"
            )

        self.data.to_csv("supertrend_debug.csv")

    def process_tick(self, tick_data):
        """
        Called from Main thread dispatcher when live tick arrives.
        """
        try:
            ltp = float(tick_data.get('last_price', 0))
            if ltp == 0: return

            tick_time = datetime.datetime.now(tz=ZoneInfo('Asia/Kolkata'))

            # Candle Construction Logic
            if self.current_candle is None:
                minute_bucket = (tick_time.minute // self.interval) * self.interval
                start_time = tick_time.replace(minute=minute_bucket, second=0, microsecond=0)
                self.current_candle = {
                    'time': start_time,
                    'open': ltp, 'high': ltp, 'low': ltp, 'close': ltp,
                    'is_closed': False
                }
            else:
                next_candle_time = self.current_candle['time'] + datetime.timedelta(minutes=self.interval)
                if tick_time >= next_candle_time:
                    # Close current candle and process signal
                    self.current_candle['is_closed'] = True
                    self._on_candle_close(self.current_candle)
                    
                    # Start new candle
                    minute_bucket = (tick_time.minute // self.interval) * self.interval
                    start_time = tick_time.replace(minute=minute_bucket, second=0, microsecond=0)
                    self.current_candle = {
                        'time': start_time,
                        'open': ltp, 'high': ltp, 'low': ltp, 'close': ltp,
                        'is_closed': False
                    }
                else:
                    self.current_candle['high'] = max(self.current_candle['high'], ltp)
                    self.current_candle['low'] = min(self.current_candle['low'], ltp)
                    self.current_candle['close'] = ltp

            self._monitor_open_position(ltp)

        except Exception as e:
            log.error(f"[{self.symbol}] Tick Processing Error: {e}")

    def _on_candle_close(self, raw_candle):
        """Processes closed candle, updates Supertrend, and triggers signal analysis"""
        new_row = {
            'time': raw_candle['time'],
            'open': raw_candle['open'],
            'high': raw_candle['high'],
            'low': raw_candle['low'],
            'close': raw_candle['close'],
            'volume': 1 # Placeholder for live synthetic candle
        }

        if self.use_ha:
            if self.data.empty or 'ha_close' not in self.data.columns:
                ha_open = raw_candle['open']
                ha_close = (raw_candle['open'] + raw_candle['high'] + raw_candle['low'] + raw_candle['close']) / 4.0
            else:
                prev_ha = self.data.iloc[-1]
                ha_open = (prev_ha['ha_open'] + prev_ha['ha_close']) / 2.0
                ha_close = (raw_candle['open'] + raw_candle['high'] + raw_candle['low'] + raw_candle['close']) / 4.0

            ha_high = max(raw_candle['high'], ha_open, ha_close)
            ha_low = min(raw_candle['low'], ha_open, ha_close)

            new_row['ha_open'] = round(ha_open, 2)
            new_row['ha_high'] = round(ha_high, 2)
            new_row['ha_low'] = round(ha_low, 2)
            new_row['ha_close'] = round(ha_close, 2)

        self.data = pd.concat([self.data, pd.DataFrame([new_row])], ignore_index=True)

        if len(self.data) > self.keep_size:
            self.data = self.data.tail(self.keep_size).copy().reset_index(drop=True)

        # Recalculate Supertrend
        self.data = self._calculate_supertrend(self.data)

        # Evaluate Signal
        self._analyze_signal()

    def _analyze_signal(self):
        """Analyzes recent candles for Supertrend flips (Trend change between 1 and -1)"""
        if len(self.data) < 2: return

        curr = self.data.iloc[-1]
        prev = self.data.iloc[-2]

        if pd.isna(curr['trend']) or pd.isna(prev['trend']) or curr['trend'] == 0 or prev['trend'] == 0:
            return

        signal = None

        # Supertrend Flip Logic
        # BUY Signal: Trend flipped from -1 (Bearish) to 1 (Bullish)
        if prev['trend'] == -1 and curr['trend'] == 1:
            signal = "BUY"
        # SELL Signal: Trend flipped from 1 (Bullish) to -1 (Bearish)
        elif prev['trend'] == 1 and curr['trend'] == -1:
            signal = "SELL"

        trend_name = "BULL" if curr['trend'] == 1 else "BEAR"
        log.info(
            f"[{self.symbol}] Candle Closed: {curr['time'].strftime('%H:%M')} | "
            f"Close: {curr['close']:.2f} | Supertrend: {curr['supertrend']:.2f} | "
            f"Trend: {trend_name} | Signal: {signal}"
        )

        # Handle Immediate Signal vs Confirmation Candles
        if signal:
            if self.required_confirmations == 0:
                self._execute_signal(signal, curr['close'])
            else:
                log.info(f"[{self.symbol}] Signal {signal} detected. Waiting for {self.required_confirmations} confirmations.")
                self.pending_signal = signal
                self.confirmation_count = 0
                return

        # Check Pending Confirmation
        if self.pending_signal:
            is_valid = False
            price_col = 'ha_close' if self.use_ha else 'close'
            if self.pending_signal == "BUY" and curr[price_col] > prev[price_col] and curr['trend'] == 1:
                is_valid = True
            elif self.pending_signal == "SELL" and curr[price_col] < prev[price_col] and curr['trend'] == -1:
                is_valid = True

            if is_valid:
                self.confirmation_count += 1
                log.info(f"[{self.symbol}] Confirmation {self.confirmation_count}/{self.required_confirmations} OK.")
                if self.confirmation_count >= self.required_confirmations:
                    self._execute_signal(self.pending_signal, curr['close'])
                    self.pending_signal = None
                    self.confirmation_count = 0
            else:
                log.info(f"[{self.symbol}] Signal {self.pending_signal} invalidated.")
                self.pending_signal = None
                self.confirmation_count = 0

    def _execute_signal(self, signal, price):
        """
        Handles Entry and Reversals with Limit / Market Orders.
        If reversal is True, entering an opposite signal squares off the current position
        and enters the opposite trade.
        """
        if self.position == "LONG" and signal == "SELL":
            log.info(f"[{self.symbol}] Exiting LONG @ {price}")
            resp_exit = self._place_order("SELL", self.quantity, price)
            if resp_exit and resp_exit.get('status') == 'success':
                self.position = "FLAT"
                if self.reversal:
                    log.info(f"[{self.symbol}] Reversal Active: Entering SHORT @ {price}")
                    resp_entry = self._place_order("SELL", self.quantity, price)
                    if resp_entry and resp_entry.get('status') == 'success':
                        self.position = "SHORT"

        elif self.position == "SHORT" and signal == "BUY":
            log.info(f"[{self.symbol}] Exiting SHORT @ {price}")
            resp_exit = self._place_order("BUY", self.quantity, price)
            if resp_exit and resp_exit.get('status') == 'success':
                self.position = "FLAT"
                if self.reversal:
                    log.info(f"[{self.symbol}] Reversal Active: Entering LONG @ {price}")
                    resp_entry = self._place_order("BUY", self.quantity, price)
                    if resp_entry and resp_entry.get('status') == 'success':
                        self.position = "LONG"

        elif self.position == "FLAT":
            log.info(f"[{self.symbol}] Entry: Going {signal} @ {price}")
            resp = self._place_order(signal, self.quantity, price)
            if resp and resp.get('status') == 'success':
                self.position = "LONG" if signal == "BUY" else "SHORT"

    def _place_order(self, transaction_type, qty, price=0):
        """
        Places an order with retry logic and optional limit buffer.
        """
        max_retries = 3

        if self.order_type == "LIMIT":
            p = float(price)
            if transaction_type == "BUY":
                p = p * (1 + self.limit_buffer / 100.0)
            elif transaction_type == "SELL":
                p = p * (1 - self.limit_buffer / 100.0)
            limit_price = f"{p:.2f}"
        else:
            limit_price = "0"

        for attempt in range(1, max_retries + 1):
            try:
                log.info(f"[{self.symbol}] Placing Order ({transaction_type}) @ {price}, Attempt {attempt}/{max_retries}...")
                resp = self.api.place_order(
                    _variety="regular",
                    _tradingsymbol=self.symbol,
                    _exchange=self.exchange,
                    _transaction_type=transaction_type,
                    _order_type=self.order_type,
                    _quantity=qty,
                    _product=self.product_type,
                    _validity="DAY",
                    _price=limit_price,
                    _trigger_price="0",
                    _disclosed_quantity="0",
                    _tag="mStock_Supertrend_Bot"
                )

                resp_json = resp.json()
                if isinstance(resp_json, list):
                    if len(resp_json) > 0:
                        resp_json = resp_json[0]
                    else:
                        log.error(f"[{self.symbol}] Received empty list response from API.")
                        return None

                if resp_json.get('status') == 'success':
                    log.info(f"[{self.symbol}] Order Placed Successfully: {resp_json}")
                    return resp_json
                else:
                    log.error(f"[{self.symbol}] API rejected order: {resp_json}")
                    return None

            except Exception as e:
                error_msg = str(e)
                if "Connection aborted" in error_msg or "RemoteDisconnected" in error_msg or "ConnectionError" in error_msg:
                    log.warning(f"[{self.symbol}] Connection lost during order placement. Retrying... ({error_msg})")
                    time.sleep(1)
                else:
                    log.error(f"[{self.symbol}] Critical Error in Order Placement: {e}")
                    break

        log.error(f"[{self.symbol}] Failed to place order after {max_retries} attempts.")
        return None

    def _monitor_open_position(self, ltp):
        """Simulated Bracket Order Logic (SL/TP)"""
        if self.position == "FLAT": return
        pass

    def check_eod(self):
        """Check End of Day Square off"""
        now_str = datetime.datetime.now(tz=ZoneInfo('Asia/Kolkata')).strftime("%H:%M")

        if now_str >= self.square_off_time and self.position != "FLAT":
            log.info(f"[{self.symbol}] EOD Reached. Squaring off.")
            exit_price = 0
            if self.current_candle:
                exit_price = self.current_candle['close']

            if self.position == "LONG":
                self._place_order("SELL", self.quantity, exit_price)
            elif self.position == "SHORT":
                self._place_order("BUY", self.quantity, exit_price)

            self.position = "FLAT"

import requests
import re
import json
import html
import csv
import os
import time
import datetime
import logging
import threading
from zoneinfo import ZoneInfo

# Configure Logger
log = logging.getLogger(__name__)

class ChartinkScreenerStrategy:
    """
    Dynamic Intraday Stock-Buying Strategy powered by Chartink Live Screener.
    - Periodically refreshes Chartink screener link at link_refresh_period
    - Selects candidate stocks from the Top 10 results
    - Ensures a stock is never repeated once bought in a day
    - Manages Stoploss, Target, and Trailing Stoploss
    - Squares off all positions at exit_time (EOD)
    """

    CACHE_FILE = ".cache/chartink_traded_today.json"

    def __init__(self, mconnect_obj, ticker_obj=None, instrument_csv="instrument_master.csv", **settings):
        self.api = mconnect_obj
        self.ticker = ticker_obj
        self.instrument_csv = instrument_csv

        # Strategy Parameters
        self.url = settings.get('screener_url', 'https://chartink.com/screener/super-528602451')
        self.exchange = settings.get('exchange', 'NSE')
        self.product_type = settings.get('product_type', 'MIS')
        self.order_type = settings.get('order_type', 'MARKET')
        self.quantity = str(settings.get('quantity', 1))
        
        self.sl_pct = float(settings.get('sl_percentage', 1.0))
        self.tp_pct = float(settings.get('tp_percentage', 2.0))
        self.tsl_pct = float(settings.get('trailing_sl_percentage', 0.5))
        self.refresh_period = int(settings.get('link_refresh_period', 60))
        self.entry_time = settings.get('entry_time', '09:20')
        self.exit_time = settings.get('exit_time', '15:15')
        self.max_open_positions = int(settings.get('max_open_positions', 5))
        self.max_trades_per_day = int(settings.get('max_trades_per_day', 10))
        self.limit_buffer = float(settings.get('limit_buffer_percentage', 0.1))

        # State
        self.positions = {}          # token_id (int) -> position dict
        self.traded_today = set()    # Set of uppercase symbol strings bought today
        self.symbol_cache = {}       # (exchange, symbol) -> {'token': str, 'lot_size': str}
        self.running = False
        self.scanner_thread = None

        # HTTP Session for Chartink
        self.http_session = requests.Session()
        self.http_session.headers.update({
            'User-Agent': 'Mozilla/5.0 (Windows NT 10.0; Win64; x64) AppleWebKit/537.36 (KHTML, like Gecko) Chrome/120.0.0.0 Safari/537.36'
        })

        # Load Instrument Master into Memory for fast O(1) lookups
        self._load_symbol_cache()

        # Restore traded today set for current date
        self._load_traded_today()

        log.info(
            f"Initialized Chartink Strategy | URL: {self.url} | "
            f"Exch: {self.exchange} | Product: {self.product_type} | Qty: {self.quantity} | "
            f"SL: {self.sl_pct}% | TP: {self.tp_pct}% | TSL: {self.tsl_pct}% | "
            f"Refresh: {self.refresh_period}s | Window: {self.entry_time} - {self.exit_time} | "
            f"Max Open: {self.max_open_positions} | Max Daily: {self.max_trades_per_day}"
        )

    def set_ticker(self, ticker_obj):
        """Sets or updates the MTicker reference"""
        self.ticker = ticker_obj

    def _load_symbol_cache(self):
        """Builds in-memory index of instrument_master.csv for fast lookup"""
        if not os.path.exists(self.instrument_csv):
            log.warning(f"Instrument master file {self.instrument_csv} not found.")
            return

        try:
            with open(self.instrument_csv, 'r', encoding='utf-8') as f:
                reader = csv.reader(f)
                for row in reader:
                    if not row or len(row) < 3: continue
                    token = row[0]
                    sym = row[2]
                    lot = row[8] if len(row) > 8 else '1'
                    exch = row[-1]
                    self.symbol_cache[(exch, sym)] = {
                        'token': token,
                        'lot_size': lot
                    }
            log.info(f"Loaded {len(self.symbol_cache)} symbols into cache.")
        except Exception as e:
            log.error(f"Error loading instrument cache: {e}")

    def _load_traded_today(self):
        """Loads traded symbols for today from disk cache"""
        os.makedirs(".cache", exist_ok=True)
        today_str = datetime.datetime.now(tz=ZoneInfo('Asia/Kolkata')).strftime("%Y-%m-%d")
        if os.path.exists(self.CACHE_FILE):
            try:
                with open(self.CACHE_FILE, 'r') as f:
                    data = json.load(f)
                if data.get('date') == today_str:
                    self.traded_today = set(data.get('symbols', []))
                    log.info(f"Restored {len(self.traded_today)} traded symbols for today: {self.traded_today}")
                else:
                    self.traded_today = set()
            except Exception as e:
                log.error(f"Failed to load traded cache: {e}")
                self.traded_today = set()

    def _save_traded_today(self):
        """Persists traded symbols to disk cache"""
        os.makedirs(".cache", exist_ok=True)
        today_str = datetime.datetime.now(tz=ZoneInfo('Asia/Kolkata')).strftime("%Y-%m-%d")
        try:
            with open(self.CACHE_FILE, 'w') as f:
                json.dump({'date': today_str, 'symbols': list(self.traded_today)}, f, indent=2)
        except Exception as e:
            log.error(f"Failed to save traded cache: {e}")

    def fetch_screener_candidates(self):
        """
        Queries Chartink screener link and returns the Top 10 candidate stocks.
        """
        try:
            # Step 1: GET screener page to obtain fresh CSRF token and atlas_query
            resp_get = self.http_session.get(self.url, timeout=10)
            if resp_get.status_code != 200:
                log.error(f"Chartink GET request failed with HTTP status: {resp_get.status_code}")
                return []

            csrf_match = re.search(r'name="csrf-token" content="([^"]+)"', resp_get.text)
            if not csrf_match:
                log.error("Could not find csrf-token in Chartink response.")
                return []
            csrf_token = csrf_match.group(1)

            scan_match = re.search(r':scan-json="([^"]+)"', resp_get.text)
            if not scan_match:
                log.error("Could not find :scan-json in Chartink response.")
                return []

            data_json = json.loads(html.unescape(scan_match.group(1)))
            atlas_query = data_json.get('atlas_query')
            if not atlas_query:
                log.error("atlas_query is empty in Chartink metadata.")
                return []

            # Step 2: POST to process endpoint to fetch live matching stocks
            process_url = 'https://chartink.com/screener/process'
            post_headers = {
                'X-CSRF-TOKEN': csrf_token,
                'Referer': self.url,
                'X-Requested-With': 'XMLHttpRequest'
            }

            resp_post = self.http_session.post(
                process_url,
                headers=post_headers,
                data={'scan_clause': atlas_query},
                timeout=12
            )

            if resp_post.status_code != 200:
                log.error(f"Chartink POST failed with status: {resp_post.status_code}")
                return []

            stocks = resp_post.json().get('data', [])
            log.info(f"Chartink scan completed. Total matching stocks: {len(stocks)}")
            # Return up to top 10 stocks as requested
            return stocks[:10]

        except Exception as e:
            log.error(f"Error fetching Chartink screener: {e}")
            return []

    def scan_and_execute(self, strategies_dict=None):
        """
        Executes one scan iteration:
        1. Checks time window
        2. Refreshes screener
        3. Identifies new stocks from Top 10
        4. Places BUY orders for non-repeated candidates
        5. Registers active positions and dynamic WebSocket subscriptions
        """
        now = datetime.datetime.now(tz=ZoneInfo('Asia/Kolkata'))
        now_str = now.strftime("%H:%M")

        # Time Window Check
        if now_str < self.entry_time:
            log.info(f"Current time {now_str} is before entry_time {self.entry_time}. Waiting...")
            return

        if now_str >= self.exit_time:
            log.info(f"Current time {now_str} is at or past exit_time {self.exit_time}. No new entries.")
            return

        # Capacity Check
        if len(self.positions) >= self.max_open_positions:
            log.info(f"Max open positions reached ({len(self.positions)}/{self.max_open_positions}). Skipping scan entries.")
            return

        if len(self.traded_today) >= self.max_trades_per_day:
            log.info(f"Max daily trades reached ({len(self.traded_today)}/{self.max_trades_per_day}). No more entries today.")
            return

        # Fetch Top 10 from Screener
        candidates = self.fetch_screener_candidates()
        if not candidates:
            log.info("No candidates returned from screener.")
            return

        for stock in candidates:
            if len(self.positions) >= self.max_open_positions:
                log.info("Reached maximum concurrent positions during order processing.")
                break

            if len(self.traded_today) >= self.max_trades_per_day:
                break

            symbol = str(stock.get('nsecode', '')).strip().upper()
            if not symbol: continue

            # Rule 3: Don't repeat if bought once today
            if symbol in self.traded_today:
                log.debug(f"[{symbol}] Already bought today. Skipping (single-buy rule).")
                continue

            # Lookup Token in symbol_cache
            cache_key = (self.exchange, symbol)
            token_info = self.symbol_cache.get(cache_key)
            if not token_info:
                log.warning(f"[{symbol}] Token not found in instrument master for {self.exchange}. Skipping.")
                continue

            token_id = token_info['token']
            int_token = int(token_id)
            indicative_price = float(stock.get('close', 0))

            log.info(f"[{symbol}] Candidate selected from Top 10! Indicative Price: {indicative_price}. Placing BUY order...")

            # Place BUY Order
            resp = self._place_order("BUY", symbol, self.quantity, indicative_price)
            if resp and resp.get('status') == 'success':
                entry_price = indicative_price
                initial_sl = round(entry_price * (1.0 - self.sl_pct / 100.0), 2)
                target = round(entry_price * (1.0 + self.tp_pct / 100.0), 2)

                # Record Position
                pos = {
                    'symbol': symbol,
                    'token': token_id,
                    'int_token': int_token,
                    'exchange': self.exchange,
                    'entry_price': entry_price,
                    'highest_price': entry_price,
                    'current_sl': initial_sl,
                    'target_price': target,
                    'quantity': self.quantity,
                    'entry_time': now
                }
                self.positions[int_token] = pos
                self.traded_today.add(symbol)
                self._save_traded_today()

                log.info(
                    f"[{symbol}] Position OPENED: Bought Qty {self.quantity} @ ~{entry_price:.2f} | "
                    f"Target: {target:.2f} | SL: {initial_sl:.2f} | TSL: {self.tsl_pct}%"
                )

                # Register in global strategies dispatcher if provided
                if strategies_dict is not None:
                    strategies_dict[int_token] = self

                # Subscribe dynamically to WebSocket ticker
                self._subscribe_token(int_token)

    def _subscribe_token(self, int_token):
        """Dynamically subscribes a newly bought token to WebSocket ticker"""
        if not self.ticker:
            log.warning(f"Ticker object not attached; could not dynamically subscribe token {int_token}")
            return

        try:
            # Thread-safe Twisted execution if reactor is running
            from twisted.internet import reactor
            if reactor.running:
                reactor.callFromThread(self.ticker.subscribe, [int_token])
                reactor.callFromThread(self.ticker.set_mode, self.ticker.MODE_LTP, [int_token])
            else:
                self.ticker.subscribe([int_token])
                self.ticker.set_mode(self.ticker.MODE_LTP, [int_token])

            log.info(f"Subscribed token {int_token} to WebSocket stream successfully.")
        except Exception as e:
            log.error(f"Failed to subscribe token {int_token}: {e}")

    def process_tick(self, tick_data):
        """
        Receives live WebSocket ticks and manages:
        1. Target Exit
        2. Stoploss Exit
        3. Trailing Stoploss updating
        """
        try:
            token = tick_data.get('instrument_token')
            if not token or token not in self.positions:
                return

            ltp = float(tick_data.get('last_price', 0))
            if ltp <= 0: return

            pos = self.positions[token]
            symbol = pos['symbol']

            # Update Highest Price
            if ltp > pos['highest_price']:
                pos['highest_price'] = ltp

            # Trailing Stoploss Logic
            if self.tsl_pct > 0:
                trailed_sl = round(pos['highest_price'] * (1.0 - self.tsl_pct / 100.0), 2)
                if trailed_sl > pos['current_sl']:
                    old_sl = pos['current_sl']
                    pos['current_sl'] = trailed_sl
                    log.info(f"[{symbol}] Trailed SL updated: {old_sl:.2f} -> {trailed_sl:.2f} (Peak: {pos['highest_price']:.2f})")

            # 1. Target Hit Check
            if ltp >= pos['target_price']:
                log.info(f"[{symbol}] TARGET REACHED! LTP: {ltp:.2f} >= Target: {pos['target_price']:.2f}. Exiting...")
                self._exit_position(pos, ltp, reason="TARGET_HIT")
                return

            # 2. Stoploss / Trailed SL Hit Check
            if ltp <= pos['current_sl']:
                log.info(f"[{symbol}] STOPLOSS HIT! LTP: {ltp:.2f} <= SL: {pos['current_sl']:.2f}. Exiting...")
                self._exit_position(pos, ltp, reason="SL_HIT")
                return

        except Exception as e:
            log.error(f"Error in process_tick for Chartink strategy: {e}")

    def _exit_position(self, pos, ltp, reason="EXIT"):
        """Squares off an open position via SELL order and cleans up state"""
        symbol = pos['symbol']
        int_token = pos['int_token']
        qty = pos['quantity']

        log.info(f"[{symbol}] Squaring off position ({reason}) @ {ltp:.2f} (Qty: {qty})...")
        resp = self._place_order("SELL", symbol, qty, ltp)
        if resp and resp.get('status') == 'success':
            pnl_pct = ((ltp - pos['entry_price']) / pos['entry_price']) * 100.0
            log.info(f"[{symbol}] Exit Successful ({reason}). Realized Est. Return: {pnl_pct:+.2f}%")
            if int_token in self.positions:
                del self.positions[int_token]

    def check_eod(self):
        """End of Day Square-Off: liquidates all remaining active positions"""
        now_str = datetime.datetime.now(tz=ZoneInfo('Asia/Kolkata')).strftime("%H:%M")

        if now_str >= self.exit_time and self.positions:
            log.info(f"EOD Square-Off reached ({self.exit_time}). Closing all {len(self.positions)} active positions...")
            for pos in list(self.positions.values()):
                self._exit_position(pos, pos.get('highest_price', 0), reason="EOD_SQUAREOFF")

    def _place_order(self, transaction_type, symbol, qty, price=0):
        """Places an order with retry logic and optional limit buffer"""
        max_retries = 3

        if self.order_type == "LIMIT":
            p = float(price)
            if transaction_type == "BUY":
                p = p * (1.0 + self.limit_buffer / 100.0)
            elif transaction_type == "SELL":
                p = p * (1.0 - self.limit_buffer / 100.0)
            limit_price = f"{p:.2f}"
        else:
            limit_price = "0"

        for attempt in range(1, max_retries + 1):
            try:
                log.info(f"[{symbol}] Placing Order ({transaction_type}) Qty: {qty} @ {price}, Attempt {attempt}/{max_retries}...")
                resp = self.api.place_order(
                    _variety="regular",
                    _tradingsymbol=symbol,
                    _exchange=self.exchange,
                    _transaction_type=transaction_type,
                    _order_type=self.order_type,
                    _quantity=str(qty),
                    _product=self.product_type,
                    _validity="DAY",
                    _price=limit_price,
                    _trigger_price="0",
                    _disclosed_quantity="0",
                    _tag="mStock_Chartink_Bot"
                )

                resp_json = resp.json()
                if isinstance(resp_json, list):
                    if len(resp_json) > 0:
                        resp_json = resp_json[0]
                    else:
                        log.error(f"[{symbol}] Received empty list response from API.")
                        return None

                if resp_json.get('status') == 'success':
                    log.info(f"[{symbol}] Order Placed Successfully: {resp_json}")
                    return resp_json
                else:
                    log.error(f"[{symbol}] API rejected order: {resp_json}")
                    return None

            except Exception as e:
                error_msg = str(e)
                if "Connection aborted" in error_msg or "RemoteDisconnected" in error_msg or "ConnectionError" in error_msg:
                    log.warning(f"[{symbol}] Connection lost during order placement. Retrying... ({error_msg})")
                    time.sleep(1)
                else:
                    log.error(f"[{symbol}] Critical Error in Order Placement: {e}")
                    break

        log.error(f"[{symbol}] Failed to place order after {max_retries} attempts.")
        return None

    def start_scanner(self, strategies_dict=None):
        """Starts the background periodic screener refresh loop"""
        if self.running:
            return

        self.running = True

        def _loop():
            log.info("Chartink Screener background polling loop started.")
            while self.running:
                try:
                    self.scan_and_execute(strategies_dict)
                    self.check_eod()
                except Exception as e:
                    log.error(f"Error in Chartink scanner loop: {e}", exc_info=True)
                
                time.sleep(self.refresh_period)

        self.scanner_thread = threading.Thread(target=_loop, daemon=True)
        self.scanner_thread.start()

    def stop_scanner(self):
        """Stops the background scanner loop"""
        self.running = False

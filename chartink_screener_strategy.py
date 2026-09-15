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
    POSITIONS_CACHE_FILE = ".cache/chartink_positions.json"

    def __init__(self, mconnect_obj, ticker_obj=None, instrument_csv="instrument_master.csv", **settings):
        self.api = mconnect_obj
        self.ticker = ticker_obj
        self.instrument_csv = instrument_csv

        # Strategy Parameters
        self.url = settings.get('screener_url', 'https://chartink.com/screener/super-528602451')
        self.exchange = settings.get('exchange', 'NSE')
        self.product_type = settings.get('product_type', 'MIS')
        self.product_cascade = settings.get('product_cascade', ['MIS', 'MTF', 'CNC'])
        self.order_type = settings.get('order_type', 'MARKET')
        self.quantity = str(settings.get('quantity', 1))
        
        self.sl_pct = float(settings.get('sl_percentage', 1.0))
        self.tp_pct = float(settings.get('tp_percentage', 2.0))
        self.tsl_pct = float(settings.get('trailing_sl_percentage', 0.5))
        self.move_sl_to_cost_pct = float(settings.get('move_sl_to_cost_at_pct', 0.0))
        self.rate_poll_interval = int(settings.get('rate_poll_interval', 5))
        self.reconcile_broker_positions = bool(settings.get('reconcile_broker_positions', True))
        self.eod_squareoff_delivery = bool(settings.get('eod_squareoff_delivery', False))
        self.refresh_period = int(settings.get('link_refresh_period', 60))
        self.entry_time = settings.get('entry_time', '09:20')
        self.exit_time = settings.get('exit_time', '15:15')
        self.max_open_positions = int(settings.get('max_open_positions', 5))
        self.max_trades_per_day = int(settings.get('max_trades_per_day', 10))
        self.limit_buffer = float(settings.get('limit_buffer_percentage', 0.1))
        self.paper_trading = bool(settings.get('paper_trading', False))
        self.order_variety = settings.get('order_variety', 'regular')

        # State
        self.positions = {}          # token_id (int) -> position dict
        self.traded_today = set()    # Set of uppercase symbol strings bought today
        self.symbol_cache = {}       # (exchange, symbol) -> {'token': str, 'lot_size': str, 'series': str, 'trading_symbol': str}
        self.running = False
        self.scanner_thread = None
        self.safety_thread = None
        self.last_broker_sync_time = 0

        # HTTP Session for Chartink
        self.http_session = requests.Session()
        self.http_session.headers.update({
            'User-Agent': 'Mozilla/5.0 (Windows NT 10.0; Win64; x64) AppleWebKit/537.36 (KHTML, like Gecko) Chrome/120.0.0.0 Safari/537.36'
        })

        # Load Instrument Master into Memory for fast O(1) lookups
        self._load_symbol_cache()

        # Restore traded today set for current date
        self._load_traded_today()

        # Restore active open positions from cache
        self._load_positions()

        log.info(
            f"Initialized Chartink Strategy | URL: {self.url} | "
            f"Exch: {self.exchange} | Cascade: {self.product_cascade} | Qty: {self.quantity} | "
            f"SL: {self.sl_pct}% | TP: {self.tp_pct}% | TSL: {self.tsl_pct}% | "
            f"CostLock: {self.move_sl_to_cost_pct}% | RatePoll: {self.rate_poll_interval}s | "
            f"EOD Delivery Off: {self.eod_squareoff_delivery} | "
            f"Refresh: {self.refresh_period}s | Window: {self.entry_time} - {self.exit_time} | "
            f"Max Open: {self.max_open_positions} | Max Daily: {self.max_trades_per_day} | "
            f"Paper Trading: {self.paper_trading}"
        )

    def set_ticker(self, ticker_obj):
        """Sets or updates the MTicker reference and subscribes active open positions"""
        self.ticker = ticker_obj
        if self.ticker and self.positions:
            log.info(f"Subscribing restored open positions to WebSocket ticker: {list(self.positions.keys())}")
            for int_token in list(self.positions.keys()):
                self._subscribe_token(int_token)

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
                    series = row[9] if len(row) > 9 and row[9] else 'EQ'
                    exch = row[-1]

                    # For NSE equities, mStock requires the exchange trading symbol format: SYMBOL-SERIES (e.g. WABAG-EQ, MENONBE-BE)
                    if exch == 'NSE' and not sym.endswith(f"-{series}") and not sym.endswith("FUT") and not sym.endswith("CE") and not sym.endswith("PE"):
                        trading_sym = f"{sym}-{series}"
                    else:
                        trading_sym = sym

                    self.symbol_cache[(exch, sym)] = {
                        'token': token,
                        'lot_size': lot,
                        'series': series,
                        'trading_symbol': trading_sym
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

    def _load_positions(self):
        """Restores open positions from disk cache"""
        os.makedirs(".cache", exist_ok=True)
        if not os.path.exists(self.POSITIONS_CACHE_FILE):
            return

        try:
            with open(self.POSITIONS_CACHE_FILE, 'r') as f:
                data = json.load(f)
            saved_positions = data.get('positions', {})
            restored_count = 0
            for token_str, pos in saved_positions.items():
                try:
                    int_token = int(token_str)
                    pos['int_token'] = int_token
                    self.positions[int_token] = pos
                    restored_count += 1
                except Exception:
                    continue
            if restored_count > 0:
                pos_summary = [(p['symbol'], p.get('product_type', 'MIS'), p.get('entry_price', 0), p.get('current_sl', 0)) for p in self.positions.values()]
                log.info(f"Restored {restored_count} active positions from cache: {pos_summary}")
        except Exception as e:
            log.error(f"Failed to load positions cache: {e}")

    def _save_positions(self):
        """Persists open positions to disk cache"""
        os.makedirs(".cache", exist_ok=True)
        today_str = datetime.datetime.now(tz=ZoneInfo('Asia/Kolkata')).strftime("%Y-%m-%d")
        try:
            serializable_pos = {}
            for token, p in self.positions.items():
                item = dict(p)
                if isinstance(item.get('entry_time'), (datetime.datetime, datetime.date)):
                    item['entry_time'] = item['entry_time'].isoformat()
                serializable_pos[str(token)] = item

            payload = {
                'date': today_str,
                'positions': serializable_pos
            }
            with open(self.POSITIONS_CACHE_FILE, 'w') as f:
                json.dump(payload, f, indent=2)
        except Exception as e:
            log.error(f"Failed to save positions cache: {e}")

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
            trading_symbol = token_info.get('trading_symbol', symbol)
            indicative_price = float(stock.get('close', 0))

            log.info(f"[{symbol}] Candidate selected from Top 10! Indicative Price: {indicative_price} | Trading Symbol: {trading_symbol}. Placing BUY order via cascade...")

            # Place BUY Order using cascade: MIS -> MTF -> CNC
            resp, executed_product = self._place_buy_cascade(trading_symbol, self.quantity, indicative_price)
            if resp and resp.get('status') == 'success':
                entry_price = self._resolve_entry_price(resp, trading_symbol, indicative_price)
                initial_sl = round(entry_price * (1.0 - self.sl_pct / 100.0), 2)
                target = round(entry_price * (1.0 + self.tp_pct / 100.0), 2)

                # Record Position
                pos = {
                    'symbol': symbol,
                    'trading_symbol': trading_symbol,
                    'token': token_id,
                    'int_token': int_token,
                    'exchange': self.exchange,
                    'product_type': executed_product,
                    'entry_price': entry_price,
                    'highest_price': entry_price,
                    'initial_sl': initial_sl,
                    'current_sl': initial_sl,
                    'target_price': target,
                    'quantity': self.quantity,
                    'entry_time': now.isoformat() if hasattr(now, 'isoformat') else str(now),
                    'sl_moved_to_cost': False
                }
                self.positions[int_token] = pos
                self.traded_today.add(symbol)
                self._save_traded_today()
                self._save_positions()

                log.info(
                    f"[{symbol}] Position OPENED: Product [{executed_product}] | Bought Qty {self.quantity} @ ~{entry_price:.2f} | "
                    f"Target: {target:.2f} (+{self.tp_pct}%) | SL: {initial_sl:.2f} (-{self.sl_pct}%) | "
                    f"TSL: {self.tsl_pct}% | CostLock: {self.move_sl_to_cost_pct}%"
                )

                # Register in global strategies dispatcher if provided
                if strategies_dict is not None:
                    strategies_dict[int_token] = self

                # Subscribe dynamically to WebSocket ticker
                self._subscribe_token(int_token)

    def _resolve_entry_price(self, order_resp, trading_symbol, fallback_price):
        """
        Attempts to retrieve the actual executed fill price from order details.
        Falls back to fallback_price if not immediately available or paper trading.
        """
        order_id = None
        if isinstance(order_resp, dict):
            order_id = order_resp.get('data', {}).get('order_id') or order_resp.get('order_id')

        if order_id and not str(order_id).startswith("SIM_"):
            try:
                time.sleep(0.3)
                details_resp = self.api.get_order_details(order_id)
                if details_resp and hasattr(details_resp, 'json'):
                    det_json = details_resp.json()
                    data = det_json.get('data')
                    if isinstance(data, list) and len(data) > 0:
                        data = data[0]
                    if isinstance(data, dict):
                        avg_prc = float(data.get('avg_price', 0) or data.get('average_price', 0) or data.get('price', 0))
                        if avg_prc > 0:
                            log.info(f"[{trading_symbol}] Reconciled actual fill price: {avg_prc:.2f} (from Order {order_id})")
                            return avg_prc
            except Exception as e:
                log.debug(f"[{trading_symbol}] Could not fetch order fill price ({e}); using fallback.")

        return float(fallback_price)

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

    def _evaluate_position_price(self, pos, ltp, source="WS"):
        """
        Evaluates latest price against Target, Stoploss, Breakeven, and Trailing SL.
        Source can be 'WS' (WebSocket) or 'REST' (REST safety polling).
        Returns True if position was exited, False otherwise.
        """
        try:
            symbol = pos['symbol']
            entry_price = float(pos['entry_price'])
            ltp = float(ltp)
            if ltp <= 0:
                return False

            # 1. Update Highest Peak Price
            if ltp > pos['highest_price']:
                pos['highest_price'] = ltp

            # 2. Breakeven Lock-in (Move Stoploss to Cost)
            if self.move_sl_to_cost_pct > 0 and not pos.get('sl_moved_to_cost', False):
                breakeven_trigger = round(entry_price * (1.0 + self.move_sl_to_cost_pct / 100.0), 2)
                if ltp >= breakeven_trigger:
                    if entry_price > pos['current_sl']:
                        old_sl = pos['current_sl']
                        pos['current_sl'] = entry_price
                        pos['sl_moved_to_cost'] = True
                        self._save_positions()
                        log.info(
                            f"[{symbol}] BREAKEVEN LOCK (+{self.move_sl_to_cost_pct}% gain reached)! "
                            f"Stoploss moved to entry cost: {old_sl:.2f} -> {entry_price:.2f} (LTP: {ltp:.2f})"
                        )

            # 3. Dynamic Trailing Stoploss
            if self.tsl_pct > 0:
                trailed_sl = round(pos['highest_price'] * (1.0 - self.tsl_pct / 100.0), 2)
                if trailed_sl > pos['current_sl']:
                    old_sl = pos['current_sl']
                    pos['current_sl'] = trailed_sl
                    self._save_positions()
                    log.info(f"[{symbol}] Trailed SL updated ({source}): {old_sl:.2f} -> {trailed_sl:.2f} (Peak: {pos['highest_price']:.2f})")

            # 4. Target Hit Check
            if ltp >= pos['target_price']:
                log.info(f"[{symbol}] TARGET REACHED ({source})! LTP: {ltp:.2f} >= Target: {pos['target_price']:.2f}. Exiting...")
                self._exit_position(pos, ltp, reason="TARGET_HIT")
                return True

            # 5. Stoploss Hit Check
            if ltp <= pos['current_sl']:
                reason = "TRAILING_SL_HIT" if pos.get('sl_moved_to_cost') or pos['current_sl'] > pos.get('initial_sl', 0) else "SL_HIT"
                log.info(f"[{symbol}] {reason} ({source})! LTP: {ltp:.2f} <= SL: {pos['current_sl']:.2f}. Exiting...")
                self._exit_position(pos, ltp, reason=reason)
                return True

        except Exception as e:
            log.error(f"Error evaluating price for {pos.get('symbol', 'unknown')}: {e}")

        return False

    def process_tick(self, tick_data):
        """
        Receives live WebSocket ticks and delegates to _evaluate_position_price.
        """
        try:
            token = tick_data.get('instrument_token')
            if not token or token not in self.positions:
                return

            ltp = float(tick_data.get('last_price', 0))
            if ltp <= 0:
                return

            pos = self.positions[token]
            self._evaluate_position_price(pos, ltp, source="WS_TICK")

        except Exception as e:
            log.error(f"Error in process_tick for Chartink strategy: {e}")

    def _poll_rates_safety_net(self):
        """
        Fail-safe monitoring: Queries REST API get_ltp periodically.
        Ensures Target, Stoploss, and Trailing SL are executed even if WebSocket drops or stalls.
        """
        if not self.positions:
            return

        ltp_queries = []
        token_lookup = {}
        for token, pos in list(self.positions.items()):
            query = f"{pos['exchange']}:{pos['trading_symbol']}"
            ltp_queries.append(query)
            token_lookup[query] = pos
            token_lookup[pos['trading_symbol']] = pos

        try:
            resp = self.api.get_ltp(ltp_queries)
            if not resp:
                return

            data = resp.json() if hasattr(resp, 'json') else resp
            quote_data = data.get('data', {}) if isinstance(data, dict) else {}

            if isinstance(quote_data, dict):
                for query_key, quote in quote_data.items():
                    pos = token_lookup.get(query_key)
                    if not pos and ':' in query_key:
                        pos = token_lookup.get(query_key.split(':')[-1])
                    if pos:
                        ltp = 0
                        if isinstance(quote, dict):
                            ltp = float(quote.get('last_price', 0) or quote.get('ltp', 0))
                        elif isinstance(quote, (int, float)):
                            ltp = float(quote)
                        if ltp > 0:
                            self._evaluate_position_price(pos, ltp, source="REST_SAFETY_NET")
            elif isinstance(quote_data, list):
                for item in quote_data:
                    sym_name = item.get('trading_symbol') or item.get('symbol') or item.get('instrument')
                    pos = token_lookup.get(sym_name)
                    if pos:
                        ltp = float(item.get('last_price', 0) or item.get('ltp', 0))
                        if ltp > 0:
                            self._evaluate_position_price(pos, ltp, source="REST_SAFETY_NET")
        except Exception as e:
            log.debug(f"REST rate safety net polling check: {e}")

    def sync_broker_positions(self):
        """
        Reconciles internal tracked positions with broker's live net positions.
        Detects if a user manually squared off a position on the broker app/terminal.
        """
        if not self.reconcile_broker_positions or not self.positions:
            return

        now_ts = time.time()
        if now_ts - self.last_broker_sync_time < 30:
            return
        self.last_broker_sync_time = now_ts

        try:
            resp = self.api.get_net_position()
            if not resp:
                return
            data = resp.json() if hasattr(resp, 'json') else resp
            pos_list = data.get('data', []) if isinstance(data, dict) else []
            if not isinstance(pos_list, list):
                return

            broker_net_map = {}
            for bp in pos_list:
                tsym = bp.get('tradingsymbol') or bp.get('trading_symbol') or bp.get('symbol')
                if tsym:
                    try:
                        net_qty = int(bp.get('netqty', 0) or bp.get('net_quantity', 0) or bp.get('quantity', 0))
                        broker_net_map[tsym.upper()] = net_qty
                    except (ValueError, TypeError):
                        pass

            for token, pos in list(self.positions.items()):
                tsym = pos['trading_symbol'].upper()
                if tsym in broker_net_map:
                    broker_qty = broker_net_map[tsym]
                    if broker_qty <= 0:
                        log.warning(
                            f"[{pos['symbol']}] Position detected closed externally on broker terminal (Broker Net Qty: {broker_qty}). "
                            f"Removing from active strategy tracking."
                        )
                        del self.positions[token]
                        self._save_positions()
        except Exception as e:
            log.debug(f"Broker position sync error: {e}")

    def _exit_position(self, pos, ltp, reason="EXIT"):
        """Squares off an open position via SELL order and cleans up state using matching product"""
        symbol = pos['symbol']
        trading_symbol = pos.get('trading_symbol', symbol)
        int_token = pos['int_token']
        qty = pos['quantity']
        product_type = pos.get('product_type', self.product_type)

        log.info(f"[{symbol}] Squaring off position ({reason}) @ {ltp:.2f} (Qty: {qty}, Product: {product_type}) via {trading_symbol}...")
        resp = self._place_order("SELL", trading_symbol, qty, ltp, product_type=product_type)
        if resp and resp.get('status') == 'success':
            pnl_pct = ((ltp - pos['entry_price']) / pos['entry_price']) * 100.0
            log.info(f"[{symbol}] Exit Successful ({reason}). Product: {product_type} | Realized Est. Return: {pnl_pct:+.2f}%")
            if int_token in self.positions:
                del self.positions[int_token]
                self._save_positions()

    def check_eod(self):
        """
        End of Day Square-Off:
        - MIS positions: Mandatory liquidation before 15:15 to avoid broker penalty.
        - MTF / CNC positions: Liquidated only if eod_squareoff_delivery is True; otherwise kept overnight.
        """
        now_str = datetime.datetime.now(tz=ZoneInfo('Asia/Kolkata')).strftime("%H:%M")

        if now_str >= self.exit_time and self.positions:
            for pos in list(self.positions.values()):
                prod = pos.get('product_type', 'MIS')
                if prod == 'MIS':
                    log.info(f"[{pos['symbol']}] EOD Square-Off reached ({self.exit_time}). Liquidating intraday MIS position...")
                    self._exit_position(pos, pos.get('highest_price', 0), reason="EOD_MIS_SQUAREOFF")
                elif self.eod_squareoff_delivery:
                    log.info(f"[{pos['symbol']}] EOD Square-Off reached ({self.exit_time}). Liquidating {prod} position...")
                    self._exit_position(pos, pos.get('highest_price', 0), reason=f"EOD_{prod}_SQUAREOFF")
                else:
                    log.info(
                        f"[{pos['symbol']}] Position held overnight as swing trade (Product: {prod}). "
                        f"Skipping EOD square-off (eod_squareoff_delivery=False)."
                    )

    def _place_buy_cascade(self, trading_symbol, qty, price=0):
        """
        Attempts to buy stock cascading through configured product types:
        1. MIS (Intraday)
        2. MTF (Margin Trading Facility / Pay Later)
        3. CNC (Delivery / Cash & Carry)
        Returns (response_dict, executed_product_type) or (None, None) if all failed.
        """
        cascade_tiers = self.product_cascade if self.product_cascade else [self.product_type]
        attempt_errors = []

        for tier_idx, product in enumerate(cascade_tiers, 1):
            log.info(f"[{trading_symbol}] [CASCADE {tier_idx}/{len(cascade_tiers)}] Attempting BUY via product tier: '{product}' (Qty: {qty})...")
            resp = self._place_order("BUY", trading_symbol, qty, price, product_type=product)

            if resp and resp.get('status') == 'success':
                log.info(f"[{trading_symbol}] BUY order SUCCESS on product tier '{product}'!")
                return resp, product
            else:
                err_desc = resp.get('message', 'Rejected / Failed') if isinstance(resp, dict) else 'Unknown error'
                attempt_errors.append(f"{product}: {err_desc}")
                log.warning(
                    f"[{trading_symbol}] Product tier '{product}' failed ({err_desc}). "
                    f"{'Falling back to next tier...' if tier_idx < len(cascade_tiers) else 'No more tiers remaining.'}"
                )

        log.error(f"[{trading_symbol}] All product cascade tiers failed: {'; '.join(attempt_errors)}")
        return None, None

    def _place_order(self, transaction_type, trading_symbol, qty, price=0, product_type=None):
        """Places an order with retry logic, optional limit buffer, and paper-trading simulation"""
        product = product_type if product_type else self.product_type

        if self.paper_trading:
            sim_order_id = f"SIM_{int(time.time() * 1000)}"
            log.info(f"[{trading_symbol}] [PAPER TRADING] Executed simulated {transaction_type} ({product}) Qty: {qty} @ {price:.2f} (OrderID: {sim_order_id})")
            return {
                'status': 'success',
                'message': 'Simulated Order Success',
                'data': {'order_id': sim_order_id},
                'order_id': sim_order_id,
                'product': product
            }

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
                log.info(f"[{trading_symbol}] Placing Order ({transaction_type} - {product}) Qty: {qty} @ {price}, Attempt {attempt}/{max_retries}...")
                resp = self.api.place_order(
                    _variety=self.order_variety,
                    _tradingsymbol=trading_symbol,
                    _exchange=self.exchange,
                    _transaction_type=transaction_type,
                    _order_type=self.order_type,
                    _quantity=str(qty),
                    _product=product,
                    _validity="DAY",
                    _price=limit_price,
                    _trigger_price="0",
                    _disclosed_quantity="0",
                    _tag="mStock_Chartink_Bot"
                )

                if resp is None:
                    log.error(f"[{trading_symbol}] API returned None response.")
                    continue

                try:
                    if hasattr(resp, 'json'):
                        resp_json = resp.json()
                    elif isinstance(resp, str):
                        resp_json = json.loads(resp)
                    elif isinstance(resp, dict):
                        resp_json = resp
                    else:
                        resp_json = {'status': 'error', 'message': str(resp)}
                except Exception as je:
                    log.error(f"[{trading_symbol}] Failed to parse order response as JSON: {je} (Raw: {getattr(resp, 'text', resp)})")
                    continue

                if isinstance(resp_json, list):
                    if len(resp_json) > 0:
                        resp_json = resp_json[0]
                    else:
                        log.error(f"[{trading_symbol}] Received empty list response from API.")
                        return None

                if resp_json.get('status') == 'success':
                    log.info(f"[{trading_symbol}] Order Placed Successfully ({product}): {resp_json}")
                    return resp_json
                else:
                    log.error(f"[{trading_symbol}] API rejected order ({product}): {resp_json}")
                    # RMS / Business rejection: do not retry same failed product, return immediately for cascade
                    return resp_json

            except Exception as e:
                error_msg = str(e)
                exc_type = type(e).__name__
                if "APIKeyException" in exc_type or "Primary and Secondary IP Address" in error_msg:
                    log.critical(
                        f"[{trading_symbol}] IP ADDRESS MISMATCH ERROR (APIKeyException): {error_msg}\n"
                        f"  -> Please whitelist your public IP in the mStock Developer Console.\n"
                        f"  -> Alternatively, set 'paper_trading: true' in config.yaml to simulate execution."
                    )
                    return {'status': 'error', 'message': error_msg}
                elif "InputException" in exc_type or "Invalid symbol" in error_msg:
                    log.error(f"[{trading_symbol}] Exchange rejected symbol: {error_msg}")
                    return {'status': 'error', 'message': error_msg}
                elif "Connection aborted" in error_msg or "RemoteDisconnected" in error_msg or "ConnectionError" in error_msg:
                    log.warning(f"[{trading_symbol}] Connection lost during order placement. Retrying... ({error_msg})")
                    time.sleep(1)
                else:
                    log.error(f"[{trading_symbol}] Error in Order Placement ({product}): {e}")
                    return {'status': 'error', 'message': error_msg}

        log.error(f"[{trading_symbol}] Failed to place order after attempts.")
        return None

    def start_scanner(self, strategies_dict=None):
        """Starts the background periodic screener refresh loop and safety rate monitor"""
        if self.running:
            return

        self.running = True

        # 1. Background Screener Loop
        def _scanner_loop():
            log.info("Chartink Screener background polling loop started.")
            while self.running:
                try:
                    self.scan_and_execute(strategies_dict)
                    self.check_eod()
                except Exception as e:
                    log.error(f"Error in Chartink scanner loop: {e}", exc_info=True)

                time.sleep(self.refresh_period)

        self.scanner_thread = threading.Thread(target=_scanner_loop, daemon=True)
        self.scanner_thread.start()

        # 2. Background Rate Polling Safety Net & Broker Reconcile Loop
        def _safety_monitor_loop():
            log.info(f"Chartink Rate Safety Net monitor started (Polling every {self.rate_poll_interval}s).")
            while self.running:
                try:
                    self._poll_rates_safety_net()
                    self.sync_broker_positions()
                    self.check_eod()
                except Exception as e:
                    log.error(f"Error in safety rate monitor loop: {e}")

                time.sleep(self.rate_poll_interval)

        self.safety_thread = threading.Thread(target=_safety_monitor_loop, daemon=True)
        self.safety_thread.start()

    def stop_scanner(self):
        """Stops all background scanner and safety threads"""
        self.running = False


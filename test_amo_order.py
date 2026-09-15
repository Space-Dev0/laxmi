"""
test_amo_order.py - Test Script for Placing After Market Orders (AMO) via mStock OpenAPI

Overview:
---------
An After Market Order (AMO) allows traders to place orders outside of standard 
market hours (typically 15:45 PM to 08:59 AM IST for Equity on NSE/BSE).
mStock's Type-A OpenAPI routes AMO orders via:
  - Route:  'openapi/typea/orders/amo'
  - Method: MConnect.place_order(_variety="AMO", ...)

Usage:
------
1. Basic Test (Interactive Mode):
   uv run test_amo_order.py -i

2. Quick CLI Limit Test (Buy 1 share of IDEA at ₹10.00 CNC on NSE):
   uv run test_amo_order.py --symbol IDEA --exchange NSE --txn-type BUY --order-type LIMIT --price 10.0 --qty 1 --product CNC

3. Market AMO Test:
   uv run test_amo_order.py --symbol IDEA --exchange NSE --txn-type BUY --order-type MARKET --qty 1 --product CNC

4. Place and Immediately Cancel Test Order (Safe verification):
   uv run test_amo_order.py --symbol IDEA --price 10.0 --cancel

Note on IP Whitelisting:
------------------------
mStock Type-A OpenAPI validates the caller's public IP address against the 
Primary & Secondary IP configured on your mStock Developer Console.
If you get 'APIKeyException: Primary and Secondary IP Address are not matching',
whitelist your current public IP on the mStock portal or run this script from 
your registered server (e.g. AWS EC2).
"""

import os
import sys
import json
import yaml
import logging
import argparse
from datetime import datetime, timedelta
from zoneinfo import ZoneInfo

# Ensure UTF-8 output on Windows consoles
if hasattr(sys.stdout, "reconfigure"):
    sys.stdout.reconfigure(encoding="utf-8", errors="replace")
if hasattr(sys.stderr, "reconfigure"):
    sys.stderr.reconfigure(encoding="utf-8", errors="replace")

# Import mStock SDK
from tradingapi_a.mconnect import MConnect
import tradingapi_a.exceptions as ex

# Configure logging
logging.basicConfig(
    level=logging.INFO,
    format='%(asctime)s - %(levelname)s - %(message)s',
    handlers=[
        logging.StreamHandler(sys.stdout)
    ]
)
log = logging.getLogger("test_amo")

SESSION_FILE = ".cache/session_cache.json"
CONFIG_FILE = "config.yaml"


def load_config(config_path=CONFIG_FILE):
    """Loads API settings and defaults from config.yaml."""
    if not os.path.exists(config_path):
        log.critical(f"Config file not found: {config_path}")
        sys.exit(1)
    try:
        with open(config_path, 'r') as f:
            return yaml.safe_load(f)
    except Exception as e:
        log.critical(f"Failed to load config from {config_path}: {e}")
        sys.exit(1)


def save_session(access_token):
    """Caches access token with timestamp."""
    try:
        os.makedirs(".cache", exist_ok=True)
        data = {
            "access_token": access_token,
            "timestamp": datetime.now(tz=ZoneInfo("Asia/Kolkata")).isoformat()
        }
        with open(SESSION_FILE, 'w') as f:
            json.dump(data, f, indent=2)
        log.info(f"Session cached to {SESSION_FILE}")
    except Exception as e:
        log.warning(f"Could not cache session: {e}")


def load_session(mconnect, api_key):
    """
    Checks if cached session exists and verifies it via a quick lightweight API call.
    Returns access_token if valid, else None.
    """
    if not os.path.exists(SESSION_FILE):
        return None
    try:
        with open(SESSION_FILE, 'r') as f:
            data = json.load(f)
        token = data.get('access_token')
        if not token:
            return None

        # Temporarily attach to test validity
        mconnect.set_access_token(token)
        mconnect.set_api_key(api_key)
        resp = mconnect.get_fund_summary()
        if resp and resp.json().get('status') == 'success':
            log.info("Active session verified successfully via API cache.")
            return token
        else:
            log.info("Cached session token rejected by server.")
            return None
    except Exception as e:
        log.info(f"Cached session invalid or expired ({e}). Re-authenticating...")
        return None


def authenticate(api_settings):
    """Authenticates with mStock, reusing valid cached session or requesting OTP."""
    mconnect = MConnect()
    api_key = api_settings.get('api_key')
    username = api_settings.get('username')
    password = api_settings.get('password')

    if not api_key:
        log.critical("api_key is missing in config.yaml under api_settings!")
        sys.exit(1)

    cached_token = load_session(mconnect, api_key)
    if cached_token:
        mconnect.set_access_token(cached_token)
        mconnect.set_api_key(api_key)
        return mconnect

    log.info(f"Logging in as user: {username}...")
    try:
        login_resp = mconnect.login(username, password)
        login_json = login_resp.json()
        if login_json.get('status') != 'success':
            log.critical(f"Login failed: {login_json}")
            sys.exit(1)
    except Exception as e:
        log.critical(f"Login request failed: {e}")
        sys.exit(1)

    otp = input("Enter OTP sent to mobile: ").strip()
    try:
        session_resp = mconnect.generate_session(api_key, otp, "W")
        session_json = session_resp.json()
        if session_json.get('status') != 'success':
            log.critical(f"Session generation failed: {session_json}")
            sys.exit(1)
        access_token = session_json.get('data', {}).get('access_token')
        mconnect.set_access_token(access_token)
        mconnect.set_api_key(api_key)
        save_session(access_token)
        log.info("Session generated and saved successfully.")
        return mconnect
    except Exception as e:
        log.critical(f"Failed to generate session: {e}")
        sys.exit(1)


def check_amo_timing_status():
    """
    Checks if current time falls within standard Indian exchange AMO windows.
    Standard Equity AMO Window: ~15:45 PM to 08:59 AM next trading day.
    Normal Market Hours: 09:15 AM to 15:30 PM.
    """
    now = datetime.now(tz=ZoneInfo("Asia/Kolkata"))
    current_time_str = now.strftime("%H:%M:%S")
    current_hm = now.strftime("%H:%M")

    print("\n---------------------------------------------------------")
    print(f"Current India Standard Time (IST): {current_time_str}")

    # Between 09:15 and 15:30 is regular market hours
    if "09:15" <= current_hm <= "15:30":
        print("[WARNING] Standard Market Hours are currently ACTIVE (09:15 - 15:30 IST).")
        print("          Exchanges may reject After Market Orders (AMO) during live market hours.")
        print("          Standard AMO Window is 15:45 PM to 08:59 AM next trading day.")
    else:
        print("[OK] AMO Window ACTIVE: Current time is outside regular market hours.")
        print("     Exchanges accept AMO orders for execution when the market opens next.")
    print("---------------------------------------------------------\n")


def fetch_live_ltp(mconnect, exchange, symbol):
    """Fetches LTP for symbol to aid in limit price selection."""
    queries_to_try = [
        f"{exchange}:{symbol}",
    ]
    if exchange == "NSE" and not symbol.endswith("-EQ") and not symbol.endswith("FUT"):
        queries_to_try.append(f"{exchange}:{symbol}-EQ")

    for q in queries_to_try:
        try:
            resp = mconnect.get_ltp([q])
            data = resp.json().get('data', {})
            if q in data and 'last_price' in data[q]:
                return float(data[q]['last_price'])
        except Exception:
            pass
    return None


def display_order_summary(variety, symbol, exchange, txn_type, order_type, qty, product, price, validity, tag, ltp=None):
    """Prints a structured summary of the order packet."""
    print("=" * 60)
    print("              ORDER DETAILS TO BE PLACED")
    print("=" * 60)
    print(f"  Order Variety    : {variety}  (After Market Order)")
    print(f"  Trading Symbol   : {symbol}")
    print(f"  Exchange         : {exchange}")
    print(f"  Transaction Type : {txn_type}")
    print(f"  Order Type       : {order_type}")
    print(f"  Quantity         : {qty}")
    print(f"  Product Code     : {product} (e.g., CNC=Delivery, MIS=Intraday, NRML=F&O)")
    if order_type == "LIMIT":
        ltp_str = f" [Current LTP: Rs.{ltp:.2f}]" if ltp is not None else ""
        print(f"  Limit Price      : Rs.{price}{ltp_str}")
    else:
        ltp_str = f" [Indicative LTP: Rs.{ltp:.2f}]" if ltp is not None else ""
        print(f"  Price            : 0 (MARKET){ltp_str}")
    print(f"  Validity         : {validity}")
    print(f"  Tag              : {tag}")
    print("=" * 60)


def place_amo_order(mconnect, symbol, exchange, txn_type, order_type, qty, product, price, validity="DAY", tag="AMO_TEST"):
    """
    Places an After Market Order using MConnect.place_order(_variety="AMO").
    Routes internally to openapi/typea/orders/amo.
    """
    price_str = f"{float(price):.2f}" if order_type == "LIMIT" else "0"
    qty_str = str(qty)

    log.info(f"Sending AMO Request for {symbol} ({txn_type} {qty_str} @ {price_str} {order_type})...")

    try:
        resp = mconnect.place_order(
            _variety="AMO",
            _tradingsymbol=symbol,
            _exchange=exchange,
            _transaction_type=txn_type,
            _order_type=order_type,
            _quantity=qty_str,
            _product=product,
            _validity=validity,
            _price=price_str,
            _trigger_price="0",
            _disclosed_quantity="0",
            _tag=tag
        )
    except ex.APIKeyException as e:
        print("\n" + "!" * 65)
        print("[ERROR] IP ADDRESS MISMATCH ERROR (APIKeyException):")
        print(f"   {e}")
        print("\n[TIP] HOW TO FIX:")
        print("   1. mStock Type-A OpenAPI validates your outgoing public IP.")
        print("   2. Go to the mStock Developer Console -> Your API Key Settings.")
        print("   3. Add your current public IP address to the Primary or Secondary IP.")
        print("   4. Alternatively, run this script from your registered server/EC2:")
        print("      e.g. via start_bot.ps1 or: ssh -i laxmi.pem ubuntu@ec2-52-205-10-59...")
        print("!" * 65 + "\n")
        return None
    except Exception as e:
        log.error(f"Unexpected exception placing AMO order: {e}", exc_info=True)
        return None

    # Parse response
    try:
        resp_json = resp.json() if hasattr(resp, 'json') else resp
    except Exception:
        resp_json = resp

    if isinstance(resp_json, list):
        resp_json = resp_json[0] if resp_json else {}

    print("\nAPI Response:")
    print(json.dumps(resp_json, indent=2))

    if resp_json.get('status') == 'success':
        order_id = (
            resp_json.get('data', {}).get('order_id')
            or resp_json.get('order_id')
            or resp_json.get('data', {}).get('order_no')
            or resp_json.get('order_no')
        )
        print("\n" + "=" * 60)
        print("[SUCCESS] AMO Order Placed Successfully!")
        if order_id:
            print(f"   Order ID: {order_id}")
        print("=" * 60 + "\n")
        return order_id or True
    else:
        message = resp_json.get('message') or resp_json.get('data', {}).get('message', 'Unknown rejection')
        print(f"\n[ERROR] ORDER REJECTED BY BROKER: {message}\n")
        return None


def fetch_order_status(mconnect, order_id=None):
    """Fetches order book or specific order status."""
    try:
        log.info("Fetching order book to inspect AMO status...")
        book_resp = mconnect.get_order_book()
        book_data = book_resp.json().get('data') or []
        
        if not book_data:
            print("Order book is currently empty or has no recorded orders.")
            return

        print("\n--- Recent Orders in Order Book ---")
        for order in book_data:
            oid = order.get('order_no') or order.get('order_id')
            tsym = order.get('tradingsymbol')
            status = order.get('status') or order.get('order_status')
            qty = order.get('quantity')
            price = order.get('price')
            variety = order.get('variety', 'N/A')
            print(f"  Order ID: {oid} | Symbol: {tsym} | Variety: {variety} | Status: {status} | Qty: {qty} | Price: {price}")
            if order_id and str(oid) == str(order_id):
                print(f"  --> Placed Test Order Status: {status}")
        print("-----------------------------------\n")
    except Exception as e:
        log.warning(f"Could not fetch order book: {e}")


def cancel_amo_order(mconnect, order_id):
    """Cancels a placed order."""
    if not order_id or order_id is True:
        print("No specific Order ID to cancel.")
        return
    log.info(f"Attempting to cancel test order {order_id}...")
    try:
        resp = mconnect.cancel_order(order_id)
        resp_json = resp.json() if hasattr(resp, 'json') else resp
        print(f"Cancel Response: {resp_json}")
        if resp_json.get('status') == 'success':
            print(f"[OK] Order {order_id} cancelled successfully.")
        else:
            print(f"[WARNING] Cancel response: {resp_json.get('message')}")
    except Exception as e:
        log.error(f"Error cancelling order: {e}")


def interactive_wizard(mconnect):
    """Interactive CLI wizard to configure AMO test parameters step by step."""
    print("\n--- Interactive AMO Order Setup ---")
    symbol = input("Enter Trading Symbol (default: IDEA): ").strip().upper() or "IDEA"
    exchange = input("Enter Exchange [NSE/BSE/NFO] (default: NSE): ").strip().upper() or "NSE"
    txn_type = input("Enter Transaction Type [BUY/SELL] (default: BUY): ").strip().upper() or "BUY"
    order_type = input("Enter Order Type [LIMIT/MARKET] (default: LIMIT): ").strip().upper() or "LIMIT"
    
    # Try fetching LTP to help user
    ltp = fetch_live_ltp(mconnect, exchange, symbol)
    if ltp is not None:
        print(f"[INFO] Latest Price (LTP) for {symbol}: Rs.{ltp:.2f}")

    price = 0.0
    if order_type == "LIMIT":
        default_price = f"{ltp * 0.95:.2f}" if (ltp and txn_type == "BUY") else ("10.0" if not ltp else f"{ltp:.2f}")
        price_input = input(f"Enter Limit Price (default: Rs.{default_price}): ").strip()
        price = float(price_input) if price_input else float(default_price)

    qty_input = input("Enter Quantity (default: 1): ").strip()
    qty = int(qty_input) if qty_input else 1

    default_prod = "NRML" if exchange == "NFO" else "CNC"
    product = input(f"Enter Product [CNC/MIS/NRML] (default: {default_prod}): ").strip().upper() or default_prod

    tag = input("Enter Order Tag (default: AMO_TEST): ").strip() or "AMO_TEST"

    return symbol, exchange, txn_type, order_type, qty, product, price, ltp, tag


def main():
    parser = argparse.ArgumentParser(
        description="Place an After Market Order (AMO) test order via mStock OpenAPI.",
        formatter_class=argparse.ArgumentDefaultsHelpFormatter
    )
    parser.add_argument("-s", "--symbol", type=str, default="IDEA", help="Trading Symbol (e.g. IDEA, SBIN, RELIANCE)")
    parser.add_argument("-e", "--exchange", type=str, choices=["NSE", "BSE", "NFO"], default="NSE", help="Exchange")
    parser.add_argument("-a", "--txn-type", type=str, choices=["BUY", "SELL"], default="BUY", help="Transaction Type")
    parser.add_argument("-t", "--order-type", type=str, choices=["LIMIT", "MARKET"], default="LIMIT", help="Order Type")
    parser.add_argument("-q", "--qty", type=int, default=1, help="Order Quantity")
    parser.add_argument("-p", "--product", type=str, choices=["CNC", "MIS", "NRML"], default=None,
                        help="Product type (default: CNC for Equity, NRML for NFO)")
    parser.add_argument("--price", type=float, default=None, help="Limit price (required if order-type is LIMIT)")
    parser.add_argument("--validity", type=str, default="DAY", help="Order validity (DAY)")
    parser.add_argument("--tag", type=str, default="AMO_TEST", help="Order identifier tag")
    parser.add_argument("-y", "--yes", action="store_true", help="Skip confirmation prompt")
    parser.add_argument("-c", "--cancel", action="store_true", help="Automatically cancel order after successful placement")
    parser.add_argument("-i", "--interactive", action="store_true", help="Launch interactive setup wizard")

    args = parser.parse_args()

    # Check AMO market timings
    check_amo_timing_status()

    # Load configuration & authenticate
    config = load_config()
    api_settings = config.get('api_settings', {})
    mconnect = authenticate(api_settings)

    if args.interactive:
        symbol, exchange, txn_type, order_type, qty, product, price, ltp, tag = interactive_wizard(mconnect)
        validity = "DAY"
    else:
        symbol = args.symbol.upper()
        exchange = args.exchange.upper()
        txn_type = args.txn_type.upper()
        order_type = args.order_type.upper()
        qty = args.qty
        product = args.product or ("NRML" if exchange == "NFO" else "CNC")
        tag = args.tag
        validity = args.validity

        ltp = fetch_live_ltp(mconnect, exchange, symbol)
        if ltp is not None:
            log.info(f"Fetched live LTP for {symbol}: Rs.{ltp:.2f}")

        if order_type == "LIMIT":
            if args.price is not None:
                price = args.price
            else:
                # Default limit price to LTP or a safe test price
                if ltp is not None:
                    # Place buy slightly lower, sell slightly higher for safe testing
                    price = round(ltp * 0.95, 2) if txn_type == "BUY" else round(ltp * 1.05, 2)
                    log.info(f"No --price provided; using 5% offset from LTP: Rs.{price:.2f}")
                else:
                    price = 10.0
                    log.info(f"No --price and no LTP available; using default test price: Rs.{price:.2f}")
        else:
            price = 0.0

    # Display Order Details Summary
    display_order_summary(
        variety="AMO",
        symbol=symbol,
        exchange=exchange,
        txn_type=txn_type,
        order_type=order_type,
        qty=qty,
        product=product,
        price=price,
        validity=validity,
        tag=tag,
        ltp=ltp
    )

    # Confirmation Prompt
    if not args.yes:
        confirm = input("\n[WARNING] Confirm placing this LIVE AMO order with your broker? [y/N]: ").strip().lower()
        if confirm not in ['y', 'yes']:
            print("Order placement cancelled by user.")
            sys.exit(0)

    # Place AMO Order
    order_result = place_amo_order(
        mconnect=mconnect,
        symbol=symbol,
        exchange=exchange,
        txn_type=txn_type,
        order_type=order_type,
        qty=qty,
        product=product,
        price=price,
        validity=validity,
        tag=tag
    )

    if not order_result:
        sys.exit(1)

    order_id = order_result if order_result is not True else None

    # Check order status in order book
    fetch_order_status(mconnect, order_id=order_id)

    # Prompt or perform cancellation for test safety
    if order_id:
        if args.cancel:
            cancel_amo_order(mconnect, order_id)
        else:
            cancel_choice = input(f"Do you want to CANCEL this test order ({order_id}) now? [y/N]: ").strip().lower()
            if cancel_choice in ['y', 'yes']:
                cancel_amo_order(mconnect, order_id)
            else:
                print(f"[INFO] Order {order_id} retained in After Market Order queue.")

    print("\nAMO test completed.")


if __name__ == "__main__":
    main()

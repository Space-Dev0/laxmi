import sys
import os
import json
import signal
import threading
import yaml
import logging
import time
from datetime import datetime, timedelta
from zoneinfo import ZoneInfo

# Import mStock SDK & Strategy Engine
from tradingapi_a.mconnect import MConnect
from tradingapi_a.mticker import MTicker
from chartink_client import get_chartink_client
from instrument_utils import ensure_fresh_instrument_master
from laxmi_opencharts_bridge import LaxmiOpenChartsBridge, OfflineMConnect
from laxmi_strategy_engine import LaxmiStrategyManager

# Logging Setup
logging.basicConfig(
    level=logging.INFO,
    format="%(asctime)s - %(levelname)s - %(message)s",
    handlers=[
        logging.FileHandler("bot_execution.log"),
        logging.StreamHandler(sys.stdout),
    ],
)
log = logging.getLogger(__name__)

# Global Variables
STRATEGIES = {}
STRATEGY_MANAGER: LaxmiStrategyManager | None = None
M_TICKER = None
SESSION_FILE = ".cache/session_cache.json"


def _deep_merge(base: dict, override: dict) -> dict:
    for k, v in (override or {}).items():
        if isinstance(v, dict) and isinstance(base.get(k), dict):
            _deep_merge(base[k], v)
        else:
            base[k] = v
    return base


def load_config():
    try:
        with open("config.yaml", "r", encoding="utf-8") as f:
            cfg = yaml.safe_load(f) or {}

        local_path = os.environ.get("LAXMI_CONFIG_LOCAL", "config.local.yaml")
        if os.path.exists(local_path):
            with open(local_path, "r", encoding="utf-8") as f:
                local_cfg = yaml.safe_load(f) or {}
            _deep_merge(cfg, local_cfg)
        cfg["_config_local_path"] = local_path

        api_set = cfg.setdefault("api_settings", {})
        if os.environ.get("LAXMI_MSTOCK_API_KEY"):
            api_set["api_key"] = os.environ["LAXMI_MSTOCK_API_KEY"].strip()
        if os.environ.get("LAXMI_MSTOCK_USER"):
            api_set["username"] = os.environ["LAXMI_MSTOCK_USER"].strip()
        if os.environ.get("LAXMI_MSTOCK_PASS"):
            api_set["password"] = os.environ["LAXMI_MSTOCK_PASS"].strip()

        ci_set = cfg.setdefault("chartink_auth", {})
        if os.environ.get("LAXMI_CHARTINK_USER"):
            ci_set["username"] = os.environ["LAXMI_CHARTINK_USER"].strip()
        if os.environ.get("LAXMI_CHARTINK_PASS"):
            ci_set["password"] = os.environ["LAXMI_CHARTINK_PASS"].strip()
        if os.environ.get("LAXMI_CHARTINK_SESSION"):
            ci_set["ci_session"] = os.environ["LAXMI_CHARTINK_SESSION"].strip()

        oc_set = cfg.setdefault("opencharts", {})
        if os.environ.get("LAXMI_OPENCHARTS_HOST"):
            oc_set["host"] = os.environ["LAXMI_OPENCHARTS_HOST"].strip()
        if os.environ.get("LAXMI_OPENCHARTS_PORT", "").isdigit():
            oc_set["port"] = int(os.environ["LAXMI_OPENCHARTS_PORT"])
        return cfg
    except Exception as e:
        log.critical(f"Config load error: {e}")
        sys.exit(1)


def save_session(access_token):
    """Saves the access token and current timestamp to a file."""
    try:
        data = {
            "access_token": access_token,
            "timestamp": datetime.now(tz=ZoneInfo("Asia/Kolkata")).isoformat(),
        }
        os.makedirs(".cache", exist_ok=True)
        with open(SESSION_FILE, "w", encoding="utf-8") as f:
            json.dump(data, f)
        log.info(f"Session saved to {SESSION_FILE}")
    except Exception as e:
        log.error(f"Failed to save session: {e}")


def load_session():
    """
    Loads session from file.
    Returns access_token if file exists, is < 12 hours old, and was created today.
    """
    if not os.path.exists(SESSION_FILE):
        return None

    try:
        with open(SESSION_FILE, "r", encoding="utf-8") as f:
            data = json.load(f)

        saved_time = datetime.fromisoformat(data["timestamp"])
        now = datetime.now(tz=ZoneInfo("Asia/Kolkata"))
        age = now - saved_time

        if age < timedelta(hours=12) and saved_time.date() == now.date():
            log.info(f"Found valid session (Age: {age}).")
            return data["access_token"]
        else:
            log.info(f"Session expired (Age: {age}).")
            return None
    except Exception as e:
        log.error(f"Failed to load session: {e}")
        return None


# --- WebSocket Callbacks ---

def on_ticks(ws, ticks):
    for tick in ticks:
        token = tick.get("instrument_token")
        if token and token in STRATEGIES:
            STRATEGIES[token].process_tick(tick)
        elif STRATEGY_MANAGER:
            STRATEGY_MANAGER.process_tick(tick)


def on_connect(ws, response):
    log.info("WebSocket Connected.")
    ws.send_login_after_connect()
    if STRATEGY_MANAGER:
        tokens = STRATEGY_MANAGER.get_active_tokens()
        if tokens:
            log.info(f"Subscribing to active tokens: {tokens}")
            ws.subscribe(tokens)
            try:
                ws.set_mode(ws.MODE_FULL, tokens)
            except Exception:
                ws.set_mode("full", tokens)


def on_close(ws, code, reason):
    log.warning(f"WebSocket Closed: {code} - {reason}")


def on_error(ws, code, reason=None, *args):
    log.error(f"WebSocket Error: Code {code} - {reason}")


def on_reconnect(ws, attempts_count):
    log.warning(f"WebSocket Reconnecting... Attempt: {attempts_count}")


def on_noreconnect(ws):
    log.error("WebSocket Max Reconnection Attempts Reached.")


def init_websocket(api_key, access_token):
    global M_TICKER
    WS_URL = "wss://ws.mstock.trade"
    M_TICKER = MTicker(
        api_key,
        access_token,
        WS_URL,
        reconnect=True,
        reconnect_max_tries=300,
        reconnect_max_delay=60,
    )
    M_TICKER.on_ticks = on_ticks
    M_TICKER.on_connect = on_connect
    M_TICKER.on_close = on_close
    M_TICKER.on_error = on_error
    M_TICKER.on_reconnect = on_reconnect
    M_TICKER.on_noreconnect = on_noreconnect
    return M_TICKER


# --- Console & Multi-Strategy CLI ---

def apply_cli_overrides(config: dict, argv: list[str]) -> list[str]:
    """
    Parse CLI flags for live/paper mode, multi-strategy selection (--s1 --s2 --s3 / --strategies 1,3 / --all),
    and startup batch commands (--cmd "long abb; buy call hal").
    Returns list of startup commands to run immediately after connect.
    """
    startup_cmds: list[str] = []
    selected: set[str] = set()

    if "--live" in argv or "--paper=off" in argv or "--paper=false" in argv:
        config.setdefault("defaults", {})["paper_trading"] = False
    elif "--paper" in argv or "--paper=on" in argv or "--paper=true" in argv:
        config.setdefault("defaults", {})["paper_trading"] = True

    if "--ui" in argv:
        config.setdefault("opencharts", {})["enabled"] = True
    elif "--no-ui" in argv:
        config.setdefault("opencharts", {})["enabled"] = False

    if "--all" in argv:
        selected.update(["1", "2", "3", "4"])
    for flag, sid in (("--s1", "1"), ("--s2", "2"), ("--s3", "3"), ("--s4", "4")):
        if flag in argv:
            selected.add(sid)

    for i, arg in enumerate(argv):
        if arg in ("--strategies", "-s") and i + 1 < len(argv):
            for tok in argv[i + 1].replace("+", ",").split(","):
                tok_clean = tok.strip().upper().lstrip("S")
                if tok_clean in ("1", "2", "3", "4"):
                    selected.add(tok_clean)
                elif tok.strip().lower() == "all":
                    selected.update(["1", "2", "3", "4"])
        elif arg in ("--cmd", "-c") and i + 1 < len(argv):
            startup_cmds.append(argv[i + 1])
        elif arg == "--ui-port" and i + 1 < len(argv) and argv[i + 1].isdigit():
            config.setdefault("opencharts", {})["port"] = int(argv[i + 1])

    if selected:
        key_map = {
            "1": "strategy_1_auto_call",
            "2": "strategy_2_manual_option",
            "3": "strategy_3_hedge_position",
            "4": "strategy_4_afternoon_ratio",
        }
        for sid, cfg_key in key_map.items():
            config.setdefault(cfg_key, {})["enabled"] = sid in selected

    return startup_cmds


def print_help():
    print("\n" + "=" * 78)
    print("   LAXMI BOT CONSOLE (Multi-Strategy Concurrent Execution: S1 + S2 + S3 + S4)")
    print("=" * 78)
    print("  status                  - View active strategies, open positions & daily P&L")
    print("  strategies / modes      - View enabled/disabled status of S1, S2, S3, S4")
    print("  enable <1|2|3|4|all>    - Enable one or multiple strategies simultaneously")
    print("  disable <1|2|3|4|all>   - Disable strategy new entries (keeps monitor active)")
    print("  scan / scan3 / scan4  - Run Strategy 1, S3 Auto-BTST, or Strategy 4 scan now")
    print("  long <SCRIP> [lots] [btst|intra]  - Strategy 3: ITM-1 Put + Future (rotational + profit-lock, BTST 09:40)")
    print("  short <SCRIP> [lots] [btst|intra] - Strategy 3: ITM-1 Call + Future (rotational + profit-lock, BTST 09:40)")
    print("  buy call <SCRIP> [lots] - Strategy 2: Buy ATM Call + 5m rotation")
    print("  buy put <SCRIP> [lots]  - Strategy 2: Buy ATM Put + 5m rotation")
    print("  sell <SCRIP>            - Close position(s) matching SCRIP")
    print("  exit [SCRIP / ALL]      - Square off SCRIP or ALL open positions")
    print("  drop [SCRIP / ALL]      - Clear local tracking state without broker order")
    print("  pause / resume          - Pause or resume automated entries/rotations")
    print("  paper [on|off|toggle] [save] - Universal Paper/Live switch across S1-S4 ('save' updates config.yaml)")
    print("  Batch multiple at once  - Separate commands with ';' (e.g. 'long abb; buy call hal; scan')")
    print("  quit                    - Stop monitor and exit bot")
    print("=" * 78 + "\n")


def print_status(mgr: LaxmiStrategyManager):
    st = mgr.get_status()
    strats = " | ".join(f"{k}:{'ON' if v else 'OFF'}" for k, v in st["strategies"].items())
    print("\n" + "-" * 78)
    print(f"  MODE: {st['mode']} | STRATEGIES: [{strats}] | PAUSED: {st['paused']} | SHUTDOWN: {st['shutdown']}")
    cap_max = st.get("max_losses_per_day", 0)
    cap_tag = " [CAP REACHED]" if st.get("daily_loss_cap_reached") else ""
    loss_str = f"Losses: {st.get('daily_losses_count', 0)}/{cap_max if cap_max > 0 else 'INF'}{cap_tag}"
    print(f"  Open: {st['open_count']} | {loss_str} | Realized: Rs.{st['daily_realized_pnl']:+,.2f} | Unrealized: Rs.{st['unrealized_pnl']:+,.2f} | Net: Rs.{st['net_day_pnl']:+,.2f}")
    if st.get("s1_reentry_watch"):
        print(f"  S1 Re-Entry Watch: {', '.join(st['s1_reentry_watch'])}")
    reg = st.get("s1_nifty_regime") or {}
    if reg.get("opt_type"):
        lbl = "CALL (CE)" if reg["opt_type"] == "CE" else "PUT (PE)"
        adx_info = f", ADX={reg.get('adx14')}, ATR={reg.get('atr14_pct', 0):.2f}%" if reg.get("adx14") else ""
        print(f"  S1 NIFTY Regime  : {lbl} [EMA5={reg.get('ema_fast')} vs EMA_SLOW={reg.get('ema_slow')}{adx_info}]")
    print("-" * 78)
    if not st["positions"]:
        print("  No active positions.")
    else:
        for p in st["positions"]:
            btst_lbl = " [BTST]" if p.get("btst") else ""
            lock_lbl = (
                f" | Lock: {p['profit_lock_floor_pct']:+.2f}% (Peak {p.get('peak_profit_pct', 0.0):.2f}%)"
                if p.get("profit_lock_floor_pct") is not None
                else ""
            )
            print(
                f"  [{p['id']}{btst_lbl}] Entered {p['entry_time']} | Realized: Rs.{p['realized_pnl']:+,.2f} | "
                f"MTM: Rs.{p['unrealized_pnl']:+,.2f}{lock_lbl}"
            )
            for leg_str in p["legs"]:
                print(f"     -> {leg_str}")
    print("-" * 78 + "\n")


def _dispatch_single_command(raw: str, mgr: LaxmiStrategyManager) -> bool:
    parts = raw.strip().split()
    if not parts:
        return True
    cmd = parts[0].lower()

    if cmd in ("quit", "shutdown"):
        return False
    if cmd in ("help", "?"):
        print_help()
    elif cmd in ("status", "pnl", "stat"):
        print_status(mgr)
    elif cmd in ("strategies", "modes", "strats"):
        states = mgr.get_strategy_states()
        print(">> [STRATEGIES] " + " | ".join(f"{k}={'ENABLED' if v else 'DISABLED'}" for k, v in states.items()))
    elif cmd in ("enable", "disable"):
        if len(parts) < 2:
            print(f">> Usage: {cmd} <1|2|3|4|1,2,3,4|all>")
        else:
            ok, msg = mgr.set_strategy_enabled("".join(parts[1:]), enabled=(cmd == "enable"))
            print(f">> [{'OK' if ok else 'ERROR'}] {msg}")
    elif cmd == "scan":
        ok, msg = mgr.run_strategy_1_scan(force=True)
        print(f">> [{'OK' if ok else 'INFO'}] {msg}")
    elif cmd == "scan3":
        ok, msg = mgr.run_strategy_3_scan(force=True)
        print(f">> [{'OK' if ok else 'INFO'}] {msg}")
    elif cmd == "scan4":
        ok, msg = mgr.run_strategy_4_scan(force=True)
        print(f">> [{'OK' if ok else 'INFO'}] {msg}")
    elif cmd == "pause":
        _, msg = mgr.set_paused(True)
        print(f">> [PAUSED] {msg}")
    elif cmd == "resume":
        _, msg = mgr.set_paused(False)
        print(f">> [RESUMED] {msg}")
    elif cmd == "paper":
        toks = [t.lower() for t in parts[1:]]
        persist_path = "config.yaml" if ("save" in toks or "--save" in toks) else None
        mode_toks = [t for t in toks if t not in ("save", "--save")]
        if not mode_toks or mode_toks[0] in ("status", "show"):
            print(f">> [MODE] {'PAPER TRADING' if mgr.paper_trading else 'LIVE TRADING'} (Universal S1-S4)")
            return True
        arg = mode_toks[0]
        if arg in ("on", "true", "1", "yes"):
            target = True
        elif arg in ("off", "false", "0", "no", "live"):
            target = False
        elif arg == "toggle":
            target = not mgr.paper_trading
        else:
            print(">> Usage: paper [on|off|toggle|status] [save]")
            return True
        ok, msg = mgr.set_paper_trading(target, persist_path=persist_path)
        print(f">> [{'MODE' if ok else 'ERROR'}] {msg}")
    elif cmd in ("long", "short"):
        if len(parts) < 2:
            print(f">> Usage: {cmd} <SCRIP> [lots] [btst|intra]")
        else:
            sym = parts[1]
            lots = None
            btst_override = None
            for tok in parts[2:]:
                tl = tok.lower()
                if tl.isdigit() and lots is None:
                    lots = int(tl)
                elif tl in ("btst", "overnight", "carry"):
                    btst_override = True
                elif tl in ("intra", "intraday", "eod"):
                    btst_override = False
            ok, msg = mgr.enter_hedge_position(sym, cmd.upper(), lots=lots, btst=btst_override)
            print(f">> [{'SUCCESS' if ok else 'ERROR'}] {msg}")
    elif cmd == "buy":
        if len(parts) < 3:
            print(">> Usage: buy call <SCRIP> [lots]  OR  buy put <SCRIP> [lots]")
        else:
            opt_side = parts[1]
            sym = parts[2]
            lots = int(parts[3]) if len(parts) > 3 and parts[3].isdigit() else None
            ok, msg = mgr.enter_manual_option(sym, opt_side, lots=lots)
            print(f">> [{'SUCCESS' if ok else 'ERROR'}] {msg}")
    elif cmd in ("sell", "exit", "close", "squareoff"):
        target = parts[1] if len(parts) > 1 else "ALL"
        ok, msg = mgr.exit_position(target, reason=f"CONSOLE_{cmd.upper()}")
        print(f">> [{'SUCCESS' if ok else 'ERROR'}] {msg}")
    elif cmd == "drop":
        target = parts[1] if len(parts) > 1 else "ALL"
        ok, msg = mgr.drop_position(target)
        print(f">> [{'OK' if ok else 'INFO'}] {msg}")
    else:
        print(f">> Unknown command '{raw}'. Type 'help' for commands.")
    return True


def handle_console_command(raw: str, mgr: LaxmiStrategyManager) -> bool:
    """
    Process one or more semicolon-separated commands at once (e.g. 'long abb; buy call hal; scan').
    Returns False if bot should exit.
    """
    for subcmd in str(raw).split(";"):
        if subcmd.strip():
            if not _dispatch_single_command(subcmd, mgr):
                return False
    return True


def _attach_live_mstock(mconnect: MConnect, api_key: str, access_token: str, mgr: LaxmiStrategyManager) -> None:
    mconnect.set_access_token(access_token)
    mconnect.set_api_key(api_key)
    ensure_fresh_instrument_master(mconnect, "instrument_master.csv")
    init_websocket(api_key, access_token)
    M_TICKER.connect(threaded=True)
    mgr.attach_broker_session(mconnect, ticker=M_TICKER, instrument_csv="instrument_master.csv")


def main():
    global STRATEGY_MANAGER
    log.info("--- mStock Trading Bot Starting ---")

    # 1. Load Config & Apply CLI Flags
    config = load_config()
    startup_cmds = apply_cli_overrides(config, sys.argv[1:])
    headless = "--headless" in sys.argv or os.environ.get("LAXMI_HEADLESS") == "1"

    api_set = config.get("api_settings", {})
    if config.get("chartink_auth", {}).get("enabled"):
        get_chartink_client(config)

    # 2. Login / Session Restore
    mconnect = MConnect()
    cached_token = load_session()
    access_token = None
    auth_lock = threading.Lock()

    if cached_token:
        log.info("Restoring session from cache...")
        mconnect.set_access_token(cached_token)
        mconnect.set_api_key(api_set.get("api_key", ""))
        try:
            probe = mconnect.get_order_book()
            probe_js = probe.json() if hasattr(probe, "json") else probe
            if isinstance(probe_js, dict) and probe_js.get("status") == "error":
                raise RuntimeError(probe_js.get("message") or "Cached token rejected")
            access_token = cached_token
        except Exception as exc:
            log.warning(f"Cached mStock session invalid/expired ({exc}); clearing cache and requiring OTP.")
            cached_token = None
            try:
                if os.path.exists(SESSION_FILE):
                    os.remove(SESSION_FILE)
            except Exception:
                pass

    if cached_token and access_token:
        ensure_fresh_instrument_master(mconnect, "instrument_master.csv")
        mgr = LaxmiStrategyManager(mconnect, config, instrument_csv="instrument_master.csv")
        init_websocket(api_set.get("api_key", ""), access_token)
        M_TICKER.connect(threaded=True)
        mgr.set_ticker(M_TICKER)
        log.info("Session Established.")
    elif headless:
        log.info("Headless mode: no valid cached mStock session; starting bridge in AWAITING_OTP state.")
        stub = OfflineMConnect(config)
        stub.awaiting_otp = True
        mgr = LaxmiStrategyManager(stub, config, instrument_csv="instrument_master.csv")
        stub.attach_catalog(mgr.catalog)
        mgr.broker_auth_state = "AWAITING_OTP"
        mgr.notify_auth_required("Daily mStock OTP required to connect live quotes & orders.")
    else:
        log.info("Logging in...")
        login_resp = mconnect.login(api_set.get("username", ""), api_set.get("password", ""))
        if login_resp.json().get("status") != "success":
            log.critical(f"Login failed: {login_resp.json()}")
            sys.exit(1)

        otp = input("Enter OTP sent to mobile: ")
        session_resp = mconnect.generate_session(api_set.get("api_key", ""), otp, "W")
        if session_resp.json().get("status") != "success":
            log.critical(f"Session Generation failed: {session_resp.json()}")
            sys.exit(1)

        access_token = session_resp.json().get("data", {}).get("access_token")
        save_session(access_token)
        log.info("Session Established.")
        ensure_fresh_instrument_master(mconnect, "instrument_master.csv")
        mgr = LaxmiStrategyManager(mconnect, config, instrument_csv="instrument_master.csv")
        init_websocket(api_set.get("api_key", ""), access_token)
        M_TICKER.connect(threaded=True)
        mgr.set_ticker(M_TICKER)

    STRATEGY_MANAGER = mgr
    mconnect.set_session_expiry_hook(
        lambda: mgr.notify_auth_required("mStock session expired; submit new OTP.")
    )
    mgr.start()

    def _headless_request_otp() -> tuple[bool, str]:
        with auth_lock:
            u = api_set.get("username", "")
            p = api_set.get("password", "")
            if not u or not p:
                return False, "Broker username/password not configured on server."
            try:
                resp = mconnect.login(u, p)
                js = resp.json()
                if js.get("status") == "success":
                    mgr.broker_auth_state = "AWAITING_OTP"
                    mgr.broker_auth_error = None
                    return True, "OTP sent to registered mobile."
                err = str(js.get("message") or js)
                mgr.broker_auth_error = err
                return False, err
            except Exception as exc:
                mgr.broker_auth_error = str(exc)
                return False, str(exc)

    def _headless_verify_otp(code: str, mode: str = "otp") -> tuple[bool, str]:
        with auth_lock:
            ak = api_set.get("api_key", "")
            if not ak:
                return False, "Broker api_key not configured on server."
            try:
                if mode == "totp":
                    resp = mconnect.verify_totp(ak, code)
                else:
                    resp = mconnect.generate_session(ak, code, "W")
                js = resp.json()
                if js.get("status") != "success":
                    err = str(js.get("message") or js)
                    mgr.broker_auth_error = err
                    return False, err
                tok = (js.get("data") or {}).get("access_token")
                if not tok:
                    return False, "No access_token returned by mStock."
                save_session(tok)
                _attach_live_mstock(mconnect, ak, tok, mgr)
                return True, "mStock session authenticated and live ticker connected."
            except Exception as exc:
                mgr.broker_auth_error = str(exc)
                return False, str(exc)

    oc_cfg = config.get("opencharts", {})
    oc_bridge = None
    if oc_cfg.get("enabled", True) or headless:
        oc_host = str(oc_cfg.get("host", "127.0.0.1"))
        oc_port = int(oc_cfg.get("port", 8787))
        oc_bridge = LaxmiOpenChartsBridge(
            mgr,
            host=oc_host,
            port=oc_port,
            auth_handlers={"request_otp": _headless_request_otp, "verify_otp": _headless_verify_otp},
        )
        oc_bridge.start(blocking=False)

    print_help()
    states = mgr.get_strategy_states()
    active_list = [k for k, v in states.items() if v]
    print(f">> [ACTIVE MODE: {'PAPER SIMULATION' if mgr.paper_trading else 'LIVE BROKER ORDERS'}]")
    print(f">> [BROKER AUTH: {mgr.broker_auth_state}]")
    print(f">> [ENABLED STRATEGIES: {', '.join(active_list) if active_list else 'NONE'}]")
    if oc_bridge is not None:
        print(f">> [OPENCHARTS UI & API: http://{oc_cfg.get('host', '127.0.0.1')}:{oc_cfg.get('port', 8787)}]\n")
    else:
        print()

    for scmd in startup_cmds:
        if not handle_console_command(scmd, mgr):
            mgr.stop()
            return

    # 5. Interactive Console Loop or Headless Signal Wait
    try:
        if headless:
            stop_evt = threading.Event()
            for sig in (signal.SIGINT, signal.SIGTERM):
                try:
                    signal.signal(sig, lambda *_: stop_evt.set())
                except Exception:
                    pass
            while not stop_evt.is_set():
                stop_evt.wait(timeout=1.0)
        else:
            while True:
                try:
                    raw = input("laxmi> ")
                except EOFError:
                    time.sleep(1)
                    continue
                if not handle_console_command(raw, mgr):
                    break
    except KeyboardInterrupt:
        print("\nShutting down...")
    finally:
        if oc_bridge is not None:
            oc_bridge.stop()
        mgr.stop()
        if M_TICKER:
            try:
                M_TICKER.close()
                M_TICKER.stop()
            except Exception:
                pass


if __name__ == "__main__":
    main()

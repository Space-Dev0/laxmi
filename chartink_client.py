"""
chartink_client.py - Centralized Chartink Screener Client & Session Manager.

Handles:
1. Chartink authentication with user credentials (megunjan@gmail.com / Gunjan@421).
2. Long-lived session cookie persistence in .cache/chartink_session.json.
3. Manual/direct `ci_session` cookie support for bypassing Google reCAPTCHA.
4. Universal screener execution (`fetch_screener_candidates`) for all strategies:
   - Call-Put Strategy (adx-1234568201 / adx-1234568202)
   - Supertrend Option Strategy (oi-10052048)
   - Chartink Super+ Intraday Strategy (super-528602451)
5. Automatic filtering of non-stock dummy rows (e.g. '1/2/3 minute Realtime Scans are available for Premium members').
"""

import os
import re
import json
import time
import html
import logging
import urllib.parse
from zoneinfo import ZoneInfo
import requests
from urllib3.util import Retry
from requests.adapters import HTTPAdapter

log = logging.getLogger(__name__)

DEFAULT_USER_AGENT = (
    "Mozilla/5.0 (Windows NT 10.0; Win64; x64) "
    "AppleWebKit/537.36 (KHTML, like Gecko) "
    "Chrome/124.0.0.0 Safari/537.36"
)

PREMIUM_RESTRICTION_STRINGS = [
    "1/2/3 minute realtime scans are available for premium members",
    "realtime scans are available for premium members",
    "premium members",
    "realtime scans"
]


class ChartinkClient:
    """
    Unified HTTP client for Chartink web screeners with authentication and session caching.
    """

    CACHE_FILE = ".cache/chartink_session.json"

    def __init__(self, username="megunjan@gmail.com", password="Gunjan@421", ci_session=None, cache_file=None):
        self.username = str(username or "megunjan@gmail.com").strip()
        self.password = str(password or "Gunjan@421").strip()
        self.cache_file = cache_file or self.CACHE_FILE

        self.http_session = requests.Session()
        retries = Retry(total=3, backoff_factor=1, status_forcelist=[500, 502, 503, 504])
        self.http_session.mount("https://", HTTPAdapter(max_retries=retries))
        self.http_session.headers.update({
            "User-Agent": DEFAULT_USER_AGENT,
            "Accept": "text/html,application/xhtml+xml,application/xml;q=0.9,image/avif,image/webp,*/*;q=0.8",
            "Accept-Language": "en-US,en;q=0.9",
        })

        # Step 1: Load cached cookies from disk if available
        self.load_cached_session()

        # Step 2: If explicit ci_session is passed, override cookie
        if ci_session and str(ci_session).strip():
            self.set_ci_session(str(ci_session).strip())

        # Step 3: If no valid session cookie yet, attempt login
        if not self.has_valid_session():
            self.attempt_login()

    def has_valid_session(self):
        """Checks if session has a ci_session cookie."""
        return bool(self.http_session.cookies.get("ci_session"))

    def set_ci_session(self, ci_session_value):
        """Sets the ci_session cookie for chartink.com and persists it."""
        val = str(ci_session_value).strip()
        if val:
            self.http_session.cookies.set("ci_session", val, domain="chartink.com")
            self.save_cached_session()
            log.info("[CHARTINK] Updated ci_session cookie from configuration.")

    def load_cached_session(self):
        """Loads session cookies from .cache/chartink_session.json."""
        if not os.path.exists(self.cache_file):
            return False

        try:
            with open(self.cache_file, "r", encoding="utf-8") as f:
                data = json.load(f)
            cookies = data.get("cookies", {})
            for k, v in cookies.items():
                self.http_session.cookies.set(k, v, domain="chartink.com")
            log.info(f"[CHARTINK] Loaded cached session from {self.cache_file} ({len(cookies)} cookies).")
            return True
        except Exception as e:
            log.warning(f"[CHARTINK] Could not load cached session: {e}")
            return False

    def save_cached_session(self):
        """Persists active cookies into .cache/chartink_session.json."""
        try:
            os.makedirs(os.path.dirname(self.cache_file) or ".", exist_ok=True)
            cookies_dict = {}
            for cookie in self.http_session.cookies:
                if "chartink" in cookie.domain:
                    cookies_dict[cookie.name] = cookie.value

            with open(self.cache_file, "w", encoding="utf-8") as f:
                json.dump({
                    "username": self.username,
                    "cookies": cookies_dict,
                    "updated_at": time.strftime("%Y-%m-%d %H:%M:%S")
                }, f, indent=2)
            log.info(f"[CHARTINK] Saved session cache to {self.cache_file}.")
        except Exception as e:
            log.warning(f"[CHARTINK] Failed to persist session cache: {e}")

    def attempt_login(self, username=None, password=None):
        """
        Attempts to authenticate with Chartink via Inertia.js POST /login.
        Note: If Google reCAPTCHA v2/v3 blocks headless login, logs guidance for ci_session.
        """
        user = str(username or self.username).strip()
        pwd = str(password or self.password).strip()

        # If user identifier starts with /@, strip to clean username or email
        clean_user = user.lstrip("/").lstrip("@").strip()
        if clean_user.startswith("gunjan-38") and "@" not in clean_user:
            # If username passed as gunjan-38, try email first if available, else username
            login_id = "megunjan@gmail.com"
        else:
            login_id = clean_user

        login_url = "https://chartink.com/login"
        try:
            log.info(f"[CHARTINK] Attempting automated login to Chartink as '{login_id}'...")
            r_get = self.http_session.get(login_url, timeout=20)
            if r_get.status_code != 200:
                log.warning(f"[CHARTINK] Failed to reach login page (status {r_get.status_code}).")
                return False

            raw_xsrf = self.http_session.cookies.get("XSRF-TOKEN")
            unquoted_xsrf = urllib.parse.unquote(raw_xsrf) if raw_xsrf else ""

            version_match = re.search(r'&quot;version&quot;:&quot;([^&]+)&quot;', r_get.text)
            inertia_version = version_match.group(1) if version_match else ""

            headers = {
                "Referer": login_url,
                "Origin": "https://chartink.com",
                "X-XSRF-TOKEN": unquoted_xsrf,
                "X-Requested-With": "XMLHttpRequest",
                "X-Inertia": "true",
                "Accept": "text/html, application/xhtml+xml",
            }
            if inertia_version:
                headers["X-Inertia-Version"] = inertia_version

            payload = {
                "email": login_id,
                "password": pwd,
                "remember": True
            }

            resp = self.http_session.post(login_url, json=payload, headers=headers, timeout=20)
            if resp.status_code in [200, 302]:
                try:
                    res_json = resp.json()
                    user_obj = res_json.get("props", {}).get("user")
                    errors = res_json.get("props", {}).get("errors", {})
                    if user_obj:
                        log.info(f"[CHARTINK] Successfully authenticated as '{user_obj.get('name', login_id)}'!")
                        self.save_cached_session()
                        return True
                    elif errors:
                        log.warning(f"[CHARTINK] Login response returned errors: {errors}")
                except Exception:
                    pass

                # Check if session cookie is now set
                if self.http_session.cookies.get("ci_session"):
                    log.info("[CHARTINK] Session cookies populated after login request.")
                    self.save_cached_session()
                    return True

            log.warning(
                f"[CHARTINK] Headless login did not establish authenticated session (status {resp.status_code}). "
                "Note: Chartink web login employs Google reCAPTCHA. If 1-min scans require Premium access, "
                "paste your active 'ci_session' cookie into config.yaml under chartink_auth.ci_session "
                "or into .cache/chartink_session.json."
            )
            return False
        except Exception as e:
            log.warning(f"[CHARTINK] Error during login attempt: {e}")
            return False

    def fetch_screener_candidates(self, url, max_attempts=3):
        """
        Universal Chartink web scraper.
        Extracts dynamic CSRF token & atlas_query from the screener page,
        submits to /screener/process, and filters out non-stock premium restriction rows.
        """
        if not url:
            return []

        for attempt in range(1, max_attempts + 1):
            try:
                resp = self.http_session.get(url, timeout=20)
                if resp.status_code != 200:
                    log.warning(f"[CHARTINK] GET {url} returned status {resp.status_code}")
                    if attempt < max_attempts:
                        time.sleep(2)
                        continue
                    return []

                csrf_match = (
                    re.search(r'name="csrf-token" content="([^"]+)"', resp.text) or
                    re.search(r'name="csrf-token"\s+content="([^"]+)"', resp.text)
                )
                scan_match = re.search(r':scan-json="([^"]+)"', resp.text)
                if not csrf_match or not scan_match:
                    log.warning(f"[CHARTINK] Could not extract CSRF token or scan-json from {url}")
                    if attempt < max_attempts:
                        time.sleep(2)
                        continue
                    return []

                csrf_token = csrf_match.group(1)
                data_json = json.loads(html.unescape(scan_match.group(1)))
                atlas_query = data_json.get("atlas_query")
                if not atlas_query:
                    log.warning(f"[CHARTINK] atlas_query is empty for {url}")
                    return []

                post_headers = {
                    "X-CSRF-TOKEN": csrf_token,
                    "Referer": url,
                    "X-Requested-With": "XMLHttpRequest",
                    "Accept": "application/json, text/javascript, */*; q=0.01"
                }

                process_url = "https://chartink.com/screener/process"
                p_resp = self.http_session.post(
                    process_url,
                    headers=post_headers,
                    data={"scan_clause": atlas_query},
                    timeout=25
                )

                if p_resp.status_code == 200:
                    raw_stocks = p_resp.json().get("data", [])
                    clean_stocks = []
                    premium_blocked = False

                    for stock in raw_stocks:
                        nsecode = str(stock.get("nsecode", "")).strip()
                        name = str(stock.get("name", "")).strip().lower()
                        # Check for Chartink's 1-min scan restriction warning
                        if any(phrase in name or phrase in nsecode.lower() for phrase in PREMIUM_RESTRICTION_STRINGS):
                            premium_blocked = True
                            continue
                        if nsecode and not nsecode.startswith("1/2/3 minute"):
                            clean_stocks.append(stock)

                    if premium_blocked:
                        log.warning(
                            f"[CHARTINK] Screener {url} returned '1/2/3 minute Realtime Scans are available for Premium members'. "
                            "Real-time 1-min scans require a logged-in Premium session. "
                            "Please ensure your Chartink ci_session cookie is set in .cache/chartink_session.json or config.yaml."
                        )

                    log.info(f"[CHARTINK] Scanned {url}: found {len(clean_stocks)} valid candidate(s).")
                    return clean_stocks
                else:
                    if p_resp.status_code in [401, 403, 419]:
                        log.critical(
                            f"[CHARTINK AUTH ERROR] Screener POST returned HTTP {p_resp.status_code} (Session expired/unauthorized). "
                            "Please refresh your active Chartink cookie using: python set_chartink_session.py <active_browser_cookie>"
                        )
                    else:
                        log.warning(f"[CHARTINK] POST {process_url} failed with status {p_resp.status_code}")
                    if attempt < max_attempts:
                        time.sleep(2)
            except Exception as e:
                log.warning(f"[CHARTINK] Attempt {attempt} scanning {url} error: {e}")
                if attempt < max_attempts:
                    time.sleep(2)

        return []


# -----------------------------------------------------------------------------
# Global Singleton Accessor
# -----------------------------------------------------------------------------
_GLOBAL_CHARTINK_CLIENT = None


def get_chartink_client(config=None):
    """
    Returns the singleton ChartinkClient instance, configuring it from `chartink_auth` in config if provided.
    """
    global _GLOBAL_CHARTINK_CLIENT
    if _GLOBAL_CHARTINK_CLIENT is None:
        auth_cfg = {}
        if config and isinstance(config, dict):
            auth_cfg = config.get("chartink_auth", {})
        username = auth_cfg.get("username", "megunjan@gmail.com")
        password = auth_cfg.get("password", "Gunjan@421")
        ci_session = auth_cfg.get("ci_session") or auth_cfg.get("session_cookie")
        _GLOBAL_CHARTINK_CLIENT = ChartinkClient(
            username=username,
            password=password,
            ci_session=ci_session
        )
    elif config and isinstance(config, dict):
        auth_cfg = config.get("chartink_auth", {})
        ci_session = auth_cfg.get("ci_session") or auth_cfg.get("session_cookie")
        if ci_session and str(ci_session).strip():
            _GLOBAL_CHARTINK_CLIENT.set_ci_session(str(ci_session).strip())

    return _GLOBAL_CHARTINK_CLIENT

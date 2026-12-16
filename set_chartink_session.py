"""
set_chartink_session.py - Helper script to configure or test Chartink authenticated session.

Usage:
  python set_chartink_session.py
  python set_chartink_session.py "<ci_session_cookie>"
"""

import sys
import json
import os
import chartink_client

def main():
    cookie_val = None
    if len(sys.argv) > 1 and sys.argv[1].strip() in ["--test", "--check", "-t"]:
        cookie_val = ""
    elif len(sys.argv) > 1:
        cookie_val = sys.argv[1].strip()
    else:
        print("\n" + "="*65)
        print("   CHARTINK 1-MINUTE SCANNER SESSION CONFIGURATOR")
        print("="*65)
        print("How to find your ci_session cookie in Google Chrome / Edge:")
        print("  1. Open Chrome and go to https://chartink.com (ensure you are logged in)")
        print("  2. Press F12 (or right-click -> Inspect)")
        print("  3. Go to 'Application' tab -> 'Cookies' -> 'https://chartink.com'")
        print("  4. Click on 'ci_session' and copy the Value")
        print("="*65 + "\n")
        try:
            cookie_val = input("Paste your 'ci_session' cookie value here (or press Enter to test current cache): ").strip()
        except EOFError:
            cookie_val = ""

    client = chartink_client.get_chartink_client()

    if cookie_val:
        # Strip any quotes or key= prefix if user pasted "ci_session=..."
        if "ci_session=" in cookie_val:
            cookie_val = cookie_val.split("ci_session=")[-1].split(";")[0].strip()
        cookie_val = cookie_val.strip("\"'")
        client.set_ci_session(cookie_val)
        print(f"\n[OK] Set ci_session cookie in {client.cache_file}.")

    print("\n--- Validating Chartink 1-Minute Scanners ---")
    test_urls = [
        ("Call 1-Min Screener", "https://chartink.com/screener/adx-1234568201"),
        ("Put 1-Min Screener", "https://chartink.com/screener/adx-1234568202"),
        ("Supertrend OI++ Screener", "https://chartink.com/screener/oi-10052048")
    ]

    for label, url in test_urls:
        results = client.fetch_screener_candidates(url)
        print(f"[{label}]: Found {len(results)} candidate(s).")
        if results:
            first_few = [r.get('nsecode') for r in results[:3]]
            print(f"   First stocks: {first_few}")

    print("\n[DONE] Verification complete.\n")

if __name__ == "__main__":
    main()

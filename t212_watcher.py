import os
import time
import logging
from datetime import datetime, time as dt_time
from zoneinfo import ZoneInfo
import requests
from requests.auth import HTTPBasicAuth
import yfinance as yf
import pandas as pd

# ==========================================
# 1. CONFIGURATION & SAFETY SETTINGS
# ==========================================
# Keep T212_ENV = "demo" until tested on Invest Practice!
T212_ENV = os.getenv("T212_ENV", "demo").lower()
T212_API_KEY = os.getenv("T212_API_KEY", "").strip()
T212_API_SECRET = os.getenv("T212_API_SECRET", "").strip()

BASE_URL = (
    "https://trading212.com"
    if T212_ENV == "live"
    else "https://trading212.com"
)

# Validated Config C Strategy Rules
STOP_LOSS_PCT = 0.07          # Hard -7.0% stop-loss
POLL_INTERVAL_SEC = 15        # Poll every 15s (safely within T212's 1 req/5s limit)
NY_TZ = ZoneInfo("America/New_York")  # Automatically handles US & UK DST mismatches!

# Optional: Add any non-strategy tickers in your T212 account you NEVER want touched
EXCLUDED_T212_TICKERS = {"VUSA_EQ", "VUAG_EQ", "CSPX_EQ"}

logging.basicConfig(
    level=logging.INFO,
    format="%(asctime)s [%(levelname)s] %(message)s",
    datefmt="%Y-%m-%d %H:%M:%S"
)

if not T212_API_KEY or not T212_API_SECRET:
    raise ValueError("Missing T212_API_KEY or T212_API_SECRET environment variables!")

AUTH = HTTPBasicAuth(T212_API_KEY, T212_API_SECRET)
HEADERS = {"Content-Type": "application/json"}


# ==========================================
# 2. TRADING 212 API HELPER FUNCTIONS
# ==========================================
def t212_get(endpoint):
    resp = requests.get(f"{BASE_URL}{endpoint}", auth=AUTH, headers=HEADERS, timeout=15)
    if resp.status_code == 429:
        logging.warning("Rate limited (429) on GET %s. Sleeping 10s...", endpoint)
        time.sleep(10)
        return None
    resp.raise_for_status()
    return resp.json()


def t212_post(endpoint, payload):
    resp = requests.post(f"{BASE_URL}{endpoint}", json=payload, auth=AUTH, headers=HEADERS, timeout=15)
    if resp.status_code == 429:
        logging.warning("Rate limited (429) on POST %s. Sleeping 10s...", endpoint)
        time.sleep(10)
        return None
    if not resp.ok:
        logging.error("POST %s failed (%s): %s", endpoint, resp.status_code, resp.text)
        return None
    return resp.json()


def t212_delete(endpoint):
    resp = requests.delete(f"{BASE_URL}{endpoint}", auth=AUTH, headers=HEADERS, timeout=15)
    if resp.status_code == 429:
        time.sleep(10)
        return False
    return resp.ok


def to_yf_symbol(t212_ticker):
    """Converts Trading 212 instrument code (e.g. 'NVDA_US_EQ') to Yahoo ticker ('NVDA')."""
    return t212_ticker.split("_")[0].replace(".", "-")


# ==========================================
# 3. PROTECTIVE -7% STOP-LOSS ENGINE
# ==========================================
def ensure_protective_stops():
    portfolio = t212_get("/equity/portfolio")
    time.sleep(5.2)  # Respect Trading 212's 1 req / 5s limit
    orders = t212_get("/equity/orders")

    if portfolio is None or orders is None:
        return

    active_stops = {
        o["ticker"]: o for o in orders
        if o.get("type") == "STOP" and float(o.get("quantity", 0)) < 0
    }

    for pos in portfolio:
        t212_sym = pos.get("ticker")
        qty = float(pos.get("quantity", 0))
        avg_price = float(pos.get("averagePrice", 0))

        if not t212_sym or qty <= 0 or avg_price <= 0:
            continue
        if t212_sym in EXCLUDED_T212_TICKERS or t212_sym in active_stops:
            continue

        stop_price = round(avg_price * (1 - STOP_LOSS_PCT), 2)
        sell_qty = -abs(round(qty, 6))  # T212 requires negative qty for sell orders

        payload = {
            "quantity": sell_qty,
            "stopPrice": stop_price,
            "ticker": t212_sym,
            "timeValidity": "GTC"
        }
        logging.info(
            "NEW FILL DETECTED: %s | Qty: %.4f | Avg Entry: $%.2f --> Placing -7%% STOP at $%.2f",
            t212_sym, qty, avg_price, stop_price
        )
        res = t212_post("/equity/orders/stop", payload)
        if res:
            logging.info("STOP ORDER CONFIRMED for %s (Order ID: %s)", t212_sym, res.get("id"))
        time.sleep(2.0)


# ==========================================
# 4. CONFIG C EXIT: 2-DAY CLOSE < 50-DAY SMA
# ==========================================
def check_two_day_sma50_exits():
    logging.info("Running pre-close Config C check (2 consecutive daily closes < 50-Day SMA)...")
    portfolio = t212_get("/equity/portfolio")
    time.sleep(5.2)
    orders = t212_get("/equity/orders")

    if not portfolio:
        return

    active_stops = {
        o["ticker"]: o for o in (orders or [])
        if o.get("type") == "STOP" and float(o.get("quantity", 0)) < 0
    }

    for pos in portfolio:
        t212_sym = pos.get("ticker")
        qty = float(pos.get("quantity", 0))
        avg_price = float(pos.get("averagePrice", 0))
        cur_price = float(pos.get("currentPrice", 0))

        if not t212_sym or qty <= 0 or t212_sym in EXCLUDED_T212_TICKERS:
            continue

        # Only apply 50-SMA exit when position is IN PROFIT (-7% hard stop handles losses)
        if cur_price <= avg_price:
            continue

        yf_sym = to_yf_symbol(t212_sym)
        try:
            df = yf.download(yf_sym, period="4mo", interval="1d", auto_adjust=True, progress=False)
            if isinstance(df.columns, pd.MultiIndex):
                df.columns = df.columns.get_level_values(0)
            if len(df) < 52:
                continue

            df["SMA50"] = df["Close"].rolling(50).mean()
            last_two = df.iloc[-2:]
            both_below = all(
                float(row["Close"]) < float(row["SMA50"])
                for _, row in last_two.iterrows()
            )

            if both_below:
                logging.info(
                    "2-DAY 50-SMA EXIT TRIGGERED: %s (%s) | Current: $%.2f > Entry: $%.2f",
                    t212_sym, yf_sym, cur_price, avg_price
                )
                # 1. Cancel existing GTC Stop-Loss first so shares aren't locked
                if t212_sym in active_stops:
                    stop_id = active_stops[t212_sym]["id"]
                    t212_delete(f"/equity/orders/{stop_id}")
                    time.sleep(2.0)

                # 2. Submit Market Sell for 100% of shares
                sell_payload = {
                    "quantity": -abs(round(qty, 6)),
                    "ticker": t212_sym
                }
                res = t212_post("/equity/orders/market", sell_payload)
                if res:
                    logging.info("PROFIT EXIT EXECUTED for %s", t212_sym)
                time.sleep(2.0)
        except Exception as exc:
            logging.error("Error checking 50-SMA for %s: %s", yf_sym, exc)


# ==========================================
# 5. MAIN NYSE/NASDAQ-CLOCK EXECUTION LOOP
# ==========================================
def main():
    logging.info("Starting Trading 212 Watcher in [%s] mode (NYSE/Nasdaq ET Clock)...", T212_ENV.upper())
    sma_checked_today = False

    while True:
        now_ny = datetime.now(NY_TZ)
        current_et = now_ny.time()

        # Stop cleanly 5 minutes after NYSE/Nasdaq close (16:05 ET = 21:05 UK winter / 20:05 UK DST)
        if current_et >= dt_time(16, 5):
            logging.info("US market closed (16:05 ET). Shutting down watcher cleanly.")
            break

        # Wait politely if GitHub Actions started before 09:29 ET
        if current_et < dt_time(9, 29):
            time.sleep(30)
            continue

        try:
            ensure_protective_stops()

            # Run 2-Day 50-SMA exit scan once in the final 10 mins before US close (15:50–15:58 ET)
            if dt_time(15, 50) <= current_et <= dt_time(15, 58) and not sma_checked_today:
                check_two_day_sma50_exits()
                sma_checked_today = True

        except Exception as e:
            logging.error("Loop iteration error: %s", e)

        time.sleep(POLL_INTERVAL_SEC)


if __name__ == "__main__":
    main()

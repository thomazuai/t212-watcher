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
T212_ENV = os.getenv("T212_ENV", "demo").strip().lower()
T212_API_KEY = os.getenv("T212_API_KEY", "").strip()
T212_API_SECRET = os.getenv("T212_API_SECRET", "").strip()
BASE_URL = os.getenv("T212_BASE_URL", "").strip().rstrip("/")

STOP_LOSS_PCT = 0.07
POLL_INTERVAL_SEC = 25
NY_TZ = ZoneInfo("America/New_York")

# Add your existing long-term live tickers here before switching T212_ENV to "live"
EXCLUDED_T212_TICKERS = {"VUSA_EQ", "VUAG_EQ", "CSPX_EQ"}

logging.basicConfig(
    level=logging.INFO,
    format="%(asctime)s [%(levelname)s] %(message)s",
    datefmt="%Y-%m-%d %H:%M:%S"
)

if not T212_API_KEY or not T212_API_SECRET or not BASE_URL:
    raise ValueError("Missing T212_API_KEY, T212_API_SECRET, or T212_BASE_URL secret!")

AUTH = HTTPBasicAuth(T212_API_KEY, T212_API_SECRET)
HEADERS = {"Content-Type": "application/json"}

# ==========================================
# 2. TRADING 212 API HELPER FUNCTIONS
# ==========================================
def t212_get(endpoint):
    resp = requests.get(f"{BASE_URL}{endpoint}", auth=AUTH, headers=HEADERS, timeout=15)
    if resp.status_code == 429:
        logging.warning("Rate limited (429) on GET %s. Sleeping 12s...", endpoint)
        time.sleep(12)
        return None
    resp.raise_for_status()
    return resp.json()

def t212_post(endpoint, payload):
    resp = requests.post(f"{BASE_URL}{endpoint}", json=payload, auth=AUTH, headers=HEADERS, timeout=15)
    if resp.status_code == 429:
        logging.warning("Rate limited (429) on POST %s. Sleeping 12s...", endpoint)
        time.sleep(12)
        return None
    if not resp.ok:
        logging.error("POST %s failed (%s): %s", endpoint, resp.status_code, resp.text)
        return None
    return resp.json()

def t212_delete(endpoint):
    resp = requests.delete(f"{BASE_URL}{endpoint}", auth=AUTH, headers=HEADERS, timeout=15)
    if resp.status_code == 429:
        time.sleep(12)
        return False
    return resp.ok

def to_yf_symbol(t212_ticker):
    return t212_ticker.split("_")[0].replace(".", "-")

# ==========================================
# 3. PROTECTIVE -7% STOP-LOSS ENGINE (WHOLE + FRACTIONAL)
# ==========================================
def ensure_protective_stops():
    portfolio = t212_get("/equity/portfolio")
    time.sleep(5.2)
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
        cur_price = float(pos.get("currentPrice", 0))

        if not t212_sym or qty <= 0 or avg_price <= 0:
            continue
        if t212_sym in EXCLUDED_T212_TICKERS:
            continue

        stop_price = round(avg_price * (1 - STOP_LOSS_PCT), 2)
        full_sell_qty = -abs(round(qty, 6))

        # 1. Live Stop / Gap-Down Check (runs for ALL positions, closing any remaining fractional shares too)
        if cur_price > 0 and cur_price <= stop_price:
            logging.warning(
                "STOP-LOSS TRIGGERED: %s | Qty: %.4f | Current: $%.2f <= -7%% Stop: $%.2f --> Exiting 100%%!",
                t212_sym, qty, cur_price, stop_price
            )
            if t212_sym in active_stops:
                t212_delete(f"/equity/orders/{active_stops[t212_sym]['id']}")
                time.sleep(2.5)
            res = t212_post("/equity/orders/market", {"quantity": full_sell_qty, "ticker": t212_sym})
            if res:
                logging.info("100%% STOP EXIT CONFIRMED for %s", t212_sym)
            time.sleep(2.5)
            continue

        # 2. Automatic Broker-Side GTC Stop for whole shares when no stop order exists yet
        whole_shares = int(qty)
        frac_remainder = round(qty - whole_shares, 6)

        if whole_shares >= 1 and t212_sym not in active_stops:
            payload = {
                "quantity": -whole_shares,
                "stopPrice": stop_price,
                "ticker": t212_sym,
                "timeValidity": "GOOD_TILL_CANCEL"
            }
            logging.info(
                "NEW FILL DETECTED: %s | Whole Shares: %d (of %.4f) | Entry: $%.2f --> Placing -7%% STOP at $%.2f",
                t212_sym, whole_shares, qty, avg_price, stop_price
            )
            res = t212_post("/equity/orders/stop", payload)
            if res:
                logging.info("STOP ORDER CONFIRMED for %s (Order ID: %s)", t212_sym, res.get("id"))
            time.sleep(2.5)
        elif t212_sym in active_stops:
            stopped_qty = abs(float(active_stops[t212_sym].get("quantity", 0)))
            unstopped_qty = max(0.0, round(qty - stopped_qty, 6))
            logging.info(
                "WATCHING: %s | Stopped: %.4f | Frac Backup: %.4f | Current: $%.2f | -7%% Stop: $%.2f",
                t212_sym, stopped_qty, unstopped_qty, cur_price, stop_price
            )
        else:
            logging.info(
                "FRACTIONAL WATCH ACTIVE: %s (Qty: %.4f < 1.0) | Current: $%.2f | Backup -7%% Stop: $%.2f",
                t212_sym, frac_remainder, cur_price, stop_price
            )

# ==========================================
# 4. AUTOMATIC TAKE-PROFIT: 2-DAY CLOSE < 50-DAY SMA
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
                    "2-DAY 50-SMA TAKE-PROFIT TRIGGERED: %s (%s) | Current: $%.2f > Entry: $%.2f",
                    t212_sym, yf_sym, cur_price, avg_price
                )
                if t212_sym in active_stops:
                    stop_id = active_stops[t212_sym]["id"]
                    t212_delete(f"/equity/orders/{stop_id}")
                    time.sleep(2.5)

                sell_payload = {
                    "quantity": -abs(round(qty, 6)),
                    "ticker": t212_sym
                }
                res = t212_post("/equity/orders/market", sell_payload)
                if res:
                    logging.info("PROFIT EXIT CONFIRMED for %s", t212_sym)
                time.sleep(2.5)
        except Exception as exc:
            logging.error("Error checking 50-SMA for %s: %s", yf_sym, exc)

# ==========================================
# 5. MAIN NYSE/NASDAQ-CLOCK EXECUTION LOOP
# ==========================================
def main():
    logging.info("Starting Trading 212 Watcher in [%s] mode...", T212_ENV.upper())
    sma_checked_today = False

    while True:
        now_ny = datetime.now(NY_TZ)
        current_et = now_ny.time()

        if current_et >= dt_time(16, 5):
            logging.info("US market closed (16:05 ET). Shutting down watcher cleanly.")
            break

        if current_et < dt_time(9, 29):
            time.sleep(30)
            continue

        try:
            ensure_protective_stops()

            if dt_time(15, 50) <= current_et <= dt_time(15, 58) and not sma_checked_today:
                check_two_day_sma50_exits()
                sma_checked_today = True

        except Exception as e:
            logging.error("Loop iteration error: %s", e)

        time.sleep(POLL_INTERVAL_SEC)

if __name__ == "__main__":
    main()

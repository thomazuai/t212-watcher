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
        logging.warning("Rate limited (429). Sleeping 12s...")
        time.sleep(12)
        return None
    resp.raise_for_status()
    return resp.json()

def t212_post(endpoint, payload):
    resp = requests.post(f"{BASE_URL}{endpoint}", json=payload, auth=AUTH, headers=HEADERS, timeout=15)
    if resp.status_code == 429:
        logging.warning("Rate limited (429). Sleeping 12s...")
        time.sleep(12)
        return None
    if not resp.ok:
        logging.error("Order POST failed (HTTP %s).", resp.status_code)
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
# 3. PROTECTIVE -7% STOP-LOSS ENGINE (REDACTED LOGS)
# ==========================================
def ensure_protective_stops():
    portfolio = t212_get("/equity/portfolio")
    if portfolio is None:
        return True  # Keep alive on transient network hiccup

    active_swing_positions = [
        pos for pos in portfolio
        if pos.get("ticker")
        and pos.get("ticker") not in EXCLUDED_T212_TICKERS
        and float(pos.get("quantity", 0)) > 0
        and float(pos.get("averagePrice", 0)) > 0
    ]

    # Auto-shutdown immediately if no active swing positions exist (saves compute & carbon)
    if not active_swing_positions:
        logging.info("No active swing positions found. Shutting down runner cleanly to save compute.")
        return False

    time.sleep(5.2)
    orders = t212_get("/equity/orders")
    if orders is None:
        return True

    active_stops = {
        o["ticker"]: o for o in orders
        if o.get("type") == "STOP" and float(o.get("quantity", 0)) < 0
    }

    for idx, pos in enumerate(active_swing_positions, start=1):
        t212_sym = pos["ticker"]
        qty = float(pos["quantity"])
        avg_price = float(pos["averagePrice"])
        cur_price = float(pos.get("currentPrice", 0))

        stop_price = round(avg_price * (1 - STOP_LOSS_PCT), 2)
        full_sell_qty = -abs(round(qty, 6))

        # 1. Live Stop / Gap-Down Check (protects all whole + fractional shares)
        if cur_price > 0 and cur_price <= stop_price:
            logging.warning("STOP-LOSS TRIGGERED on Position #%d --> Exiting 100%%!", idx)
            if t212_sym in active_stops:
                t212_delete(f"/equity/orders/{active_stops[t212_sym]['id']}")
                time.sleep(2.5)
            res = t212_post("/equity/orders/market", {"quantity": full_sell_qty, "ticker": t212_sym})
            if res:
                logging.info("100%% STOP EXIT CONFIRMED for Position #%d.", idx)
            time.sleep(2.5)
            continue

        # 2. Automatic Broker-Side GTC Stop for whole shares when no stop order exists yet
        whole_shares = int(qty)
        if whole_shares >= 1 and t212_sym not in active_stops:
            payload = {
                "quantity": -whole_shares,
                "stopPrice": stop_price,
                "ticker": t212_sym,
                "timeValidity": "GOOD_TILL_CANCEL"
            }
            logging.info("NEW FILL DETECTED on Position #%d --> Placing -7%% native STOP.", idx)
            res = t212_post("/equity/orders/stop", payload)
            if res:
                logging.info("STOP ORDER CONFIRMED for Position #%d.", idx)
            time.sleep(2.5)
        elif t212_sym in active_stops:
            logging.info("WATCHING Position #%d: Native whole-share STOP + fractional backup active.", idx)
        else:
            logging.info("WATCHING Position #%d: Fractional backup -7%% stop watch active.", idx)

    return True

# ==========================================
# 4. AUTOMATIC TAKE-PROFIT: 2-DAY CLOSE < 50-DAY SMA
# ==========================================
def check_two_day_sma50_exits():
    logging.info("Running pre-close Config C check (2 consecutive daily closes < 50-Day SMA)...")
    portfolio = t212_get("/equity/portfolio")
    if not portfolio:
        return

    time.sleep(5.2)
    orders = t212_get("/equity/orders")
    active_stops = {
        o["ticker"]: o for o in (orders or [])
        if o.get("type") == "STOP" and float(o.get("quantity", 0)) < 0
    }

    for idx, pos in enumerate(portfolio, start=1):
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
                logging.info("2-DAY 50-SMA TAKE-PROFIT TRIGGERED on Position #%d --> Exiting 100%%!", idx)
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
                    logging.info("PROFIT EXIT CONFIRMED for Position #%d.", idx)
                time.sleep(2.5)
        except Exception:
            logging.error("Error checking 50-SMA on Position #%d.", idx)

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
            has_positions = ensure_protective_stops()
            if not has_positions:
                break

            if dt_time(15, 50) <= current_et <= dt_time(15, 58) and not sma_checked_today:
                check_two_day_sma50_exits()
                sma_checked_today = True

        except Exception as e:
            logging.error("Loop iteration error: %s", type(e).__name__)

        time.sleep(POLL_INTERVAL_SEC)

if __name__ == "__main__":
    main()

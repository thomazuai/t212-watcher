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

ATR_MULTIPLIER = 2.5
EQUITY_MIN_STOP, EQUITY_MAX_STOP, EQUITY_FALLBACK_STOP = 0.040, 0.100, 0.070
BOND_MIN_STOP, BOND_MAX_STOP, BOND_FALLBACK_STOP = 0.025, 0.060, 0.035
BOND_USD_TICKERS = {"TLT", "IEF", "EDV", "UUP"}

POLL_INTERVAL_SEC = 25
NY_TZ = ZoneInfo("America/New_York")

# Existing long-term live holdings excluded from swing stop/exit automation
EXCLUDED_BASE_TICKERS = {
    "MXWS", "FVUB", "VALL", "JPLG", "AVSG", "SGLN",
    "DFNG", "IWFV", "IWFM", "IWFQ", "AVEG", "EMIM",
    "BLTN"
}

logging.basicConfig(
    level=logging.INFO,
    format="%(asctime)s [%(levelname)s] %(message)s",
    datefmt="%Y-%m-%d %H:%M:%S"
)

if not T212_API_KEY or not T212_API_SECRET or not BASE_URL:
    raise ValueError("Missing T212_API_KEY, T212_API_SECRET, or T212_BASE_URL secret!")

AUTH = HTTPBasicAuth(T212_API_KEY, T212_API_SECRET)
HEADERS = {"Content-Type": "application/json"}
ATR_STOP_CACHE = {}

# ==========================================
# 2. TRADING 212 API & ATR HELPER FUNCTIONS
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

def is_excluded(t212_ticker):
    base = t212_ticker.split("_")[0].upper()
    return (t212_ticker in EXCLUDED_BASE_TICKERS) or (base in EXCLUDED_BASE_TICKERS)

def get_dynamic_atr_stop_pct(yf_sym):
    if yf_sym in ATR_STOP_CACHE:
        return ATR_STOP_CACHE[yf_sym]

    is_bond = yf_sym in BOND_USD_TICKERS
    min_s = BOND_MIN_STOP if is_bond else EQUITY_MIN_STOP
    max_s = BOND_MAX_STOP if is_bond else EQUITY_MAX_STOP
    fallback_s = BOND_FALLBACK_STOP if is_bond else EQUITY_FALLBACK_STOP

    try:
        df = yf.download(yf_sym, period="2mo", interval="1d", auto_adjust=True, progress=False)
        if isinstance(df.columns, pd.MultiIndex):
            df.columns = df.columns.get_level_values(0)
        if len(df) >= 16:
            # Use completed daily bars up to yesterday
            completed = df.iloc[:-1] if len(df) > 16 else df
            tr1 = completed["High"] - completed["Low"]
            tr2 = (completed["High"] - completed["Close"].shift(1)).abs()
            tr3 = (completed["Low"] - completed["Close"].shift(1)).abs()
            atr14 = pd.concat([tr1, tr2, tr3], axis=1).max(axis=1).rolling(14).mean().iloc[-1]
            last_close = float(completed["Close"].iloc[-1])
            if pd.notna(atr14) and last_close > 0:
                raw_stop = ATR_MULTIPLIER * (float(atr14) / last_close)
                clamped_stop = round(max(min_s, min(max_s, raw_stop)), 4)
                ATR_STOP_CACHE[yf_sym] = clamped_stop
                return clamped_stop
    except Exception:
        pass

    ATR_STOP_CACHE[yf_sym] = fallback_s
    return fallback_s

# ==========================================
# 3. PROTECTIVE 2.5x ATR STOP-LOSS ENGINE
# ==========================================
def ensure_protective_stops():
    portfolio = t212_get("/equity/portfolio")
    if portfolio is None:
        return True

    active_swing_positions = [
        pos for pos in portfolio
        if pos.get("ticker")
        and not is_excluded(pos["ticker"])
        and float(pos.get("quantity", 0)) > 0
        and float(pos.get("averagePrice", 0)) > 0
    ]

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
        yf_sym = to_yf_symbol(t212_sym)
        qty = float(pos["quantity"])
        avg_price = float(pos["averagePrice"])
        cur_price = float(pos.get("currentPrice", 0))

        active_stop_pct = get_dynamic_atr_stop_pct(yf_sym)
        stop_price = round(avg_price * (1 - active_stop_pct), 2)
        full_sell_qty = -abs(round(qty, 6))

        # 1. Live Stop / Gap-Down Check (protects whole + fractional shares)
        if cur_price > 0 and cur_price <= stop_price:
            logging.warning("STOP-LOSS (-%.2f%% ATR) TRIGGERED on Position #%d --> Exiting 100%%!", active_stop_pct * 100, idx)
            if t212_sym in active_stops:
                t212_delete(f"/equity/orders/{active_stops[t212_sym]['id']}")
                time.sleep(2.5)
            res = t212_post("/equity/orders/market", {"quantity": full_sell_qty, "ticker": t212_sym})
            if res:
                logging.info("100%% STOP EXIT CONFIRMED for Position #%d.", idx)
            time.sleep(2.5)
            continue

        # 2. Automatic Broker-Side GTC Stop for whole shares
        whole_shares = int(qty)
        if whole_shares >= 1 and t212_sym not in active_stops:
            payload = {
                "quantity": -whole_shares,
                "stopPrice": stop_price,
                "ticker": t212_sym,
                "timeValidity": "GOOD_TILL_CANCEL"
            }
            logging.info("NEW FILL DETECTED on Position #%d --> Placing -%.2f%% (2.5x ATR) native STOP.", idx, active_stop_pct * 100)
            res = t212_post("/equity/orders/stop", payload)
            if res:
                logging.info("STOP ORDER CONFIRMED for Position #%d.", idx)
            time.sleep(2.5)
        elif t212_sym in active_stops:
            logging.info("WATCHING Position #%d: Native whole-share STOP + fractional backup (-%.2f%% ATR) active.", idx, active_stop_pct * 100)
        else:
            logging.info("WATCHING Position #%d: Fractional backup -%.2f%% (2.5x ATR) stop watch active.", idx, active_stop_pct * 100)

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

        if not t212_sym or qty <= 0 or is_excluded(t212_sym):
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
    logging.info("Starting Trading 212 Watcher in [%s] mode (2.5x ATR Dynamic Stops)...", T212_ENV.upper())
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

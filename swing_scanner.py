import requests, yfinance as yf, pandas as pd, numpy as np, warnings
from io import StringIO
from datetime import date
warnings.filterwarnings('ignore')

INCLUDE_SP400_MIDCAP = True   # True = ~940 stocks (S&P 500 + Nasdaq 100 + S&P 400); False = ~540
MIN_EPS_GROWTH, MIN_REV_GROWTH, MIN_DAYS_TO_EARNINGS, TOP_N = 0.15, 0.12, 14, 8

REGIME_B_SLEEVES = {
    "Gold & Silver":   {"gate": "GLD",  "type": "hard", "tickers": ["GLD", "SLV", "GDX", "GDXJ", "SIL", "SILJ", "WPM", "FNV", "RGLD", "OR", "TFPM", "AEM", "NEM", "B", "AGI", "KGC", "GFI", "HMY", "EGO", "AU", "PAAS", "AG", "CDE", "HL", "EXK", "FSM", "BTG", "IAG", "SSRM", "EQX"]},
    "Copper & Metals": {"gate": "COPX", "type": "hard", "tickers": ["COPX", "CPER", "FCX", "SCCO", "HBM", "ERO", "TECK", "RIO", "BHP", "VALE", "GGB", "AA", "CENX", "KALU", "MP", "ALB", "SQM", "LAC", "LIT", "REMX", "CLF"]},
    "Agriculture":     {"gate": "DBA",  "type": "hard", "tickers": ["DBA", "MOO", "SUZ", "AGRO", "ADM", "BG", "MOS", "NTR", "CF", "FMC", "CTVA", "DE", "AGCO", "TSN", "HRL", "INGR", "DAR", "SMG", "IPI", "UAN"]},
    "US Treasuries":   {"gate": "TLT",  "type": "bond", "tickers": ["TLT", "IEF", "EDV", "VGLT", "SPTL", "VGIT", "GOVT", "ZROZ"]},
    "US Dollar":       {"gate": "UUP",  "type": "bond", "tickers": ["UUP", "USDU"]},
}

def get_regime_a_universe(include_sp400=True):
    headers, tickers = {"User-Agent": "Mozilla/5.0"}, set()
    base = "https://wikipedia.org" + "/wiki/"
    pages = [("List_of_S%26P_500_companies", "Symbol"), ("Nasdaq-100", "Ticker")]
    if include_sp400: pages.append(("List_of_S%26P_400_companies", "Symbol"))
    for slug, col in pages:
        try:
            html = requests.get(base + slug, headers=headers, timeout=15).text
            for tbl in pd.read_html(StringIO(html)):
                if col in tbl.columns:
                    tickers.update([s for s in tbl[col].astype(str).str.strip().str.replace(".", "-", regex=False) if s.isalpha() or "-" in s])
                    break
        except Exception: pass
    if len(tickers) < 300:
        tickers.update(["NVDA", "MSFT", "AAPL", "AMZN", "META", "GOOGL", "AVGO", "TSLA", "LLY", "JPM", "COST", "PLTR", "APP", "AXON", "GE", "CAT", "ETN", "VRT", "CEG", "ANET"])
    return sorted(tickers)

def prep_df(df):
    df = df.copy()
    for w in (20, 50, 200): df[f"SMA{w}"] = df["Close"].rolling(w).mean()
    df["Vol50"], df["High52W"] = df["Volume"].rolling(50).mean(), df["High"].rolling(252).max()
    df["BoxHigh10"], df["BoxLow10"] = df["High"].rolling(10).max(), df["Low"].rolling(10).min()
    df["BoxRange"] = (df["BoxHigh10"] - df["BoxLow10"]) / df["BoxLow10"]
    tr = pd.concat([df["High"] - df["Low"], (df["High"] - df["Close"].shift(1)).abs(), (df["Low"] - df["Close"].shift(1)).abs()], axis=1).max(axis=1)
    df["ATR_Pct"] = (tr.rolling(14).mean() / df["Close"]) * 100.0
    df["RS_3M"] = (df["Close"] / df["Close"].shift(63)) - 1.0
    return df

def get_days_to_earnings(tk):
    try:
        cal = tk.calendar
        if isinstance(cal, dict) and cal.get("Earnings Date"): return (pd.to_datetime(cal["Earnings Date"][0]).date() - date.today()).days
        if isinstance(cal, pd.DataFrame) and not cal.empty: return (pd.to_datetime(cal.iloc[0, 0]).date() - date.today()).days
    except Exception: pass
    return None

spy = yf.download("SPY", period="1y", interval="1d", auto_adjust=True, progress=False)
if isinstance(spy.columns, pd.MultiIndex): spy.columns = spy.columns.get_level_values(0)
spy["SMA50"] = spy["Close"].rolling(50).mean()
spy_c, spy_50 = float(spy["Close"].iloc[-1]), float(spy["SMA50"].iloc[-1])
is_green = spy_c > spy_50
regime_label = f"GREEN — REGIME A (SPY ${spy_c:.2f} > 50-SMA ${spy_50:.2f})" if is_green else f"AMBER — REGIME B (SPY ${spy_c:.2f} < 50-SMA ${spy_50:.2f})"

print("=" * 84 + f"\nMARKET REGIME [{date.today().isoformat()}]: {regime_label}\nACTIVE EXCEL TAB: [{'REGIME A PILOT' if is_green else 'REGIME B PILOT'}] | MAX 2 NEW TRADES/WEEK\n" + "=" * 84)

if is_green:
    uni_a = get_regime_a_universe(INCLUDE_SP400_MIDCAP)
    print(f"Scanning {len(uni_a)} US large/mid-cap stocks for Regime A 10-day shelves...")
    raw = yf.download(uni_a, period="14mo", interval="1d", auto_adjust=True, progress=False)
    tech = list()
    for t in uni_a:
        try:
            df = pd.DataFrame({c: raw[c][t] for c in ["Open", "High", "Low", "Close", "Volume"]}).dropna()
            if len(df) < 252: continue
            r = prep_df(df).iloc[-1]
            ext = (r["Close"] - r["SMA20"]) / r["SMA20"]
            if r["Close"] > 10 and r["Vol50"] > 1e6 and r["Close"] > r["SMA20"] > r["SMA50"] > r["SMA200"] and r["Close"] >= 0.90 * r["High52W"] and r["BoxRange"] <= 0.085 and 0 <= ext <= 0.035 and r["ATR_Pct"] >= 1.5:
                tech.append((t, float(r["Close"]), float(r["BoxHigh10"]), float(r["BoxRange"]), float(r["RS_3M"]), float(r["ATR_Pct"])))
        except Exception: continue

    print(f"Found {len(tech)} technical shelves. Checking Growth & >14d Earnings...\n")
    matches = list()
    for t, c_now, h10, rng10, rs3m, atr in tech:
        try:
            tk = yf.Ticker(t)
            info = tk.info or {}
            eps_g, rev_g = info.get("earningsQuarterlyGrowth"), info.get("revenueGrowth")
            if eps_g is None and rev_g is None:
                inc = tk.quarterly_income_stmt
                if inc is not None and not inc.empty and inc.shape[1] >= 5:
                    if "Total Revenue" in inc.index and inc.loc["Total Revenue"].iloc[4] > 0: rev_g = float((inc.loc["Total Revenue"].iloc[0] - inc.loc["Total Revenue"].iloc[4]) / inc.loc["Total Revenue"].iloc[4])
                    if "Net Income" in inc.index and inc.loc["Net Income"].iloc[4] > 0: eps_g = float((inc.loc["Net Income"].iloc[0] - inc.loc["Net Income"].iloc[4]) / inc.loc["Net Income"].iloc[4])
            if not ((eps_g is not None and eps_g >= MIN_EPS_GROWTH) or (rev_g is not None and rev_g >= MIN_REV_GROWTH)): continue
            d_earn = get_days_to_earnings(tk)
            if d_earn is not None and 0 <= d_earn <= MIN_DAYS_TO_EARNINGS: continue
            b_stop = round(h10 * 1.0015, 2)
            s_pct = min(0.10, max(0.04, (atr / 100.0) * 2.5))
            matches.append({"Ticker": t, "Close": round(c_now, 2), "10D Box%": round(rng10 * 100, 1), "ATR%": round(atr, 2), "3M RS": f"{rs3m*100:+.0f}%", "EpsG": f"{eps_g*100:.0f}%" if eps_g is not None else "N/A", "RevG": f"{rev_g*100:.0f}%" if rev_g is not None else "N/A", "Earn(d)": f"{d_earn}d" if d_earn is not None else "Check", "Buy Stop": b_stop, "Buy Limit": round(b_stop * 1.005, 2), "Skip >": round(h10 * 1.015, 2), "Stop%": round(s_pct * 100, 2), "2.5xATR Stop": round(b_stop * (1 - s_pct), 2)})
        except Exception: continue

    res = pd.DataFrame(matches)
    if res.empty: print("No high-growth tight shelves (>14d from earnings) found today.")
    else:
        res = res.sort_values(by="10D Box%").head(TOP_N)
        print(f"=== TOP {len(res)} HIGH-GROWTH SHELF CANDIDATES [REGIME A TAB] ===\n" + res.to_string(index=False) + "\n\n--- COPY-PASTE ROWS FOR [REGIME A PILOT] EXCEL TRACKER ---")
        for _, r in res.iterrows():
            be = round(r["Buy Stop"] * (1 + 1.5 * (r["Stop%"] / 100)), 2)
            print(f"{date.today().isoformat()}\t{r['Ticker']}\t10\t\t{r['Earn(d)']}\tYes\tWatchlist\t{r['Buy Stop']:.2f}\t{r['2.5xATR Stop']:.2f}\t{be:.2f}\t{r['Stop%']:.2f}%\t10.00")
        msum = ", ".join([f"{r['Ticker']} (ATR {r['ATR%']}%, 3M RS {r['3M RS']})" for _, r in res.iterrows()])
        print("\n" + "=" * 75 + "\nV3 MASTER INSTITUTIONAL AUDIT PROMPT (COPY-PASTE INTO AI)\n" + "=" * 75)
        print(
            f"Act as an institutional momentum equity analyst auditing swing-trade candidates for a systematic UK strategy on a Trading 212 Stocks ISA (£10/trade pilot; max 2 new trades/week; max 8 open slots).\n\n"
            f"Tested System Rules:\n"
            f"- Regime Gate: Only open trades when SPY > 50-day SMA (Status: {regime_label}).\n"
            f"- Entry: Stop-Limit buy above a tight 10-day shelf (<= 8.5% range) at 10D High x 1.0015 (Limit x 1.005; cancel immediately if open gaps > +1.5% above 10D High at 14:30 UK).\n"
            f"- Risk & Exit: Immediate 2.5x ATR(14) hard stop-loss (clamped 4%-10%, 1.0R); raise stop to Breakeven (+0.4%) once trade reaches +1.5R; trail winners via 2 consecutive daily closes below the 50-day SMA (checked daily at 20:50 UK). Account for 0.30% round-trip FX fees.\n\n"
            f"Audit these tickers from my scanner: {msum}\n"
            f"My current open ISA swing positions (for sector correlation check): [NONE / LIST OPEN TICKERS]\n\n"
            f"For EACH ticker, output a strict scorecard:\n"
            f"1. True Catalyst & Guidance: Did it beat last Qtr EPS/sales AND raise forward guidance? Flag if reported growth is distorted by one-off M&A/accounting items rather than core organic demand.\n"
            f"2. Institutional Accumulation & Catalyst Durability: What specific product, contract, or secular tailwind is driving institutional buying, and does recent price/volume action confirm accumulation (up-day volume spikes, quiet shelf dry-up) rather than distribution?\n"
            f"3. Balance Sheet & Dilution Check: Any heavy debt, negative free cash flow, or active ATM/secondary share offering risk?\n"
            f"4. Binary Trap & UK ISA Check (CRITICAL): Exact next earnings date (flag SKIP if <= 14 calendar days away, if there is a pending FDA/legal/regulatory/M&A binary event, or if restricted/Close-Only on Trading 212 Stocks ISA).\n"
            f"5. Swing Velocity & R-Multiple Fit (1-10): Score based on fundamental quality PLUS realistic ability to trend +15% to +25% (2R-3R+) over 4-16 weeks—penalize slow low-beta utilities/staples (ATR% < 1.8%) that tie up slots for minimal R after 0.30% FX drag.\n\n"
            f"Final Ranking:\n"
            f"- Rank the TOP 2 uncorrelated candidates (different sectors, avoiding overlap with my open positions) to trade this week if SPY > 50-day SMA.\n"
            f"- For each of the Top 2, state: (a) Single strongest bull catalyst, (b) Single biggest risk/failure mode, and (c) Specific gap or price-action warning to watch at the 14:30 UK open."
        )
else:
    all_b = {cfg["gate"] for cfg in REGIME_B_SLEEVES.values()} | {t for cfg in REGIME_B_SLEEVES.values() for t in cfg["tickers"]}
    raw = yf.download(list(all_b), period="14mo", interval="1d", auto_adjust=True, progress=False)
    b_data = {t: prep_df(pd.DataFrame({c: raw[c][t] for c in ["Open", "High", "Low", "Close", "Volume"]}).dropna()) for t in all_b if t in raw["Close"].columns and len(raw["Close"][t].dropna()) >= 252}
    print("\n--- REGIME B MACRO GATE STATUS (Close > 50-SMA > 200-SMA) ---")
    open_gates = set()
    for sl, cfg in REGIME_B_SLEEVES.items():
        g = cfg["gate"]
        if g in b_data:
            gr = b_data[g].iloc[-1]
            ok = (gr["Close"] > gr["SMA50"]) and (gr["SMA50"] > gr["SMA200"])
            if ok:
                open_gates.add(g)
            print(f"  {sl:<16} | Gate {g:<5}: ${gr['Close']:>6.2f} (50-SMA ${gr['SMA50']:>6.2f} | 200-SMA ${gr['SMA200']:>6.2f}) --> {'OPEN' if ok else 'CLOSED'}")
    b_matches = list()
    for sl, cfg in REGIME_B_SLEEVES.items():
        g, atype = cfg["gate"], cfg["type"]
        if g not in open_gates:
            continue
        for t in cfg["tickers"]:
            if t not in b_data:
                continue
            r = b_data[t].iloc[-1]
            d50, min_atr = (r["Low"] - r["SMA50"]) / r["SMA50"], (1.2 if atype == "hard" else 0.5)
            if r["Close"] > 10 and r["Vol50"] > 5e5 and r["SMA50"] > r["SMA200"] and r["Close"] >= 0.85 * r["High52W"] and -0.015 <= d50 <= 0.020 and r["Close"] >= r["SMA50"] * 0.995 and r["ATR_Pct"] >= min_atr:
                d_earn = get_days_to_earnings(yf.Ticker(t))
                if d_earn is not None and 0 <= d_earn <= MIN_DAYS_TO_EARNINGS:
                    continue
                b_stop, atr = round(float(r["High"]) * 1.0015, 2), float(r["ATR_Pct"])
                s_pct = min(0.10, max(0.04, (atr / 100) * 2.5)) if atype == "hard" else min(0.06, max(0.025, (atr / 100) * 2.5))
                b_matches.append({"Sleeve": sl, "Ticker": t, "Close": round(float(r["Close"]), 2), "50-SMA": round(float(r["SMA50"]), 2), "ATR%": round(atr, 2), "3M RS": f"{float(r['RS_3M'])*100:+.0f}%", "Earn(d)": f"{d_earn}d" if d_earn is not None else "ETF/NA", "Buy Stop": b_stop, "Buy Limit": round(b_stop * 1.005, 2), "Skip >": round(float(r["High"]) * 1.015, 2), "Stop%": round(s_pct * 100, 2), "2.5xATR Stop": round(b_stop * (1 - s_pct), 2)})
    print("\n--- REGIME B CANDIDATE SETUPS [REGIME B PILOT TAB] ---")
    res_b = pd.DataFrame(b_matches)
    if res_b.empty:
        print("0 setups triggered today (open gates are extended above 50-SMA). No orders or AI audit needed — stay in 100% cash.")
    else:
        print(res_b.to_string(index=False) + "\n\n--- COPY-PASTE ROWS FOR [REGIME B PILOT] EXCEL TRACKER ---")
        for _, r in res_b.iterrows():
            be = round(r["Buy Stop"] * (1 + 1.5 * (r["Stop%"] / 100)), 2)
            print(f"{date.today().isoformat()}\t{r['Ticker']}\t50PB\t\t{r['Earn(d)']}\tRegB\tWatchlist\t{r['Buy Stop']:.2f}\t{r['2.5xATR Stop']:.2f}\t{be:.2f}\t{r['Stop%']:.2f}%\t10.00")
        bsum = ", ".join([f"{r['Ticker']} [{r['Sleeve']}] (ATR {r['ATR%']}%, 3M RS {r['3M RS']})" for _, r in res_b.iterrows()])
        print("\n" + "=" * 75 + "\nREGIME B MACRO & COMMODITY AUDIT PROMPT (COPY-PASTE INTO AI)\n" + "=" * 75)
        print(
            f"Act as a global macro & commodity strategist auditing Regime B pullback candidates for a UK Trading 212 Stocks ISA (£10/trade pilot; max 2 trades/week; max 8 slots). Regime: {regime_label}.\n\n"
            f"Rules: Stop-Limit at Prior High x 1.0015 (Limit x 1.005, cancel if open > +1.5% at 14:30 UK), immediate 2.5x ATR(14) stop (4%-10% Hard Assets; 2.5%-6.0% Bonds/USD), exit on 2 daily closes < 50-SMA at 20:50 UK.\n\n"
            f"Audit: {bsum}.\n"
            f"Score each 1-10 on macro/rate driver, producer/event risk (>14d earnings), ISA eligibility, and trend quality, then rank TOP 2 uncorrelated picks across different macro sleeves."
        )
# END OF SCRIPT

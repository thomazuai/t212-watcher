import yfinance as yf

print("\n" + "=" * 84 + "\nBUY-THE-DIP LADDER STATUS (TRADING 212 ISA — GBP)\n" + "=" * 84)

for ticker, label, lookback, steps, need_sma20 in [
    ("MXWS.L", "Global Core (ATH Limit Ladder)", "max", [-0.12, -0.15, -0.18, -0.21, -0.24, -0.27, -0.30], False),
    ("FVUB.L", "Brazil Heritage (+20-SMA)",     "1y",  [-0.25, -0.35, -0.45], True)
]:
    d = yf.download(ticker, period=lookback, interval="1d", auto_adjust=True, progress=False)["Close"].squeeze().dropna()
    if d.iloc[-1] > 500:
        d = d / 100.0
    d_clean = d[d <= d.rolling(5, center=True, min_periods=1).median() * 1.15]

    px, peak, sma20 = float(d_clean.iloc[-1]), float(d_clean.max()), float(d_clean.rolling(20).mean().iloc[-1])
    dd = (px / peak) - 1.0
    hit_steps = [f"Step {i+1} ({int(s*100)}% @ £{peak*(1+s):.2f})" for i, s in enumerate(steps) if dd <= s]
    next_step = next((f"Step {i+1} ({int(s*100)}% @ £{peak*(1+s):.2f} | Early Alert @ £{peak*(1+s+0.04):.2f})" for i, s in enumerate(steps) if dd > s), "All Steps Hit")
    sma_ok = (px > sma20) if need_sma20 else True

    if hit_steps and sma_ok:
        action = f"DEPLOY £500 -> Reached {', '.join(hit_steps)} (verify not already filled + 1-mo cooldown)"
        if ticker == "FVUB.L":
            skim_px = px * 1.45
            action += f"\n        -> SKIM RULE: After fill, set GTC Limit Sell on 50% shares @ £{skim_px:.2f} ({skim_px*100:.0f}p) [1.45x avg cost]"
    elif hit_steps and not sma_ok:
        action = f"WAIT (Falling Knife) -> Reached {hit_steps[-1]}, waiting for Close > 20-SMA (£{sma20:.2f})"
    else:
        action = f"HOLD CASH -> Next trigger: {next_step}"

    print(f"{ticker:<7} | Px: £{px:>6.2f} | Peak: £{peak:>6.2f} | Dip: {dd*100:>6.1f}% | 20-SMA: £{sma20:>6.2f}\n        -> {action}\n")

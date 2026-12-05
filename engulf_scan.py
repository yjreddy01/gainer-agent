"""
Daily bullish-engulfing scan (1:20 PM IST, after the 12:15 1-hour candle closes).

For every F&O stock, and for each timeframe:
    MONTHLY  last month red, this month opened at/below its close  -> daily path vs monthly baseline
    WEEKLY   last week red,  this week opened at/below its close   -> 1h path vs weekly baseline
    DAILY    yesterday red,  today opened at/below its close       -> 1h path vs daily baseline
it scores how closely the path so far follows the baseline and estimates the probability that the
period COMPLETES as a bullish engulfing (close at/above the previous period's open).

Output: signals/engulf_scan_<date>.csv (all eligible stocks, all timeframes) and a Telegram
message with the top picks per timeframe plus stocks eligible on 2+ timeframes.

    python engulf_scan.py          # normal run
    python engulf_scan.py --force  # run even if today's market data looks stale
"""

import datetime as dt
import json
import os
import sys

import numpy as np
import pandas as pd

import engulf_model as em
from monitor import retry, telegram, telegram_file
from strategy import download, get_fo_symbols, to_ist

IST = dt.timezone(dt.timedelta(hours=5, minutes=30))


def nifty(period):
    """NIFTY 50 daily bars (market context for the model)."""
    import yfinance as yf
    try:
        df = yf.download("^NSEI", period=period, interval="1d", auto_adjust=False, progress=False)
        if isinstance(df.columns, pd.MultiIndex):
            df.columns = df.columns.get_level_values(0)
        return to_ist(df[["Open", "High", "Low", "Close"]].dropna())
    except Exception as e:
        print(f"[warn] NIFTY download failed: {e}")
        return None
MODEL = "signals/engulf_model.json"   # rebuilt every Saturday 7 AM IST by engulf_build.py
TOP = int(os.getenv("ENGULF_TOP", "8"))
LABEL = {"monthly": "Monthly", "weekly": "Weekly", "daily": "Daily"}


def main():
    now = dt.datetime.now(IST)
    if not os.path.exists(MODEL):
        sys.exit("[error] signals/engulf_model.json missing - run engulf_build.py first")
    model = json.load(open(MODEL))
    symbols = get_fo_symbols()
    daily = retry(download, symbols, "1d", "4mo")
    hourly = retry(download, symbols, "1h", "30d")
    # keep only COMPLETED 1-hour candles (the model was trained on completed bars)
    cut = pd.Timestamp(now).tz_convert("Asia/Kolkata") - pd.Timedelta(hours=1)
    hourly = {s: h[h.index <= cut] for s, h in hourly.items()}
    market = nifty("2y")
    try:
        import oi_data
        em.set_oi(oi_data.oi_by_symbol())
    except Exception as e:
        print(f"[warn] no OI data: {e}")
    last = max(df.index[-1].date() for df in daily.values())
    if last != now.date() and "--force" not in sys.argv:
        print(f"[info] No data for today yet (latest {last}) - market holiday? Nothing to do.")
        return

    rows = []
    for tf in ("monthly", "weekly", "daily"):
        m = model.get(tf)
        if not m or "model" not in m:
            continue
        bases = {"_all": np.asarray(m["baseline"])}
        bases.update({sec: np.asarray(v["baseline"]) for sec, v in m.get("sector_baselines", {}).items()
                      if v.get("baseline")})
        for s, d in daily.items():
            st = em.current_state(d, hourly.get(s), tf, em.base_for(bases, s), market, s)
            if st is None:
                continue
            st["p"] = float(em.predict(m["model"], np.array([[st[c] for c in em.FEATURES]]))[0])
            rule = m.get("trade_rule") or m.get("recommend_rule", {"min_confirmations": 3, "min_prob": 0.5})
            st.update({"symbol": s, "timeframe": tf, "sector": em.sector_of(s),
                       "baseline_used": em.sector_of(s) if em.sector_of(s) in bases else "overall",
                       "mid_window": em.in_mid_window(tf, st["t"]),
                       "checks": ", ".join(c[2:] for c in em.CONF_CHECKS if st[c])})
            gate = rule.get("ma50_gate", em.MA50_GATE)
            st["above_ma50"] = bool(np.isfinite(st["ma50_now"]) and st["ma50_now"] >= 0)
            ma_ok = True if gate is None else bool(np.isfinite(st["ma50_now"]) and st["ma50_now"] >= gate)
            st["quarter_first_month"] = em.in_quarter_first_month(st["period_start"])
            qok = st["quarter_first_month"] or not rule.get("quarter_first_month", em.QUARTER_GATE.get(tf, False))
            k_r = rule.get("target_R", 2.0)
            stop, target, risk = em.trade_levels(st["last"], st["low_so_far"], tf, k_r)
            st.update({"entry": round(st["last"], 2), "stop": round(stop, 2), "target": round(target, 2),
                       "risk_%": round(risk / st["last"] * 100, 2), "target_R": k_r,
                       "time_exit_days": rule.get("hold_days", em.HOLD_DAYS[tf])})
            st["nifty_above_200dma"] = bool(st["mkt_trend"] >= 0)
            nok = st["nifty_above_200dma"] or not rule.get("nifty_above_200dma", em.NIFTY200_GATE)
            st["oi_change_%"] = round(st["oi_chg"] * 100, 1) if st["has_oi"] else None
            st["near_support"] = bool(em.near_support(st.get("q_pos", float("nan")), rule.get("support_zone", em.SUPPORT_ZONE)))
            st["recommended"] = bool(st["mid_window"] and st["prog"] < 1 and ma_ok and qok and nok
                                     and st["near_support"]
                                     and st["confirmations"] >= rule["min_confirmations"]
                                     and st["p"] >= rule["min_prob"])
            rows.append(st)
    df = pd.DataFrame(rows)
    os.makedirs("signals", exist_ok=True)
    out = f"signals/engulf_scan_{last}.csv"
    if df.empty:
        pd.DataFrame().to_csv(out, index=False)
        telegram(f"[Engulfing scan] {last:%d %b}: no eligible stocks today.")
        return

    df["prob_%"] = (df["p"] * 100).round(1)
    df["shape_match"] = df["shape"].round(2)
    df["elapsed_%"] = (df["t"] * 100).round(0)
    df["engulf_progress_%"] = (df["prog"] * 100).round(0)
    n_tf = df.groupby("symbol")["timeframe"].nunique()
    df["timeframes_eligible"] = df["symbol"].map(n_tf)
    df["vs_ma50_%"] = (df["ma50_now"] * 100).round(1)
    cols = ["symbol", "sector", "baseline_used", "timeframe", "recommended", "near_support", "q_lo", "q_hi", "q_pos", "nifty_above_200dma", "oi_change_%", "entry", "stop", "target", "risk_%",
            "target_R", "time_exit_days", "quarter_first_month", "above_ma50", "vs_ma50_%", "sma50", "confirmations", "checks", "prob_%", "shape_match", "engulf_progress_%", "elapsed_%", "last",
            "prev_open", "prev_close", "open", "need_%", "bars", "period_start", "timeframes_eligible", "mid_window"]
    df = df.sort_values(["timeframe", "recommended", "prob_%"], ascending=[True, False, False])[cols]
    df.to_csv(out, index=False)

    msg = [f"[Engulfing scan] {last:%d %b} {now:%H:%M}",
           "Prob = chance the period closes as a bullish engulfing (at/above last period's open)."]
    rec = df[df["recommended"]]
    win = {"monthly": "mid-month", "weekly": "Wednesday", "daily": "mid-day"}
    msg.append(f"\nRECOMMENDED ({len(rec)}) - mid-period picks that passed the minimum confirmations:")
    for tf in ("monthly", "weekly", "daily"):
        r_tf = rec[rec["timeframe"] == tf]
        tt = model.get(tf, {}).get("trade_test", {})
        rule, w = tt.get("rule", {}), tt.get("trade_rule", {})
        hist = (f"backtest {w['trades']} trades, win {round(100 * w['win_rate'])}%, avg {w['avg_R']:+.2f}R "
                f"({w['avg_trade_%']:+.2f}%/trade)" if w.get("trades") else "no backtest")
        qtxt = "Jan/Apr/Jul/Oct only, " if rule.get("quarter_first_month") else ""
        matxt = "" if rule.get("ma50_gate") is None else "above 50-DMA, "
        sptxt = "near quarterly support, " if rule.get("support_zone") is not None else ""
        msg.append(f" {LABEL[tf]} [{win[tf]}, {qtxt}{sptxt}{matxt}>= {rule.get('min_confirmations', '-')} confirmations, "
                   f"prob >= {round(100 * rule.get('min_prob', 0))}%, target {rule.get('target_R', '-')}R, "
                   f"exit after {rule.get('hold_days', '-')} days; {hist}]:")
        for _, r in r_tf.head(TOP).iterrows():
            msg.append(f"  {r['symbol']:<11} {r['prob_%']:>5}%  {r['confirmations']}/{len(em.CONF_CHECKS)}  "
                       f"entry {r['entry']}  SL {r['stop']}  T {r['target']}  ({r['risk_%']}% risk)  "
                       f"Q-support {r['q_lo']:.0f} / Q-resistance {r['q_hi']:.0f}")
        if r_tf.empty:
            msg.append("  - none" + ("" if df[(df["timeframe"] == tf)]["mid_window"].any() else " (outside window)"))
    for tf in ("monthly", "weekly", "daily"):
        sub = df[df["timeframe"] == tf].head(TOP)
        t = model.get(tf, {}).get("test", {})
        msg.append(f"\nAll eligible - {LABEL[tf]} ({(df['timeframe'] == tf).sum()}; backtest base rate "
                   f"{round(100 * t['base_rate']) if t.get('base_rate') is not None else '-'}%):")
        for _, r in sub.iterrows():
            msg.append(f"  {r['symbol']:<11} {r['prob_%']:>5}%  match {r['shape_match']:+.2f}  "
                       f"need {r['need_%']:+.1f}% to {r['prev_open']}")
        if sub.empty:
            msg.append("  -")
    multi = (df[df["timeframes_eligible"] >= 2].groupby("symbol")
             .agg(tfs=("timeframe", lambda x: "/".join(sorted(x))), best=("prob_%", "max"))
             .sort_values("best", ascending=False).head(TOP))
    if len(multi):
        msg.append("\nEligible on 2+ timeframes:")
        msg += [f"  {s:<11} {r['tfs']}  best {r['best']}%" for s, r in multi.iterrows()]
    msg.append("\nScanner only - not a trade recommendation.")
    text = "\n".join(msg)
    print(text)
    telegram(text)
    telegram_file(out, f"Engulfing scan - {last:%d %b} - {len(df)} rows")


if __name__ == "__main__":
    main()

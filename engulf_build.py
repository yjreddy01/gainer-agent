"""
Rebuild the bullish-engulfing baselines and probability model (weekly, Saturday morning).

Downloads 5 years of daily and ~2 years of 1-hour bars (Yahoo's 1h limit) for the F&O stocks, plus the
NSE futures OI cache (signals/oi_futures.csv.gz, kept up to date by oi_data.py),
builds the monthly / weekly / daily baselines, tests them on the most recent third of the
history, and saves everything to signals/engulf_model.json (+ a readable summary CSV).

    python engulf_build.py
"""

import datetime as dt
import json
import os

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
OUT = "signals/engulf_model.json"


def main():
    symbols = get_fo_symbols()
    daily = retry(download, symbols, "1d", "5y")
    hourly = retry(download, symbols, "1h", "730d")
    daily = {s: d for s, d in daily.items() if len(d) > 60}
    hourly = {s: h for s, h in hourly.items() if s in daily and len(h) > 100}
    print(f"[info] {len(daily)} stocks daily, {len(hourly)} stocks hourly")

    market = nifty("5y")
    try:
        import oi_data
        _oi = oi_data.oi_by_symbol()
        em.set_oi(_oi)
        em.set_oi_raw(_oi)
        print(f"[info] OI loaded for {len(em.OI)} stocks")
    except Exception as e:
        print(f"[warn] no OI data: {e}")
    model = em.build(daily, hourly, market=market)
    logs = []
    for tf in ("monthly", "weekly", "daily"):
        wf = model.get(tf, {}).get("walk_forward", {})
        lg = wf.pop("_trade_log", None)
        if lg is not None and len(lg):
            logs.append(lg)
    if logs:
        tl = pd.concat(logs)
        tl["trade_%"] = (tl.pop("trade_pct") * 100).round(2)
        tl["R"] = tl["R"].round(2)
        tl = tl.rename(columns={"sym": "symbol", "start": "period_start", "p": "prob"})
        tl.sort_values(["timeframe", "entry_date"]).to_csv("signals/engulf_support_trades.csv", index=False)
    try:
        ob = em.oi_baselines(daily, recent_from=pd.Timestamp.now() - pd.Timedelta(days=365))
        with open("signals/engulf_oi_baselines.json", "w") as f:
            json.dump(ob, f, indent=1)
        print(f"[info] OI baselines: monthly {ob['monthly']['completed']} engulfings, daily {ob['daily']['completed']}")
    except Exception as e:
        print(f"[warn] OI baselines failed: {e}")
    post = em.post_curves(daily)
    for tf, v in post.items():
        model.setdefault(tf, {})["post"] = v
    rows_p = []
    for tf, v in post.items():
        for j in range(v["horizon_days"]):
            rows_p.append({"timeframe": tf, "day_after": j + 1, "median_%": v["median"][j], "p25_%": v["p25"][j],
                           "p75_%": v["p75"][j], "mean_%": v["mean"][j], "pct_up": v["pct_up"][j],
                           "control_median_%": v["control_median"][j], "control_mean_%": v["control_mean"][j],
                           "control_pct_up": v["control_pct_up"][j]})
    pd.DataFrame(rows_p).to_csv("signals/engulf_post_curves.csv", index=False)
    model["_built"] = dt.datetime.now(IST).strftime("%Y-%m-%d %H:%M IST")
    model["_stocks"] = len(daily)
    os.makedirs("signals", exist_ok=True)
    with open(OUT, "w") as f:
        json.dump(model, f, indent=1)

    rows, lines = [], []
    for tf in ("monthly", "weekly", "daily"):
        m = model.get(tf)
        if not m:
            continue
        t = m.get("test", {})
        mp = t.get("midperiod_p60", {})
        rows.append({"timeframe": tf, "baseline_points": m["n_points"], "completed_examples": m["completed_examples"],
                     "auc_before_new_attributes": t.get("auc_before_new_attributes"),
                     "auc_overall_baseline": t.get("auc_overall_baseline"),
                     "sectors_with_own_baseline": sum(1 for v in m.get("sector_baselines", {}).values() if v["baseline"]),
                     "test_from": m["test_from"], "test_periods": m["test_periods"],
                     "base_rate": t.get("base_rate"), "auc_with_shape": t.get("auc_with_shape"),
                     "auc_without_shape": t.get("auc_without_shape"),
                     "mid_p60_signals": mp.get("signals"), "mid_p60_completed": mp.get("completed"),
                     "mid_all_completed": mp.get("all_eligible")})
        tt = m.get("trade_test", {}).get("trade_rule", {})
        rows[-1].update({"trade_rule": json.dumps(m.get("trade_rule")), "trades": tt.get("trades"),
                         "trade_win_rate": tt.get("win_rate"), "avg_R": tt.get("avg_R"),
                         "avg_trade_%": tt.get("avg_trade_%"), "profit_factor": tt.get("profit_factor")})
        lines.append(f"{tf} trades: {tt.get('trades')} | win {tt.get('win_rate')} | avg R {tt.get('avg_R')} | "
                     f"avg {tt.get('avg_trade_%')}% | PF {tt.get('profit_factor')}")
        wf = m.get("walk_forward", {})
        for var in ("with_nifty_filter", "without_nifty_filter"):
            w = wf.get(var, {})
            yrs = ", ".join(f"{y}: {v['picks'].get('avg_R', '-')}R/{v['picks'].get('trades', 0)}"
                            for y, v in w.get("by_year", {}).items())
            lines.append(f"{tf} walk-forward {var}: total {w.get('total')} | by year {yrs}")
        lines.append(f"{tf}: {m['completed_examples']} engulfings | test base {t.get('base_rate')} | "
                     f"AUC {t.get('auc_with_shape')} (no shape {t.get('auc_without_shape')}) | "
                     f"p>=60% mid-period: {mp.get('completed')} of {mp.get('signals')}")
    pd.DataFrame(rows).to_csv("signals/engulf_model_summary.csv", index=False)
    print("\n".join(lines))
    telegram("[Engulfing model rebuilt]\n" + "\n".join(lines))
    telegram_file("signals/engulf_model_summary.csv", "Engulfing model - backtest summary")


if __name__ == "__main__":
    main()

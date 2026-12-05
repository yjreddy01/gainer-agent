"""
Simple strategy test: weekly bullish engulfing near quarterly support, target +10%.

A) Support / resistance = previous calendar quarter's low / high (daily lows and highs).
B) Weekly bullish engulfing (last week red, this week opens at/below its close and closes at/above
   its open) whose Friday close is NEAR SUPPORT: in the bottom 25% of the previous quarter's
   range (a dip of up to 15% of the range below the low is allowed).
C) Entry = the engulfing week's close. Target = +10%. Tracked for up to 13 weeks (65 trading days).

Outputs
    signals/weekly_support_10pct.csv          every qualifying week, 5 years, with the outcome
    signals/weekly_support_10pct_summary.json totals: how many hit +10%, how fast, drawdowns
    signals/weekly_support_10pct_current.csv  stocks that qualify on the latest completed week

    python weekly_support_10pct.py
"""

import json
import os

import numpy as np
import pandas as pd

from monitor import retry, telegram, telegram_file
from strategy import download, get_fo_symbols

ZONE, UNDERCUT, TARGET, MAX_DAYS = 0.25, 0.15, 0.10, 65


def weekly(d):
    idx = pd.DatetimeIndex(d.index).tz_localize(None).normalize()
    key = idx - pd.to_timedelta(idx.dayofweek, unit="D")
    pos = pd.Series(np.arange(len(d)), index=key)
    g = pos.groupby(level=0)
    first, last = g.first(), g.last()
    return pd.DataFrame({"i0": first.values, "i1": last.values}, index=first.index), idx


def quarter_range(d, idx, when):
    q = pd.Timestamp(when).to_period("Q") - 1
    m = idx.to_period("Q") == q
    if m.sum() < 20:
        return None
    return float(d["High"].values[m].max()), float(d["Low"].values[m].min()), str(q)


def scan(daily):
    rows = []
    for sym, d in daily.items():
        d = d.dropna(subset=["Open", "High", "Low", "Close"])
        if len(d) < 200:
            continue
        w, idx = weekly(d)
        o, h, l, c = (d[k].values for k in ("Open", "High", "Low", "Close"))
        for k in range(1, len(w)):
            p0, p1 = w["i0"].iloc[k - 1], w["i1"].iloc[k - 1]
            i0, i1 = w["i0"].iloc[k], w["i1"].iloc[k]
            pO, pC, O, C = o[p0], c[p1], o[i0], c[i1]
            if not (pC < pO and O <= pC and C >= pO):
                continue
            qr = quarter_range(d, idx, idx[i1])
            if qr is None:
                continue
            q_hi, q_lo, q_name = qr
            if q_hi <= q_lo:
                continue
            pos = (C - q_lo) / (q_hi - q_lo)
            if not (-UNDERCUT <= pos <= ZONE):
                continue
            entry, tgt = C, C * (1 + TARGET)
            fw = np.arange(i1 + 1, min(i1 + 1 + MAX_DAYS, len(d)))
            hit = np.where(h[fw] >= tgt)[0]
            hit_day = int(hit[0]) + 1 if len(hit) else None
            upto = fw[:hit_day] if hit_day else fw
            below = np.where(c[upto] < q_lo)[0]
            r = {"symbol": sym, "week_of": str(w.index[k].date()), "entry_date": str(idx[i1].date()),
                 "entry_close": round(entry, 2), "target_10%": round(tgt, 2),
                 "prev_quarter": q_name, "q_support": round(q_lo, 2), "q_resistance": round(q_hi, 2),
                 "position_in_range_%": round(pos * 100, 1),
                 "resistance_above_%": round((q_hi / entry - 1) * 100, 1),
                 "days_tracked": int(len(fw)), "complete": bool(len(fw) >= MAX_DAYS),
                 "hit_10%": bool(hit_day is not None),
                 "trading_days_to_10%": hit_day, "weeks_to_10%": int(np.ceil(hit_day / 5)) if hit_day else None,
                 "max_drawdown_before_exit_%": round((l[upto].min() / entry - 1) * 100, 2) if len(upto) else None,
                 "closed_below_support_first": bool(len(below) > 0),
                 "hit_5%": bool((h[fw] >= C * 1.05).any()) if len(fw) else False}
            for wk, n in ((4, 20), (8, 40), (13, 65)):
                r[f"return_{wk}w_%"] = round((c[fw[n - 1]] / entry - 1) * 100, 2) if len(fw) >= n else None
            rows.append(r)
    return pd.DataFrame(rows)


def controls(daily):
    """Same +10%-in-13-weeks test from (a) every Friday close and (b) Friday closes near support with NO engulfing."""
    res = {"all_weeks": [0, 0], "near_support_no_engulfing": [0, 0]}
    for sym, d in daily.items():
        d = d.dropna(subset=["Open", "High", "Low", "Close"])
        if len(d) < 200:
            continue
        w, idx = weekly(d)
        o, h, c = d["Open"].values, d["High"].values, d["Close"].values
        for k in range(1, len(w)):
            i1 = w["i1"].iloc[k]
            fw = np.arange(i1 + 1, i1 + 1 + MAX_DAYS)
            if fw[-1] >= len(d):
                continue
            hit = bool((h[fw] >= c[i1] * (1 + TARGET)).any())
            res["all_weeks"][0] += 1
            res["all_weeks"][1] += hit
            qr = quarter_range(d, idx, idx[i1])
            if qr is None:
                continue
            q_hi, q_lo, _ = qr
            pos = (c[i1] - q_lo) / (q_hi - q_lo) if q_hi > q_lo else np.nan
            p0, p1, i0 = w["i0"].iloc[k - 1], w["i1"].iloc[k - 1], w["i0"].iloc[k]
            eng = c[p1] < o[p0] and o[i0] <= c[p1] and c[i1] >= o[p0]
            if -UNDERCUT <= pos <= ZONE and not eng:
                res["near_support_no_engulfing"][0] += 1
                res["near_support_no_engulfing"][1] += hit
    return {k: {"weeks": n, "hit_10%_rate": round(x / n * 100, 1) if n else None} for k, (n, x) in res.items()}


FORM_DAYS = 10            # trading days shown before entry (the red week + the engulfing week)
OI_FILE = "signals/oi_futures.csv.gz"   # total stock-futures OI, all expiries (oi_data.py)


def load_oi():
    """date x symbol table of stock-futures OI, or None if the cache is missing."""
    if not os.path.exists(OI_FILE):
        return None
    o = pd.read_csv(OI_FILE, parse_dates=["date"])
    return o.pivot_table(index="date", columns="symbol", values="oi", aggfunc="last").sort_index()


def oi_path(oi, sym, dates, i_entry):
    """OI on each trading day in `dates` as % change from the entry day's OI (None where missing)."""
    if oi is None or sym not in oi.columns:
        return None
    s = oi[sym].reindex(dates)
    base = s.iloc[i_entry]
    if not base or pd.isna(base) or s.notna().mean() < 0.8:
        return None
    return [None if pd.isna(v) else round(float(np.clip(v / base * 100 - 100, -100, 200)), 2) for v in s.values]


def oi_reading(dp, doi):
    """Price/OI reading over the last few days."""
    if dp is None or doi is None:
        return None
    if dp >= 0:
        return "Long buildup" if doi > 0 else "Short covering"
    return "Short buildup" if doi > 0 else "Long unwinding"


def probability_feed(daily, t, max_open_weeks=13):
    """Data for MultiTrade's Probability Trades tab.

    baseline_post   average path after entry (close vs entry, %), day 0..65, from every past qualifier
                    with a full 65 days: mean, median, 25th/75th percentile, and the share that had hit +10%
                    by each day.
    p_hit_given     chance of reaching +10% by day 65 for a trade that has NOT hit it by day d.
    baseline_form   average shape of the last 10 trading days up to entry, scaled 0-100 (min-max).
    trades          qualifiers from the last 13 weeks with their own paths, live status and probability."""
    post, form, hit_day = [], [], []
    oi = load_oi()
    oi_rows = []                                             # (hit_10%, path from day -9 to 65)
    for _, r in t.iterrows():
        d = daily.get(r["symbol"])
        if d is None:
            continue
        d = d.dropna(subset=["Close"])
        idx = pd.DatetimeIndex(d.index).tz_localize(None).normalize()
        i = int(np.searchsorted(idx, pd.Timestamp(r["entry_date"])))
        if i >= len(d) or idx[i] != pd.Timestamp(r["entry_date"]):
            continue
        c = d["Close"].values
        if i >= FORM_DAYS - 1:
            f = c[i - FORM_DAYS + 1:i + 1]
            if f.max() > f.min():
                form.append((f - f.min()) / (f.max() - f.min()) * 100)
        if r["complete"]:
            post.append(c[i:i + MAX_DAYS + 1] / c[i] * 100 - 100)
            if i >= FORM_DAYS - 1 and i + MAX_DAYS < len(d):
                op = oi_path(oi, r["symbol"], idx[i - FORM_DAYS + 1:i + MAX_DAYS + 1], FORM_DAYS - 1)
                if op is not None:
                    oi_rows.append((bool(r["hit_10%"]), op))
            hit_day.append(r["trading_days_to_10%"] if r["hit_10%"] else None)
    post = np.array([p for p in post if len(p) == MAX_DAYS + 1])
    days = list(range(MAX_DAYS + 1))
    hd = np.array([np.nan if h is None or pd.isna(h) else h for h in hit_day], dtype=float)
    n = len(hd)
    rnd = lambda a: [round(float(x), 2) for x in a]
    p_hit_given = []
    for dd in days:
        alive = ~(hd <= dd)                                  # not hit by day dd
        later = alive & (hd > dd)
        p_hit_given.append(round(float(later.sum() / alive.sum() * 100), 1) if alive.sum() else None)
    feed = {"built": pd.Timestamp.now(tz="Asia/Kolkata").strftime("%Y-%m-%d %H:%M IST"),
            "rule": {"support": "previous quarter low", "resistance": "previous quarter high",
                     "zone": f"bottom {int(ZONE*100)}% of that range (down to {int(UNDERCUT*100)}% below the low)",
                     "signal": "weekly bullish engulfing", "entry": "engulfing week close",
                     "target_%": TARGET * 100, "track_days": MAX_DAYS},
            "history": {"trades_with_65_days": int(len(post)), "hit_10%_by_day_65_%":
                        round(float(np.mean(hd <= MAX_DAYS) * 100), 1) if n else None},
            "baseline_post": {"day": days,
                              "mean": rnd(post.mean(0)) if len(post) else [],
                              "median": rnd(np.median(post, 0)) if len(post) else [],
                              "p25": rnd(np.percentile(post, 25, 0)) if len(post) else [],
                              "p75": rnd(np.percentile(post, 75, 0)) if len(post) else [],
                              "hit_by_day_%": [round(float(np.mean(hd <= dd) * 100), 1) for dd in days] if n else []},
            "p_hit_given": p_hit_given,
            "baseline_form": {"day": list(range(-FORM_DAYS + 1, 1)),
                              "mean": rnd(np.mean(form, 0)) if form else [], "n": len(form)},
            "baseline_oi": oi_baseline(oi_rows),
            "trades": []}
    cutoff = (pd.Timestamp.now() - pd.Timedelta(weeks=max_open_weeks)).strftime("%Y-%m-%d")
    for _, r in t[t["entry_date"] >= cutoff].sort_values("entry_date", ascending=False).iterrows():
        d = daily[r["symbol"]].dropna(subset=["Close"])
        idx = pd.DatetimeIndex(d.index).tz_localize(None).normalize()
        i = int(np.searchsorted(idx, pd.Timestamp(r["entry_date"])))
        c, h, l = d["Close"].values, d["High"].values, d["Low"].values
        e = float(r["entry_close"])
        path = c[i:i + MAX_DAYS + 1]
        dd = len(path) - 1
        f = c[max(0, i - FORM_DAYS + 1):i + 1]
        form_s = ((f - f.min()) / (f.max() - f.min()) * 100) if f.max() > f.min() else f * 0
        status = ("Target hit" if r["hit_10%"] else
                  "Below support" if c[i + dd] < r["q_support"] else
                  "Expired" if dd >= MAX_DAYS else "Open")
        base_now = feed["baseline_post"]["mean"][dd] if feed["baseline_post"]["mean"] else None
        now_ret = round(float(path[-1] / e * 100 - 100), 2)
        i0 = max(0, i - FORM_DAYS + 1)
        op = oi_path(oi, r["symbol"], idx[i0:i + dd + 1], i - i0)
        oi_5d = None
        if op:
            v = [x for x in op[-6:] if x is not None]
            oi_5d = round(v[-1] - v[0], 2) if len(v) >= 2 else None
        px_5d = round(float(path[-1] / path[max(0, len(path) - 6)] * 100 - 100), 2) if dd else None
        feed["trades"].append({
            "oi_path_%": op, "oi_x0": -(i - i0), "oi_now_%": (op[-1] if op else None),
            "oi_5d_pts": oi_5d, "price_5d_%": px_5d, "oi_reading": oi_reading(px_5d, oi_5d),
            "symbol": r["symbol"], "week_of": r["week_of"], "entry_date": r["entry_date"], "entry": e,
            "target": float(r["target_10%"]), "support": float(r["q_support"]),
            "resistance": float(r["q_resistance"]), "quarter": r["prev_quarter"],
            "position_in_range_%": float(r["position_in_range_%"]),
            "days": dd, "last_date": str(idx[i + dd].date()), "last_close": round(float(path[-1]), 2),
            "return_%": now_ret, "max_high_%": round(float(h[i + 1:i + dd + 1].max() / e * 100 - 100), 2) if dd else 0.0,
            "max_low_%": round(float(l[i + 1:i + dd + 1].min() / e * 100 - 100), 2) if dd else 0.0,
            "status": status,
            "hit_day": None if pd.isna(r["trading_days_to_10%"]) else int(r["trading_days_to_10%"]),
            "baseline_now_%": base_now,
            "vs_baseline": None if base_now is None else round(now_ret - base_now, 2),
            "probability_%": 100.0 if r["hit_10%"] else (p_hit_given[dd] if dd < len(p_hit_given) else None),
            "path_%": rnd(path / e * 100 - 100),
            "form": rnd(form_s)})
    return feed


def oi_baseline(rows):
    """Median OI path (% vs entry-day OI) of past qualifiers: all, those that hit +10%, those that did not."""
    day = list(range(-FORM_DAYS + 1, MAX_DAYS + 1))
    out = {"day": day}
    for name, keep in (("all", lambda h: True), ("hit", lambda h: h), ("miss", lambda h: not h)):
        m = np.array([[np.nan if v is None else v for v in p] for h, p in rows if keep(h)], dtype=float)
        out[name] = [None if np.isnan(x) else round(float(x), 2) for x in np.nanmedian(m, 0)] if len(m) else []
        out["n_" + name] = int(len(m))
    if len(rows):
        m = np.array([[np.nan if v is None else v for v in p] for _, p in rows], dtype=float)
        out["p25"] = [round(float(x), 2) for x in np.nanpercentile(m, 25, 0)]
        out["p75"] = [round(float(x), 2) for x in np.nanpercentile(m, 75, 0)]
    return out


def summary(t):
    done = t[t["complete"] | t["hit_10%"]]                     # outcome known
    hit = done[done["hit_10%"]]
    clean = done[done["hit_10%"] & ~done["closed_below_support_first"]]
    s = {"qualifying_weeks_total": int(len(t)), "with_known_outcome": int(len(done)),
         "still_open": int(len(t) - len(done)), "stocks": int(t["symbol"].nunique()),
         "hit_10%": int(len(hit)), "hit_10%_rate": round(len(hit) / len(done) * 100, 1) if len(done) else None,
         "hit_10%_without_closing_below_support_first": int(len(clean)),
         "hit_10%_within_4w": int((hit["weeks_to_10%"] <= 4).sum()),
         "hit_10%_within_8w": int((hit["weeks_to_10%"] <= 8).sum()),
         "median_weeks_to_10%": float(hit["weeks_to_10%"].median()) if len(hit) else None,
         "median_drawdown_before_10%_%": float(hit["max_drawdown_before_exit_%"].median()) if len(hit) else None,
         "hit_5%_rate": round(done["hit_5%"].mean() * 100, 1) if len(done) else None,
         "closed_below_support_rate": round(done["closed_below_support_first"].mean() * 100, 1) if len(done) else None,
         "median_return_13w_%": float(done["return_13w_%"].median()) if done["return_13w_%"].notna().any() else None,
         "avg_return_13w_%": round(float(done["return_13w_%"].mean()), 2) if done["return_13w_%"].notna().any() else None}
    by_year = {}
    t = t.assign(year=pd.to_datetime(t["entry_date"]).dt.year)
    for y, g in t.groupby("year"):
        gd = g[g["complete"] | g["hit_10%"]]
        by_year[int(y)] = {"qualifying": int(len(g)), "known": int(len(gd)), "hit_10%": int(gd["hit_10%"].sum()),
                           "rate_%": round(gd["hit_10%"].mean() * 100, 1) if len(gd) else None,
                           "distinct_entry_weeks": int(g["week_of"].nunique())}
    s["by_year"] = by_year
    return s


def main():
    symbols = get_fo_symbols()
    daily = retry(download, symbols, "1d", "5y")
    daily = {s: d for s, d in daily.items() if len(d) > 200}
    t = scan(daily)
    os.makedirs("signals", exist_ok=True)
    t = t.sort_values(["entry_date", "symbol"])
    t.to_csv("signals/weekly_support_10pct.csv", index=False)
    s = summary(t)
    s["controls"] = controls(daily)
    last_week = t["week_of"].max() if len(t) else None
    cur = t[t["week_of"] == last_week] if last_week else t.head(0)
    cur.to_csv("signals/weekly_support_10pct_current.csv", index=False)
    s["latest_week"] = last_week
    s["latest_week_stocks"] = cur["symbol"].tolist()
    json.dump(s, open("signals/weekly_support_10pct_summary.json", "w"), indent=1)
    feed = probability_feed(daily, t)
    feed["summary"] = {k: s[k] for k in ("qualifying_weeks_total", "stocks", "hit_10%_rate", "median_weeks_to_10%",
                                         "closed_below_support_rate")}
    feed["summary"]["any_week_hit_10%_rate"] = s["controls"]["all_weeks"]["hit_10%_rate"]
    json.dump(feed, open("signals/probability_trades.json", "w"), separators=(",", ":"))
    msg = (f"[Weekly engulfing near quarterly support, +10% target, 5 years]\n"
           f"Qualifying weeks: {s['qualifying_weeks_total']} ({s['stocks']} stocks); outcome known {s['with_known_outcome']}\n"
           f"Hit +10% within 13 weeks: {s['hit_10%']} ({s['hit_10%_rate']}%) | within 4w {s['hit_10%_within_4w']}, "
           f"8w {s['hit_10%_within_8w']} | median {s['median_weeks_to_10%']} weeks\n"
           f"Closed below support first: {s['closed_below_support_rate']}% | median 13w return {s['median_return_13w_%']}%\n"
           f"Compare: any week {s['controls']['all_weeks']['hit_10%_rate']}% | near support without engulfing "
           f"{s['controls']['near_support_no_engulfing']['hit_10%_rate']}%\n"
           f"Latest week ({last_week}): {', '.join(s['latest_week_stocks']) or 'none'}")
    print(msg)
    print(json.dumps(s, indent=1))
    if os.environ.get("FEED_ONLY") == "1":                     # weekday refresh: update the tab only
        return
    telegram(msg)
    telegram_file("signals/weekly_support_10pct.csv", "Weekly engulfing near support - all qualifying weeks")


if __name__ == "__main__":
    main()

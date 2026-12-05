"""
Bullish-engulfing baseline model
================================

Three timeframes, one idea:

    MONTHLY  - previous month RED, this month opens at/below last month's close.
               Path inside the month = DAILY closes.  Baseline = 20 points.
    WEEKLY   - previous week RED, this week opens at/below last week's close.
               Path inside the week = 1-HOUR closes.  Baseline = 35 points (5 days x 7 bars).
    DAILY    - yesterday RED, today opens at/below yesterday's close.
               Path inside the day = 1-HOUR closes.   Baseline = 7 points.

"Win" (the label) = the period COMPLETES as a bullish engulfing: it closes at/above the
previous period's open (open <= prev close is already true for every eligible period).

Baseline = average shape (each path scaled 0-100) of all periods in the TRAINING years that
completed as an engulfing. It is a fixed list of numbers and is never stretched to fit a stock;
the stock's bars are placed on it by how far through the period they are.

While a period is in progress we measure, at every completed bar:
    t      - fraction of the period elapsed (0-1)
    prog   - where price is between prev close (0) and prev open (1 = engulf reached)
    shape  - correlation of the path so far with the baseline's matching part
    body   - size of the previous red candle, % of its close
    gap    - how far below prev close the period opened, as a fraction of the red body
and a logistic model turns these into P(period completes as an engulfing).

Honest testing: baselines and model are fitted on the older ~2/3 of the history and scored on
the most recent ~1/3 they never saw. We also fit the same model WITHOUT the shape feature, so
the report shows whether matching the baseline actually adds anything.
"""

import numpy as np
import pandas as pd

from sectors import sector_of

# a sector gets its own baseline only with at least this many completed engulfings, else it uses the overall one
MIN_SECTOR_EXAMPLES = {"monthly": 20, "weekly": 60, "daily": 150}

TF = {
    "monthly": {"n": 20, "path": "daily", "min_bars": 3},
    "weekly": {"n": 35, "path": "hourly", "min_bars": 4},
    "daily": {"n": 7, "path": "hourly", "min_bars": 2},
}
BARS_PER_DAY = 7                     # Yahoo 1h bars: 9:15 10:15 11:15 12:15 13:15 14:15 15:15
FEATURES_V1 = ["t", "prog", "prog_t", "shape", "shape_t", "body", "gap"]
# attributes found by comparing mid-period setups that completed vs failed (Dec 2026 analysis):
#   need      - % still needed to reach the previous open (strongest single separator)
#   ma50      - previous close vs its 50-day average (monthly: above the 50 DMA completes ~3x more)
#   mkt_prev  - NIFTY's own previous period (weekly: after a deep red NIFTY week, completion fell to ~10%)
#   vol_ratio - volume per bar so far vs the previous period (daily: higher volume completes more)
#   swing     - price range so far relative to the red body (more movement = more chance to reach it)
NEW = ["need", "ma50", "mkt_prev", "vol_ratio", "swing",
       "mkt_trend",            # NIFTY vs its 200-day average (previous close)
       "oi_chg", "oi_x_up", "has_oi"]   # futures OI change this period; OI change x price change (buildup vs covering)
FEATURES = FEATURES_V1 + NEW
NO_SHAPE = [f for f in FEATURES if f not in ("shape", "shape_t")]


# --------------------------------------------------------------------------- periods
def period_key(idx, tf):
    d = pd.DatetimeIndex(idx).tz_localize(None).normalize()
    if tf == "monthly":
        return d.to_period("M").start_time
    if tf == "weekly":
        return d - pd.to_timedelta(d.dayofweek, unit="D")          # Monday of that week
    return d


def period_ohlc(daily, tf):
    """Period candles from DAILY bars (exchange open/close), indexed by period start."""
    k = period_key(daily.index, tf)
    g = daily.groupby(k)
    return pd.DataFrame({"Open": g["Open"].first(), "High": g["High"].max(),
                         "Low": g["Low"].min(), "Close": g["Close"].last()})


def bar_fractions(path_idx, tf, start):
    """Fraction of the period elapsed at each bar (calendar weekdays, so holidays just leave gaps)."""
    d = pd.DatetimeIndex(path_idx).tz_localize(None)
    days = d.normalize().values.astype("datetime64[D]")
    s = np.datetime64(pd.Timestamp(start).date(), "D")
    if tf == "monthly":
        end = np.datetime64((pd.Timestamp(start) + pd.offsets.MonthBegin(1)).date(), "D")
        total = np.busday_count(s, end)
        return (np.busday_count(s, days) + 1) / total
    # hourly paths: position of each bar inside its own day
    pos = pd.Series(np.arange(len(d)), index=d).groupby(d.normalize()).cumcount().values
    pos = np.minimum(pos, BARS_PER_DAY - 1)
    if tf == "weekly":
        return (np.busday_count(s, days) * BARS_PER_DAY + pos + 1) / (5 * BARS_PER_DAY)
    return (pos + 1) / BARS_PER_DAY


def eligible_periods(daily, tf):
    """Rows where the previous period was red and this one opened at/below its close."""
    p = period_ohlc(daily, tf)
    p["pO"], p["pC"] = p["Open"].shift(1), p["Close"].shift(1)
    e = p[(p["pC"] < p["pO"]) & (p["Open"] <= p["pC"])].copy()
    e["win"] = (e["Close"] >= e["pO"]).astype(int)
    return e


def context_for(sym_daily, tf, market=None):
    """Per-period context known at the period's open: 50-DMA position, NIFTY's previous period."""
    d = sym_daily
    sma = d["Close"].rolling(50).mean()
    ma50 = (d["Close"] / sma - 1).shift(0)
    keys = period_key(d.index, tf)
    first_pos = pd.Series(np.arange(len(d)), index=keys).groupby(level=0).first()
    ctx = {}
    mp = None
    if market is not None and len(market):
        mo = period_ohlc(market, tf)
        mp = (mo["Close"] / mo["Open"] - 1).shift(1)
    for start, pos in first_pos.items():
        m = float(ma50.iloc[pos - 1]) if pos >= 1 and pd.notna(ma50.iloc[pos - 1]) else 0.0
        k = float(mp.get(start, 0.0)) if mp is not None and pd.notna(mp.get(start, np.nan)) else 0.0
        ctx[start] = {"ma50": m, "mkt_prev": k}
    return ctx


def sma50_prev_day(sym_daily):
    """50-day average of daily closes up to the PREVIOUS trading day, indexed by calendar date."""
    s = sym_daily["Close"].rolling(50).mean().shift(1)
    s.index = pd.DatetimeIndex(s.index).tz_localize(None).normalize()
    return s


def sma_for_bars(sma_prev, idx):
    d = pd.DatetimeIndex(idx).tz_localize(None).normalize()
    return sma_prev.reindex(d).values.astype(float)


def prev_day_series(series):
    """Value as of the PREVIOUS trading day, indexed by tz-naive date."""
    s = series.shift(1)
    s.index = pd.DatetimeIndex(s.index).tz_localize(None).normalize()
    return s


def market_trend(market):
    if market is None or market.empty:
        return None
    return prev_day_series(market["Close"] / market["Close"].rolling(200).mean() - 1)


def asof_values(series, idx):
    """series (tz-naive date index) values as of each bar date (last known value on/before it)."""
    d = pd.DatetimeIndex(idx).tz_localize(None).normalize()
    if series is None or len(series) == 0:
        return np.full(len(d), np.nan)
    s = series.dropna()
    s = s[~s.index.duplicated(keep="last")].sort_index()
    if s.empty:
        return np.full(len(d), np.nan)
    pos = np.searchsorted(s.index.values, d.values, side="right") - 1
    vals = s.values.astype(float)
    return np.where(pos >= 0, vals[np.clip(pos, 0, None)], np.nan)


OI = {}          # {symbol: OI Series by date}, filled by set_oi() before build / scan
SUPPORT_ZONE = 0.25   # "near support": entry in the bottom 25% of the PREVIOUS quarter's high-low range
OI_FLAG_PCT = 0.02   # short-buildup warning: OI up more than this while price is down


def quarter_levels(sym_daily, start):
    """Previous calendar quarter's high (resistance) and low (support), relative to the period start."""
    d = sym_daily
    idx = pd.DatetimeIndex(d.index).tz_localize(None)
    q_this = pd.Timestamp(start).to_period("Q")
    m = idx.to_period("Q") == (q_this - 1)
    if m.sum() < 20:
        return {}
    return {"q_hi": float(d["High"].values[m].max()), "q_lo": float(d["Low"].values[m].min())}


def pre_period_oi(sym_daily, oi_prev, start, n=5):
    """OI and price change over the n trading days BEFORE the period (oi_prev is already 'as of previous day')."""
    di = pd.DatetimeIndex(sym_daily.index).tz_localize(None).normalize()
    i = int(np.searchsorted(di.values, np.datetime64(pd.Timestamp(start))))
    if i - n - 1 < 0:
        return {}
    o = asof_values(oi_prev, [di[i], di[i - n]])           # OI as of the day before start, and n days earlier
    c = sym_daily["Close"].values
    if not np.all(np.isfinite(o)) or o[1] <= 0:
        return {}
    return {"oi_5d": float(o[0] / o[1] - 1), "px_5d": float(c[i - 1] / c[i - 1 - n] - 1)}


def set_oi(oi_map):
    global OI
    OI = {s: prev_day_series(v) for s, v in (oi_map or {}).items()}


def paths_for(sym_daily, sym_hourly, tf, market=None, sym=None):
    """Yield (period_start, period_row, closes, fractions, volumes, context) for eligible periods."""
    e = eligible_periods(sym_daily, tf)
    if e.empty:
        return
    src = sym_daily if TF[tf]["path"] == "daily" else sym_hourly
    if src is None or src.empty:
        return
    keys = period_key(src.index, tf)
    groups = {k: g for k, g in src.groupby(keys)}
    ctx = context_for(sym_daily, tf, market)
    sma_prev = sma50_prev_day(sym_daily)
    mtr = market_trend(market)
    oi = OI.get(sym) if sym else None
    starts = sorted(groups)
    prev_of = {b: a for a, b in zip(starts, starts[1:])}
    for start, row in e.iterrows():
        g = groups.get(start)
        if g is None or len(g) < TF[tf]["min_bars"] + 1:
            continue
        f = bar_fractions(g.index, tf, start)
        c = dict(ctx.get(start, {"ma50": 0.0, "mkt_prev": 0.0}))
        pg = groups.get(prev_of.get(start))
        c["prev_vol"] = float(pg["Volume"].mean()) if pg is not None and "Volume" in pg else 0.0
        c["sma50"] = sma_for_bars(sma_prev, g.index)
        vols = g["Volume"].values.astype(float) if "Volume" in g else np.zeros(len(g))
        c["dates"] = pd.DatetimeIndex(g.index).tz_localize(None).normalize().values
        c["tf"] = tf
        c.update(quarter_levels(sym_daily, start))
        c["mkt200"] = asof_values(mtr, g.index) if mtr is not None else None
        if oi is not None:
            c["oi"] = asof_values(oi, g.index)
            c["oi_start"] = float(asof_values(oi, [pd.Timestamp(start)])[0])
            c.update(pre_period_oi(sym_daily, oi, start))
        yield start, row, g["Close"].values.astype(float), f, vols, c


# --------------------------------------------------------------------------- baseline
def scale100(a):
    a = np.asarray(a, float)
    rng = a.max() - a.min()
    return np.zeros_like(a) if rng == 0 else (a - a.min()) / rng * 100


def baseline_from(paths, n):
    """Average 0-100 shape of completed engulfing paths, sampled at n evenly spaced points."""
    grid = np.arange(1, n + 1) / n
    rows = []
    for closes, f in paths:
        if len(closes) < 3:
            continue
        rows.append(scale100(np.interp(grid, f, closes)))
    return np.round(np.mean(rows, axis=0), 1) if rows else None


def baseline_at(base, f):
    n = len(base)
    return np.interp(f, np.arange(1, n + 1) / n, base)


def shape_corr(closes, f, base):
    if len(closes) < 4 or np.std(closes) == 0:
        return 0.0
    b = baseline_at(base, f)
    if np.std(b) == 0:
        return 0.0
    return float(np.corrcoef(closes, b)[0, 1])


def features(closes, f, row, base, vols=None, ctx=None):
    """Feature dict for a period observed up to its last bar in `closes`."""
    ctx = ctx or {}
    body = row["pO"] - row["pC"]
    x = closes[-1]
    t = float(f[-1])
    prog = float(np.clip((x - row["pC"]) / body, -3, 3))
    shape = shape_corr(closes, f, base)
    conf = {                                              # confirmation points (1 each)
        "c_above_open": int(x > row["Open"]),             # trading above this period's open
        "c_half_way": int(prog >= 0.5),                   # at least half-way from prev close to prev open
        "c_shape": int(shape >= 0.5),                     # path so far follows the baseline
        "c_momentum": int(len(closes) >= 3 and x > closes[-3]),   # higher than 2 bars ago
        "c_above_avg": int(x >= float(np.mean(closes))),  # above the average price of the period so far
        "c_no_short_buildup": int(not short_buildup(x, row, ctx, len(closes))),   # OI not rising while price falls
    }
    return {"t": t, "prog": prog, "prog_t": prog * t, "shape": shape, "shape_t": shape * t,
            "body": float(np.log1p(body / row["pC"] * 100)),
            "gap": float(np.clip((row["Open"] - row["pC"]) / body, -3, 0)),
            "need": float(np.clip((row["pO"] / x - 1) * 100, -5, 30)),
            "ma50": float(np.clip(ctx.get("ma50", 0.0), -0.5, 0.5)),
            "mkt_prev": float(np.clip(ctx.get("mkt_prev", 0.0), -0.2, 0.2)),
            "vol_ratio": float(np.clip(np.log((np.mean(vols) + 1) / (ctx.get("prev_vol", 0.0) + 1)), -3, 3))
            if vols is not None and ctx.get("prev_vol", 0) > 0 else 0.0,
            "swing": float(np.clip((np.max(closes) - np.min(closes)) / body, 0, 5)),
            "ma50_now": ma50_now(x, ctx, len(closes)),
            **market_oi_feats(x, row, ctx, len(closes)),
            **support_feats(x, ctx),
            **conf, "confirmations": sum(conf.values())}


def support_feats(x, ctx):
    hi, lo = ctx.get("q_hi", np.nan), ctx.get("q_lo", np.nan)
    if not (np.isfinite(hi) and np.isfinite(lo)) or hi <= lo:
        return {"q_pos": float("nan"), "q_hi": float("nan"), "q_lo": float("nan")}
    return {"q_pos": float((x - lo) / (hi - lo)), "q_hi": float(hi), "q_lo": float(lo)}


def near_support(q_pos, zone=None):
    zone = SUPPORT_ZONE if zone is None else zone
    return np.isfinite(q_pos) and -0.15 <= q_pos <= zone     # allow a small undercut below the quarter low


def short_buildup(x, row, ctx, k):
    """True = warning. Daily timeframe (ctx has no in-period OI change): OI up / price down over the 5 days
    before the day. Monthly/weekly: OI up more than OI_FLAG_PCT this period while price is below the period open."""
    if ctx.get("tf") == "daily":
        return bool(ctx.get("oi_5d", 0) > OI_FLAG_PCT and ctx.get("px_5d", 0) < 0)
    o, o0 = ctx.get("oi"), ctx.get("oi_start", np.nan)
    if o is None or len(o) < k or not np.isfinite(o[k - 1]) or not np.isfinite(o0) or o0 <= 0:
        return False
    return bool(o[k - 1] / o0 - 1 > OI_FLAG_PCT and x < row["Open"])


def market_oi_feats(x, row, ctx, k):
    m = ctx.get("mkt200")
    mt = float(m[k - 1]) if m is not None and len(m) >= k and np.isfinite(m[k - 1]) else 0.0
    o, o0 = ctx.get("oi"), ctx.get("oi_start", np.nan)
    if o is not None and len(o) >= k and np.isfinite(o[k - 1]) and np.isfinite(o0) and o0 > 0:
        oc = float(np.clip(o[k - 1] / o0 - 1, -1, 1))
        has = 1.0
    else:
        oc, has = 0.0, 0.0
    up = float(np.clip((x / row["Open"] - 1) * 10, -1, 1))
    return {"mkt_trend": float(np.clip(mt, -0.3, 0.3)), "oi_chg": oc, "oi_x_up": oc * up, "has_oi": has}


def ma50_now(x, ctx, k):
    """Current price vs the 50-day average (as of the previous close). NaN if not enough history."""
    sma = ctx.get("sma50")
    if sma is None or len(sma) < k or not np.isfinite(sma[k - 1]) or sma[k - 1] <= 0:
        return float("nan")
    return float(x / sma[k - 1] - 1)


# --------------------------------------------------------------------------- mid-period checkpoints
# When the 1:20 PM scan is allowed to RECOMMEND (it reports every day, but recommends only here):
#   monthly - trading days around the middle of the month (40-60% of the month elapsed)
#   weekly  - Wednesday, after the 12:15 1-hour candle (4th bar of the 3rd day)
#   daily   - every day, after the 12:15 1-hour candle (4 of 7 bars)
QUARTER_START_MONTHS = {1, 4, 7, 10}   # qualifier: engulfing must form in the first month of a quarter
QUARTER_GATE = {"monthly": False, "weekly": False, "daily": True}   # daily timeframe only
NIFTY200_GATE = True   # recommend only when NIFTY is at/above its 200-day average
MA50_GATE = None      # 50-DMA filter removed (Dec 2026); set e.g. 0.0 to require price >= 50-DMA again
CONF_CHECKS = ["c_above_open", "c_half_way", "c_shape", "c_momentum", "c_above_avg", "c_no_short_buildup"]


def in_mid_window(tf, t):
    if tf == "monthly":
        return 0.4 <= t <= 0.6
    if tf == "weekly":
        return abs(t - 18 / 35) < 1e-3          # Wednesday, 4th 1-hour bar (holidays don't shift it)
    return abs(t - 4 / 7) < 1e-3                # 4th 1-hour bar of the day


def in_quarter_first_month(start):
    return pd.Timestamp(start).month in QUARTER_START_MONTHS


def first_signals(df, tf, min_conf, p_min, ma_gate=None, q_gate=False, n_gate=False, s_zone=None):
    """One signal per period: the first mid-window checkpoint where the rule fires and the
    engulf level (previous open) has NOT been reached yet - so there is still a move to catch.
    ma_gate: also require price >= 50-day average * (1 + ma_gate)."""
    if df.empty:
        return df
    m = df[df["t"].apply(lambda t: in_mid_window(tf, t)) & (df["prog"] < 1)]
    if ma_gate is not None:
        m = m[m["ma50_now"] >= ma_gate]
    if q_gate:
        m = m[m["start"].apply(in_quarter_first_month)]
    if n_gate:
        m = m[m["mkt_trend"] >= 0]
    if s_zone is not None:
        m = m[m["q_pos"].apply(lambda v: near_support(v, s_zone))]
    m = m[(m["confirmations"] >= min_conf) & (m["p"] >= p_min)]
    return m.sort_values("k").groupby(["sym", "start"], as_index=False).first()


# --------------------------------------------------------------------------- trade simulation
HOLD_DAYS = {"monthly": 20, "weekly": 5, "daily": 3}       # time exit, trading days after the entry day
MIN_RISK = {"monthly": 0.02, "weekly": 0.01, "daily": 0.005}
TARGET_R = (1.0, 1.5, 2.0, 3.0)
COST = 0.001                                               # round-trip cost, fraction of entry


def trade_levels(entry, low_so_far, tf, k_r):
    stop = min(low_so_far, entry * (1 - MIN_RISK[tf]))
    risk = entry - stop
    return stop, entry + k_r * risk, risk


def simulate(sig, daily, tf, k_r, target_mode="R"):
    """Add trade outcome columns: R multiple, % return, exit reason. Stop is assumed first if both hit."""
    if sig.empty:
        return sig
    out = []
    for _, r in sig.iterrows():
        d = daily.get(r["sym"])
        if d is None:
            continue
        idx = pd.DatetimeIndex(d.index).tz_localize(None).normalize()
        after = np.where(idx > pd.Timestamp(r["entry_date"]))[0][:HOLD_DAYS[tf]]
        if len(after) < HOLD_DAYS[tf]:
            continue                                        # not enough future data (recent signals)
        stop, target, risk = trade_levels(r["entry"], r["low_so_far"], tf, k_r)
        if target_mode == "resistance":
            if not np.isfinite(r.get("q_hi", np.nan)) or r["q_hi"] <= r["entry"] * 1.005:
                continue                                    # no room up to resistance
            target = r["q_hi"]
        op, lo, hi, cl = (d[c].values[after] for c in ("Open", "Low", "High", "Close"))
        exit_px, why = cl[-1], "time"
        for j in range(len(after)):
            if op[j] <= stop:                                # gapped through the stop: filled at the open
                exit_px, why = op[j], "stop"
                break
            if op[j] >= target:                              # gapped through the target: filled at the open
                exit_px, why = op[j], "target"
                break
            if lo[j] <= stop:
                exit_px, why = stop, "stop"
                break
            if hi[j] >= target:
                exit_px, why = target, "target"
                break
        pct = exit_px / r["entry"] - 1 - COST
        exit_day = idx[after[j]] if why != "time" else idx[after[-1]]
        out.append({**r.to_dict(), "exit": why, "exit_price": float(exit_px), "exit_date": exit_day,
                    "trade_pct": pct, "R": pct * r["entry"] / risk, "stop": stop, "target": target})
    return pd.DataFrame(out)


def trade_stats(t):
    if t is None or t.empty:
        return {"trades": 0}
    gains, losses = t.loc[t["R"] > 0, "R"].sum(), -t.loc[t["R"] < 0, "R"].sum()
    return {"trades": int(len(t)), "win_rate": round(float((t["R"] > 0).mean()), 3),
            "avg_R": round(float(t["R"].mean()), 3), "avg_trade_%": round(float(t["trade_pct"].mean() * 100), 2),
            "profit_factor": round(float(gains / losses), 2) if losses > 0 else None,
            "hit_target": round(float((t["exit"] == "target").mean()), 3),
            "hit_stop": round(float((t["exit"] == "stop").mean()), 3)}


def choose_trade_rule(train, tf, daily, ma_gate, q_gate, n_gate=False, s_zone=None):
    """Pick min confirmations, min probability and target multiple on TRAINING data by average R."""
    base = first_signals(train, tf, 0, 0, ma_gate, q_gate, n_gate, s_zone)
    floor = max(10 if s_zone is not None else 15, int(0.05 * len(base)))
    best, best_r = None, -9
    for c in range(0, len(CONF_CHECKS) + 1):
        for pm in (0, .3, .4, .5, .6):
            sig = first_signals(train, tf, c, pm, ma_gate, q_gate, n_gate, s_zone)
            if len(sig) < floor:
                continue
            for k_r in TARGET_R:
                st = trade_stats(simulate(sig, daily, tf, k_r))
                if st["trades"] >= floor and st["avg_R"] > best_r + 0.01:
                    best, best_r = {"min_confirmations": c, "min_prob": pm, "target_R": k_r}, st["avg_R"]
    return best or {"min_confirmations": 3, "min_prob": 0.4, "target_R": 2.0}


def rule_stats(sig):
    if sig.empty:
        return {"signals": 0, "completed": None, "avg_move_to_close_%": None, "median_move_%": None}
    return {"signals": int(len(sig)), "completed": round(float(sig["win"].mean()), 3),
            "avg_move_to_close_%": round(float(sig["ret"].mean() * 100), 2),
            "median_move_%": round(float(sig["ret"].median() * 100), 2)}


def choose_rule(train, tf, ma_gate=None, q_gate=False):
    """Pick min confirmations + min probability on TRAINING data only (after the gates)."""
    allmid = first_signals(train, tf, 0, 0, ma_gate, q_gate)
    floor_min = 10 if q_gate else 20
    floor = max(floor_min, int(0.05 * len(allmid)))
    best = (None, -1)
    for c in range(0, len(CONF_CHECKS) + 1):
        for pm in (0, .3, .4, .5, .6, .7):
            st = rule_stats(first_signals(train, tf, c, pm, ma_gate, q_gate))
            if st["signals"] >= floor and st["completed"] is not None and st["completed"] > best[1] + 0.005:
                best = ({"min_confirmations": c, "min_prob": pm}, st["completed"])
    return best[0] or {"min_confirmations": 3, "min_prob": 0.5}


# --------------------------------------------------------------------------- logistic
def fit_logit(X, y, l2=1.0, iters=50):
    mu, sd = X.mean(0), X.std(0)
    sd[sd == 0] = 1
    Z = np.c_[np.ones(len(X)), (X - mu) / sd]
    w = np.zeros(Z.shape[1])
    R = np.eye(len(w)) * l2
    R[0, 0] = 0
    for _ in range(iters):
        p = 1 / (1 + np.exp(-Z @ w))
        g = Z.T @ (p - y) + R @ w
        H = (Z * (p * (1 - p))[:, None]).T @ Z + R
        step = np.linalg.solve(H, g)
        w -= step
        if np.abs(step).max() < 1e-6:
            break
    return {"w": w.tolist(), "mu": mu.tolist(), "sd": sd.tolist()}


def predict(model, X):
    Z = np.c_[np.ones(len(X)), (np.asarray(X) - model["mu"]) / model["sd"]]
    return 1 / (1 + np.exp(-Z @ np.asarray(model["w"])))


def auc(y, p):
    y, p = np.asarray(y), np.asarray(p)
    pos, neg = p[y == 1], p[y == 0]
    if len(pos) == 0 or len(neg) == 0:
        return float("nan")
    r = pd.Series(np.r_[pos, neg]).rank().values
    return float((r[:len(pos)].sum() - len(pos) * (len(pos) + 1) / 2) / (len(pos) * len(neg)))


# --------------------------------------------------------------------------- training
def collect(daily, hourly, tf, base, period_filter=None, market=None):
    """Feature rows for every completed bar (except the last) of every eligible period."""
    rows = []
    for sym, d in daily.items():
        h = hourly.get(sym) if hourly else None
        for start, row, closes, f, vols, ctx in paths_for(d, h, tf, market, sym) or []:
            if period_filter is not None and not period_filter(start):
                continue
            for k in range(TF[tf]["min_bars"], len(closes)):          # never include the final bar
                ft = features(closes[:k], f[:k], row, base_for(base, sym), vols[:k], ctx)
                ft.update({"sym": sym, "start": start, "k": k, "win": int(row["win"]),
                           "ret": float(row["Close"] / closes[k - 1] - 1),    # move left to period close
                           "entry": float(closes[k - 1]), "low_so_far": float(np.min(closes[:k])),
                           "entry_date": ctx["dates"][k - 1]})
                rows.append(ft)
    return pd.DataFrame(rows)


def winning_paths(daily, hourly, tf, period_filter=None, sector=None):
    out = []
    for sym, d in daily.items():
        if sector is not None and sector_of(sym) != sector:
            continue
        h = hourly.get(sym) if hourly else None
        for start, row, closes, f, _, _ in paths_for(d, h, tf) or []:
            if row["win"] == 1 and (period_filter is None or period_filter(start)):
                out.append((closes, f))
    return out


def sector_bases(daily, hourly, tf, period_filter=None):
    """{"_all": overall baseline, <sector>: sector baseline (only if enough examples)} + example counts."""
    n = TF[tf]["n"]
    bases = {"_all": baseline_from(winning_paths(daily, hourly, tf, period_filter), n)}
    counts = {}
    for sec in sorted({sector_of(s) for s in daily}):
        w = winning_paths(daily, hourly, tf, period_filter, sec)
        counts[sec] = len(w)
        if len(w) >= MIN_SECTOR_EXAMPLES[tf]:
            bases[sec] = baseline_from(w, n)
    return bases, counts


def base_for(bases, sym):
    """Baseline array for a stock: its sector's if available, else the overall one."""
    if isinstance(bases, dict):
        b = bases.get(sector_of(sym))
        return bases["_all"] if b is None else b
    return bases


def calibration(y, p, bins=(0, .1, .2, .3, .4, .5, .6, .7, .8, .9, 1.0001)):
    df = pd.DataFrame({"y": y, "p": p})
    df["bin"] = pd.cut(df["p"], bins, right=False)
    t = df.groupby("bin", observed=True).agg(samples=("y", "size"), predicted=("p", "mean"), actual=("y", "mean"))
    return [{"bin": str(i), "samples": int(r.samples), "predicted": round(float(r.predicted), 3),
             "actual": round(float(r.actual), 3)} for i, r in t.iterrows()]


def build(daily, hourly, test_frac=1 / 3, market=None):
    """Fit + honestly test each timeframe. Returns a JSON-able model dict."""
    out = {}
    for tf, cfg in TF.items():
        src = daily if cfg["path"] == "daily" else hourly
        starts = sorted({period_key(df.index, tf)[0] for df in src.values() if len(df)}) if src else []
        if not starts:
            continue
        first = min(starts)
        last = max(period_key(df.index, tf)[-1] for df in src.values() if len(df))
        cut = first + (last - first) * (1 - test_frac)
        train_f, test_f = (lambda s, c=cut, a=first: a <= s < c), (lambda s, c=cut: s >= c)
        # restrict daily-bar history for hourly-path timeframes to the hourly window
        h_start = min(df.index[0] for df in hourly.values()).tz_localize(None).normalize() if hourly else None
        if cfg["path"] == "hourly" and h_start is not None:
            train_f = (lambda s, c=cut, a=h_start: a <= s < c)

        sec_train, _ = sector_bases(daily, hourly, tf, train_f)
        base_train = sec_train["_all"]
        if base_train is None:
            continue
        tr = collect(daily, hourly, tf, sec_train, train_f, market)          # shape vs the stock's SECTOR baseline
        te = collect(daily, hourly, tf, sec_train, test_f, market)
        te_o = collect(daily, hourly, tf, base_train, test_f, market)        # same, vs the OVERALL baseline
        tr_o = collect(daily, hourly, tf, base_train, train_f, market)
        res = {"n_points": cfg["n"], "test_from": str(cut.date()),
               "train_periods": int(tr[["sym", "start"]].drop_duplicates().shape[0]) if len(tr) else 0,
               "test_periods": int(te[["sym", "start"]].drop_duplicates().shape[0]) if len(te) else 0}
        if len(tr) > 50 and len(te) > 50 and tr["win"].nunique() == 2:
            m_full = fit_logit(tr[FEATURES].values, tr["win"].values)
            m_base = fit_logit(tr[NO_SHAPE].values, tr["win"].values)
            m_v1 = fit_logit(tr[FEATURES_V1].values, tr["win"].values)
            p_v1 = predict(m_v1, te[FEATURES_V1].values)
            m_o = fit_logit(tr_o[FEATURES].values, tr_o["win"].values)
            p_o = predict(m_o, te_o[FEATURES].values)
            p_full, p_base = predict(m_full, te[FEATURES].values), predict(m_base, te[NO_SHAPE].values)
            y = te["win"].values
            brier = lambda p: float(np.mean((p - y) ** 2))
            tr["p"], te["p"] = predict(m_full, tr[FEATURES].values), p_full
            qg = QUARTER_GATE.get(tf, False)
            rule = choose_rule(tr, tf, MA50_GATE, qg)
            rule["ma50_gate"] = MA50_GATE
            rule["quarter_first_month"] = qg
            rule_nogate = choose_rule(tr, tf)
            rule_noq = choose_rule(tr, tf, MA50_GATE)
            res["recommend_rule"] = rule
            res["recommend_test"] = {
                "rule": rule,
                "with_rule": rule_stats(first_signals(te, tf, rule["min_confirmations"], rule["min_prob"], MA50_GATE, qg)),
                "without_quarter_gate": {"rule": rule_noq, **rule_stats(first_signals(
                    te, tf, rule_noq["min_confirmations"], rule_noq["min_prob"], MA50_GATE))},
                "all_mid_quarter_first_month": rule_stats(first_signals(te, tf, 0, 0, None, True)),
                "all_mid_above_ma50": rule_stats(first_signals(te, tf, 0, 0, MA50_GATE)),
                "all_mid_period_eligible": rule_stats(first_signals(te, tf, 0, 0)),
                "without_ma50_gate": {"rule": rule_nogate, **rule_stats(first_signals(
                    te, tf, rule_nogate["min_confirmations"], rule_nogate["min_prob"]))},
                "by_confirmations": {str(c): rule_stats(first_signals(te, tf, c, 0, MA50_GATE)) for c in range(6)},
            }
            # ---- trade-based rule: chosen on training data by average R (profit per unit of risk)
            ng = NIFTY200_GATE
            trule = choose_trade_rule(tr, tf, daily, MA50_GATE, qg, ng, SUPPORT_ZONE)
            trule.update({"ma50_gate": MA50_GATE, "quarter_first_month": qg, "nifty_above_200dma": ng,
                          "support_zone": SUPPORT_ZONE,
                          "hold_days": HOLD_DAYS[tf],
                          "min_risk": MIN_RISK[tf], "cost": COST})
            res["trade_rule"] = trule
            t_sig = first_signals(te, tf, trule["min_confirmations"], trule["min_prob"], MA50_GATE, qg, ng, SUPPORT_ZONE)
            t_old = first_signals(te, tf, rule["min_confirmations"], rule["min_prob"], MA50_GATE, qg)
            t_all = first_signals(te, tf, 0, 0, MA50_GATE, qg)
            mid_all = first_signals(te, tf, 0, 0)
            res["oi_flag_test"] = {
                "no_short_buildup": {**rule_stats(mid_all[mid_all["c_no_short_buildup"] == 1]),
                                     **{"trade_" + k: v for k, v in trade_stats(simulate(
                                         mid_all[mid_all["c_no_short_buildup"] == 1], daily, tf, 2.0)).items()}},
                "short_buildup_flag": {**rule_stats(mid_all[mid_all["c_no_short_buildup"] == 0]),
                                       **{"trade_" + k: v for k, v in trade_stats(simulate(
                                           mid_all[mid_all["c_no_short_buildup"] == 0], daily, tf, 2.0)).items()}},
            } if len(mid_all) else {}
            res["trade_test"] = {
                "rule": trule,
                "trade_rule": trade_stats(simulate(t_sig, daily, tf, trule["target_R"])),
                "completion_rule_same_exits": trade_stats(simulate(t_old, daily, tf, trule["target_R"])),
                "all_candidates_same_exits": trade_stats(simulate(t_all, daily, tf, trule["target_R"])),
                "train": trade_stats(simulate(first_signals(tr, tf, trule["min_confirmations"], trule["min_prob"],
                                                            MA50_GATE, qg, ng, SUPPORT_ZONE), daily, tf, trule["target_R"])),
            }
            res["test"] = {
                "base_rate": round(float(y.mean()), 3),
                "auc_with_shape": round(auc(y, p_full), 3), "auc_without_shape": round(auc(y, p_base), 3),
                "auc_before_new_attributes": round(auc(y, p_v1), 3),
                "auc_overall_baseline": round(auc(te_o["win"].values, p_o), 3),
                "shape_vs_win_corr_sector": round(float(np.corrcoef(te["shape"], y)[0, 1]), 3),
                "shape_vs_win_corr_overall": round(float(np.corrcoef(te_o["shape"], te_o["win"])[0, 1]), 3),
                "brier_with_shape": round(brier(p_full), 4), "brier_without_shape": round(brier(p_base), 4),
                "brier_always_base_rate": round(brier(np.full_like(p_full, tr["win"].mean())), 4),
                "calibration": calibration(y, p_full),
                "shape_coef_sign": "positive" if m_full["w"][1 + FEATURES.index("shape")] > 0 else "negative",
            }
            # win rate of the scanner's typical shortlist: the top probability bucket at mid-period
            mid = te[(te["t"] >= 0.4) & (te["t"] <= 0.6)].copy()
            if len(mid):
                mid["p"] = predict(m_full, mid[FEATURES].values)
                hi = mid[mid["p"] >= 0.6]
                res["test"]["midperiod_p60"] = {"signals": int(len(hi)),
                                                "completed": round(float(hi["win"].mean()), 3) if len(hi) else None,
                                                "all_eligible": round(float(mid["win"].mean()), 3)}
        # live model: baseline + logistic refit on ALL history
        all_f = (lambda s, a=h_start: s >= a) if (cfg["path"] == "hourly" and h_start is not None) else None
        sec_all, counts = sector_bases(daily, hourly, tf, all_f)
        base_all = sec_all["_all"]
        al = collect(daily, hourly, tf, sec_all, all_f, market)
        res["baseline"] = base_all.tolist()
        res["sector_baselines"] = {sec: {"examples": counts.get(sec, 0),
                                         "baseline": (sec_all[sec].tolist() if sec in sec_all else None)}
                                   for sec in counts}
        res["baseline_train_only"] = base_train.tolist()
        res["completed_examples"] = int(len(winning_paths(daily, hourly, tf, all_f)))
        if len(al) > 50 and al["win"].nunique() == 2:
            res["model"] = fit_logit(al[FEATURES].values, al["win"].values)
            res["walk_forward"] = walk_forward(al, tf, daily)
        out[tf] = res
    return out


# --------------------------------------------------------------------------- live scoring
def current_state(sym_daily, sym_hourly, tf, base, market=None, sym=None):
    """Features for the period in progress right now (None if not eligible or too few bars)."""
    p = period_ohlc(sym_daily, tf)
    if len(p) < 2:
        return None
    cur, prev = p.iloc[-1], p.iloc[-2]
    if not (prev["Close"] < prev["Open"] and cur["Open"] <= prev["Close"]):
        return None
    start = p.index[-1]
    src = sym_daily if TF[tf]["path"] == "daily" else sym_hourly
    if src is None or src.empty:
        return None
    g = src[period_key(src.index, tf) == start]
    if len(g) < TF[tf]["min_bars"]:
        return None
    closes = g["Close"].values.astype(float)
    f = bar_fractions(g.index, tf, start)
    row = {"Open": cur["Open"], "pO": prev["Open"], "pC": prev["Close"]}
    ctx = dict(context_for(sym_daily, tf, market).get(start, {"ma50": 0.0, "mkt_prev": 0.0}))
    pkeys = period_key(src.index, tf)
    prev_bars = src[pkeys == p.index[-2]]
    ctx["prev_vol"] = float(prev_bars["Volume"].mean()) if len(prev_bars) and "Volume" in prev_bars else 0.0
    ctx["sma50"] = sma_for_bars(sma50_prev_day(sym_daily), g.index)
    mtr = market_trend(market)
    ctx["mkt200"] = asof_values(mtr, g.index) if mtr is not None else None
    ctx["tf"] = tf
    ctx.update(quarter_levels(sym_daily, start))
    if sym in OI:
        ctx["oi"] = asof_values(OI[sym], g.index)
        ctx["oi_start"] = float(asof_values(OI[sym], [pd.Timestamp(start)])[0])
        ctx.update(pre_period_oi(sym_daily, OI[sym], start))
    vols = g["Volume"].values.astype(float) if "Volume" in g else None
    ft = features(closes, f, row, np.asarray(base), vols, ctx)
    ft.update({"period_start": str(start.date()), "bars": len(closes), "last": round(float(closes[-1]), 2),
               "prev_open": round(float(prev["Open"]), 2), "prev_close": round(float(prev["Close"]), 2),
               "open": round(float(cur["Open"]), 2),
               "need_%": round(float((prev["Open"] / closes[-1] - 1) * 100), 2),
               "low_so_far": float(np.min(closes)),
               "sma50": round(float(closes[-1] / (1 + ft["ma50_now"])), 2)
               if np.isfinite(ft["ma50_now"]) else None})
    return ft


# --------------------------------------------------------------------------- after the engulfing
POST_HORIZON = {"monthly": 60, "weekly": 20, "daily": 10}     # trading days followed after the engulf closes


def post_curves(daily, control_step=7):
    """
    What price does AFTER a bullish engulfing completes (daily closes, % from the engulfing close).
    Also a CONTROL curve: the same horizon from ordinary stock-days, so any edge is visible.
    """
    out = {}
    for tf, H in POST_HORIZON.items():
        paths, ctrl, broke, newhi, qflag = [], [], [], [], []
        for sym, d in daily.items():
            d = d.dropna(subset=["Open", "Close"])
            if len(d) < H + 60:
                continue
            c, hi, lo = d["Close"].values, d["High"].values, d["Low"].values
            keys = period_key(d.index, tf)
            pos = pd.Series(np.arange(len(d)), index=keys)
            first, last = pos.groupby(level=0).first(), pos.groupby(level=0).last()
            starts = list(first.index)
            for a, b in zip(starts, starts[1:]):
                p0, p1, c0, c1 = first[a], last[a], first[b], last[b]
                pO, pC, O, C = d["Open"].iloc[p0], c[p1], d["Open"].iloc[c0], c[c1]
                if not (pC < pO and O <= pC and C >= pO) or c1 + H >= len(d):
                    continue
                fw = c[c1 + 1:c1 + H + 1] / C - 1
                paths.append(fw)
                qflag.append(in_quarter_first_month(b))
                elow, ehigh = lo[c0:c1 + 1].min(), hi[c0:c1 + 1].max()
                below = np.where(c[c1 + 1:c1 + H + 1] < elow)[0]
                above = np.where(c[c1 + 1:c1 + H + 1] > ehigh)[0]
                broke.append(len(below) > 0)
                newhi.append(int(above[0]) + 1 if len(above) else None)
            for i in range(60, len(d) - H, control_step):
                ctrl.append(c[i + 1:i + H + 1] / c[i] - 1)
        if not paths:
            continue
        A, B = np.array(paths) * 100, np.array(ctrl) * 100
        r = lambda x: [round(float(v), 2) for v in x]
        nh = [x for x in newhi if x is not None]
        out[tf] = {"horizon_days": H, "examples": len(A), "control_samples": len(B),
                   "median": r(np.median(A, 0)), "p25": r(np.percentile(A, 25, 0)), "p75": r(np.percentile(A, 75, 0)),
                   "mean": r(A.mean(0)), "pct_up": r((A > 0).mean(0) * 100),
                   "control_median": r(np.median(B, 0)), "control_mean": r(B.mean(0)),
                   "control_pct_up": r((B > 0).mean(0) * 100),
                   "pct_closed_below_engulf_low": round(float(np.mean(broke)) * 100, 1),
                   "pct_made_new_high": round(len(nh) / len(newhi) * 100, 1),
                   "median_days_to_new_high": int(np.median(nh)) if nh else None}
        q = np.array(qflag)
        if q.sum() >= 10:
            Q = A[q]
            out[tf]["quarter_first_month"] = {
                "examples": int(q.sum()), "median": r(np.median(Q, 0)), "mean": r(Q.mean(0)),
                "pct_up": r((Q > 0).mean(0) * 100),
                "pct_closed_below_engulf_low": round(float(np.mean(np.array(broke)[q])) * 100, 1)}
    return out


# --------------------------------------------------------------------------- year-by-year test
def walk_forward(rows, tf, daily, min_train_years=0.9):
    """
    For each calendar year: fit the probability model and choose the trade rule using ONLY earlier
    data, then trade that year. Reported with and without the NIFTY 200-DMA filter.
    (The shape baseline here uses all years - shape adds almost nothing to the model, so the leak is small.)
    """
    if rows.empty:
        return {}
    rows = rows.copy()
    rows["year"] = pd.to_datetime(rows["start"]).dt.year
    first = pd.to_datetime(rows["start"]).min()
    qg = QUARTER_GATE.get(tf, False)
    out = {}
    variants = (("with_nifty_filter", True, None, MA50_GATE), ("without_nifty_filter", False, None, MA50_GATE),
                ("near_support_15", NIFTY200_GATE, 0.15, MA50_GATE), ("near_support_25", NIFTY200_GATE, 0.25, MA50_GATE),
                ("near_support_35", NIFTY200_GATE, 0.35, MA50_GATE),
                ("near_support_15_no_ma50", NIFTY200_GATE, 0.15, None),
                ("near_support_25_no_ma50", NIFTY200_GATE, 0.25, None),
                ("near_support_35_no_ma50", NIFTY200_GATE, 0.35, None),
                ("near_support_25_no_ma50_no_nifty", False, 0.25, None))
    variants = [(v, ng, sz, mg, qg) for v, ng, sz, mg in variants]
    if tf == "daily":                                   # same tests WITHOUT the Jan/Apr/Jul/Oct rule
        variants += [("live_rule_no_quarter_rule", NIFTY200_GATE, SUPPORT_ZONE, MA50_GATE, False),
                     ("live_rule_with_quarter_rule", NIFTY200_GATE, SUPPORT_ZONE, MA50_GATE, True),
                     ("no_nifty_no_support_no_quarter_rule", False, None, None, False),
                     ("no_nifty_no_support_with_quarter_rule", False, None, None, True)]
    trade_log = []
    for variant, ng, sz, mg, qg in variants:
        per_year, all_trades = {}, []
        for y in sorted(rows["year"].unique()):
            if (pd.Timestamp(f"{y}-01-01") - first).days < 365 * min_train_years:
                continue
            tr, te = rows[rows["year"] < y].copy(), rows[rows["year"] == y].copy()
            if tr["win"].nunique() < 2 or te.empty:
                continue
            mdl = fit_logit(tr[FEATURES].values, tr["win"].values)
            tr["p"], te["p"] = predict(mdl, tr[FEATURES].values), predict(mdl, te[FEATURES].values)
            rule = choose_trade_rule(tr, tf, daily, mg, qg, ng, sz)
            sig = first_signals(te, tf, rule["min_confirmations"], rule["min_prob"], mg, qg, ng, sz)
            t = simulate(sig, daily, tf, rule["target_R"])
            allc = simulate(first_signals(te, tf, 0, 0, mg, qg, ng, sz), daily, tf, rule["target_R"])
            per_year[int(y)] = {"rule": rule, "picks": trade_stats(t), "all_candidates": trade_stats(allc)}
            if sz is not None:
                tres = simulate(sig, daily, tf, rule["target_R"], "resistance")
                per_year[int(y)]["picks_target_resistance"] = trade_stats(tres)
                if sz == SUPPORT_ZONE and t is not None and not t.empty:
                    t = t.assign(variant=variant)
                    log = t[["sym", "start", "entry_date", "entry", "stop", "target", "exit", "exit_date",
                             "exit_price", "trade_pct", "R", "q_lo", "q_hi", "q_pos", "confirmations", "p", "variant"]].copy()
                    log.insert(0, "timeframe", tf)
                    trade_log.append(log)
            if t is not None and not t.empty:
                all_trades.append(t)
        tot = pd.concat(all_trades) if all_trades else pd.DataFrame()
        tot_res = [v.get("picks_target_resistance") for v in per_year.values() if v.get("picks_target_resistance")]
        out[variant] = {"by_year": per_year, "total": trade_stats(tot),
                        "years_profitable": sum(1 for v in per_year.values()
                                                if v["picks"].get("avg_R", -1) > 0)}
    out["_trade_log"] = pd.concat(trade_log) if trade_log else pd.DataFrame()
    return out


# --------------------------------------------------------------------------- OI baselines
OI_RAW = {}      # {symbol: total futures OI by date, same-day (end of day) values}


def set_oi_raw(oi_map):
    global OI_RAW
    OI_RAW = {s: v[~v.index.duplicated(keep="last")].sort_index() for s, v in (oi_map or {}).items()}


def _corr(a, b):
    a, b = np.asarray(a, float), np.asarray(b, float)
    return float(np.corrcoef(a, b)[0, 1]) if np.std(a) > 0 and np.std(b) > 0 else 0.0


def oi_baselines(daily, recent_from=None, n=20, win=5):
    """
    MONTHLY: OI path through every completed engulfing month (20 points): 0-100 shape and % change vs the
             previous month's last OI; same for eligible months that FAILED to engulf.
    DAILY:   OI and price around each daily engulfing, days -win..+win, % change vs the day before (day -1).
    Plus the 3 recent completed engulfings whose OI path is closest to the OI baseline (with price paths).
    """
    recent_from = pd.Timestamp(recent_from) if recent_from else None
    grid = np.arange(1, n + 1) / n
    m_win, m_fail, m_ex, d_win, d_fail, d_ex = [], [], [], [], [], []
    for sym, d in daily.items():
        oi = OI_RAW.get(sym)
        if oi is None or len(oi) < 100:
            continue
        d = d.dropna(subset=["Open", "Close"])
        di = pd.DatetimeIndex(d.index).tz_localize(None).normalize()
        oiv = oi.reindex(di).values.astype(float)                 # same-day OI; NaN where NSE data is missing
        c, o = d["Close"].values, d["Open"].values
        # ---- monthly
        p = period_ohlc(d, "monthly")
        keys = period_key(d.index, "monthly")
        pos = pd.Series(np.arange(len(d)), index=keys)
        first, last = pos.groupby(level=0).first(), pos.groupby(level=0).last()
        starts = list(first.index)
        for a, b in zip(starts, starts[1:]):
            pO, pC, O, C = o[first[a]], c[last[a]], o[first[b]], c[last[b]]
            if not (pC < pO and O <= pC):
                continue
            i0, i1 = first[b], last[b]
            base_oi = oiv[first[b] - 1] if first[b] >= 1 else np.nan
            seg_oi, seg_px = oiv[i0:i1 + 1], c[i0:i1 + 1]
            ok = np.isfinite(seg_oi)
            if not np.isfinite(base_oi) or base_oi <= 0 or ok.mean() < 0.85 or len(seg_oi) < 15:
                continue
            f = bar_fractions(d.index[i0:i1 + 1], "monthly", b)
            oi_pct = np.interp(grid, f[ok], seg_oi[ok] / base_oi * 100 - 100)
            px_pct = np.interp(grid, f, seg_px / pC * 100 - 100)
            rec = (oi_pct, scale100(np.interp(grid, f[ok], seg_oi[ok])), px_pct)
            if C >= pO:
                m_win.append(rec)
                if recent_from is None or b >= recent_from:
                    m_ex.append({"symbol": sym, "month": str(b.date()), "oi_pct": oi_pct, "px_pct": px_pct,
                                 "oi_shape": rec[1], "price_shape": scale100(np.interp(grid, f, seg_px)),
                                 "dates": [str(x.date()) for x in di[i0:i1 + 1]],
                                 "oi_raw": seg_oi, "close_raw": seg_px})
            else:
                m_fail.append(rec)
        # ---- daily (event window around the engulfing day)
        for i in range(win + 1, len(d) - win):
            pO, pC, O, C = o[i - 1], c[i - 1], o[i], c[i]
            if not (pC < pO and O <= pC):
                continue
            ref_oi, ref_px = oiv[i - 1], c[i - 1]
            w_oi, w_px = oiv[i - win:i + win + 1], c[i - win:i + win + 1]
            if not np.isfinite(ref_oi) or ref_oi <= 0 or np.isnan(w_oi).any():
                continue
            rec = (w_oi / ref_oi * 100 - 100, w_px / ref_px * 100 - 100)
            if C >= pO:
                d_win.append(rec)
                if recent_from is None or di[i] >= recent_from:
                    d_ex.append({"symbol": sym, "day": str(di[i].date()), "oi_pct": rec[0], "px_pct": rec[1],
                                 "dates": [str(x.date()) for x in di[i - win:i + win + 1]]})
            else:
                d_fail.append(rec)
    r = lambda x: [round(float(v), 2) for v in x]
    med = lambda rows, j: r(np.median(np.array([x[j] for x in rows]), 0)) if rows else None
    out = {"monthly": {"points": n, "completed": len(m_win), "failed": len(m_fail),
                       "oi_pct_mean": r(np.mean([x[0] for x in m_win], 0)) if m_win else None,
                       "failed_oi_pct_mean": r(np.mean([x[0] for x in m_fail], 0)) if m_fail else None,
                       "oi_pct_median": med(m_win, 0), "oi_shape_mean": r(np.mean([x[1] for x in m_win], 0)) if m_win else None,
                       "price_pct_median": med(m_win, 2),
                       "failed_oi_pct_median": med(m_fail, 0), "failed_price_pct_median": med(m_fail, 2)},
           "daily": {"window": list(range(-win, win + 1)), "completed": len(d_win), "failed": len(d_fail),
                     "oi_pct_median": med(d_win, 0), "price_pct_median": med(d_win, 1),
                     "oi_pct_mean": r(np.mean([x[0] for x in d_win], 0)) if d_win else None,
                     "failed_oi_pct_mean": r(np.mean([x[0] for x in d_fail], 0)) if d_fail else None,
                     "failed_oi_pct_median": med(d_fail, 0), "failed_price_pct_median": med(d_fail, 1)}}
    mb, db = out["monthly"]["oi_pct_median"], out["daily"]["oi_pct_median"]
    for ex, bl, key in ((m_ex, mb, "monthly"), (d_ex, db, "daily")):
        if not ex or bl is None:
            continue
        for e in ex:
            e["match"] = _corr(e["oi_pct"], bl)
        best, seen = [], set()
        for e in sorted(ex, key=lambda e: -e["match"]):
            if e["symbol"] in seen:
                continue
            seen.add(e["symbol"])
            best.append({k: (r(np.nan_to_num(v)) if isinstance(v, np.ndarray) else (round(v, 3) if isinstance(v, float) else v))
                         for k, v in e.items()})
            if len(best) == 3:
                break
        out[key]["examples"] = best
    return out

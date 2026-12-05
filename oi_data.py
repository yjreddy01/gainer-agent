"""
Stock-futures open interest from NSE's daily F&O bhavcopy.

For every trading day: total open interest of each stock's futures (all expiries added, so the
monthly rollover does not show up as a fake drop), saved to signals/oi_futures.csv.gz
(columns: date, symbol, oi, fut_close). The file is a cache: each run only downloads days it
does not have yet.

    python oi_data.py --years 5     # backfill (first run takes a while)
    python oi_data.py               # add the latest days
"""

import argparse
import datetime as dt
import io
import os
import time
import zipfile

import pandas as pd
import requests

OUT = "signals/oi_futures.csv.gz"
HDRS = {"User-Agent": "Mozilla/5.0 (Windows NT 10.0; Win64; x64) AppleWebKit/537.36 (KHTML, like Gecko) "
                      "Chrome/124.0 Safari/537.36", "Accept": "*/*", "Referer": "https://www.nseindia.com/"}
NEW_FORMAT_FROM = dt.date(2024, 7, 8)


def session():
    s = requests.Session()
    s.headers.update(HDRS)
    try:
        s.get("https://www.nseindia.com", timeout=15)
    except Exception:
        pass
    return s


def url_for(d):
    if d >= NEW_FORMAT_FROM:
        return f"https://nsearchives.nseindia.com/content/fo/BhavCopy_NSE_FO_0_0_0_{d:%Y%m%d}_F_0000.csv.zip"
    m = d.strftime("%b").upper()
    return f"https://nsearchives.nseindia.com/content/historical/DERIVATIVES/{d:%Y}/{m}/fo{d:%d}{m}{d:%Y}bhav.csv.zip"


def parse(raw, d):
    z = zipfile.ZipFile(io.BytesIO(raw))
    df = pd.read_csv(z.open(z.namelist()[0]))
    df.columns = [c.strip() for c in df.columns]
    if "FinInstrmTp" in df.columns:                                # new (UDiFF) format
        f = df[df["FinInstrmTp"].astype(str).str.strip() == "STF"]
        g = f.groupby(f["TckrSymb"].astype(str).str.strip())
        out = pd.DataFrame({"oi": g["OpnIntrst"].sum(), "fut_close": g["ClsPric"].first()})
    else:                                                           # old format
        f = df[df["INSTRUMENT"].astype(str).str.strip() == "FUTSTK"]
        g = f.groupby(f["SYMBOL"].astype(str).str.strip())
        out = pd.DataFrame({"oi": g["OPEN_INT"].sum(), "fut_close": g["CLOSE"].first()})
    out = out.reset_index().rename(columns={"index": "symbol", "TckrSymb": "symbol", "SYMBOL": "symbol"})
    out.insert(0, "date", d.isoformat())
    return out


def load():
    if os.path.exists(OUT):
        return pd.read_csv(OUT)
    return pd.DataFrame(columns=["date", "symbol", "oi", "fut_close"])


def update(years=5, max_minutes=80):
    have = load()
    done = set(have["date"].astype(str))
    today = dt.datetime.now(dt.timezone(dt.timedelta(hours=5, minutes=30))).date()
    start = today - dt.timedelta(days=int(365.25 * years))
    days = [start + dt.timedelta(days=i) for i in range((today - start).days + 1)]
    days = [d for d in days if d.weekday() < 5 and d.isoformat() not in done]
    s, new, misses, t0 = session(), [], 0, time.time()
    for i, d in enumerate(sorted(days, reverse=True)):          # newest first, so the scan always has recent OI
        if time.time() - t0 > max_minutes * 60:
            print(f"[info] time budget reached after {i} days; the next run continues")
            break
        try:
            r = None
            for attempt in range(3):                              # NSE refuses bursts: back off and retry
                r = s.get(url_for(d), timeout=20)
                if r.status_code in (401, 403, 429, 503):
                    misses += 1
                    time.sleep(3 * (attempt + 1))
                    s = session()
                    continue
                break
            if r is not None and r.status_code == 200 and r.content[:2] == b"PK":
                new.append(parse(r.content, d))
            # 404 = holiday / no file: skip
        except Exception as e:
            print(f"[warn] {d}: {e}")
        if i % 50 == 0:
            print(f"[info] {i}/{len(days)} days checked, {len(new)} downloaded")
        time.sleep(0.35)
    if new:
        allr = pd.concat([have] + new, ignore_index=True).drop_duplicates(["date", "symbol"], keep="last")
        allr = allr.sort_values(["date", "symbol"])
        os.makedirs("signals", exist_ok=True)
        allr.to_csv(OUT, index=False, compression="gzip")
        print(f"[info] OI file: {allr['date'].nunique()} days, {allr['symbol'].nunique()} stocks "
              f"({allr['date'].min()} .. {allr['date'].max()})")
    print(f"[info] downloaded {len(new)} new days; blocked responses {misses}")


def oi_by_symbol():
    """{symbol: Series of total futures OI indexed by date (tz-naive)}"""
    df = load()
    if df.empty:
        return {}
    df["date"] = pd.to_datetime(df["date"])
    return {s: g.set_index("date")["oi"].astype(float).sort_index() for s, g in df.groupby("symbol")}


if __name__ == "__main__":
    ap = argparse.ArgumentParser()
    ap.add_argument("--years", type=float, default=5)
    ap.add_argument("--minutes", type=float, default=80)
    a = ap.parse_args()
    update(a.years, a.minutes)

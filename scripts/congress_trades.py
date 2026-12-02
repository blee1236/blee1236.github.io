"""Congressional stock trades -> data/congress.json (read by congress.html).

Source: Capitol Trades (parsed House and Senate periodic transaction reports), each trade linked
to its official filing. Prices: Yahoo Finance daily closes via yfinance.

Each member is scored on their stock BUYS:
  * copy return  - you buy at the close the trading day after the trade was filed (what a follower
                   can actually get) and hold up to 1 year or until today, minus SPY over the same days.
  * trade return - same, but from the close on the trade date itself (what the member got).
Members need MIN_BUYS scored buys to be ranked.

Env (all optional): NTFY_TOPIC - push new trades by the top-ranked members to this ntfy topic.

    python scripts/congress_trades.py            # update data/congress.json (+ alerts)
    python scripts/congress_trades.py --dry-run  # print the leaderboard, write nothing, send nothing
"""
import datetime as dt
import json
import math
import os
import sys
import time
import urllib.request
from pathlib import Path

import pandas as pd
import yfinance as yf

ROOT = Path(__file__).resolve().parent.parent
OUT = ROOT / "data" / "congress.json"
RAW = ROOT / ".congress_raw.json"          # full trade history, kept in the Actions cache (gitignored)
API = "https://bff.capitoltrades.com/trades"
UA = {"User-Agent": "Mozilla/5.0 (personal congress-trade tracker)", "Accept": "application/json"}

MIN_BUYS = 10            # scored buys needed to be ranked
SHRINK = 15              # rank on sum(excess) / (n + SHRINK): long records beat a few lucky picks
CLIP = 1.5               # cap any single trade's excess return at +/-150% so one moonshot can't carry a member
HOLD_DAYS = 365          # scoring horizon per buy
MIN_AGE_DAYS = 20        # buys copied fewer than this many days ago aren't scored yet
FEED_DAYS = 120          # trades shown in the feed (by filing date)
ALERT_TOP = 10           # alert on new trades by this many top-ranked members
RANGES = {8000: "$1k–15k", 32500: "$15k–50k", 75000: "$50k–100k", 175000: "$100k–250k",
          375000: "$250k–500k", 750000: "$500k–1M", 3000000: "$1M–5M", 15000000: "$5M–25M",
          37500000: "$25M–50M", 50000000: "$50M+"}


def get(url, tries=5):
    for i in range(tries):
        try:
            with urllib.request.urlopen(urllib.request.Request(url, headers=UA), timeout=40) as r:
                return json.load(r)
        except Exception as ex:
            code = getattr(ex, "code", None)
            if i == tries - 1:
                raise
            time.sleep(30 * (i + 1) if code == 429 else 3 * (i + 1))


def slim(t):
    p, iss, a = t.get("politician") or {}, t.get("issuer") or {}, t.get("asset") or {}
    tick = (iss.get("issuerTicker") or a.get("assetTicker") or "")
    if not tick.endswith(":US"):
        return None
    inst = ""
    if a.get("assetType") == "stock-options":
        raw_inst = (a.get("instrument") or "").lower()
        inst = "call" if "call" in raw_inst else "put" if "put" in raw_inst else ""
        if not inst:
            return None
    return {
        "id": t["_txId"], "pid": t["_politicianId"],
        "name": f"{p.get('nickname') or p.get('firstName', '')} {p.get('lastName', '')}".strip(),
        "party": (p.get("party") or "")[:1].upper(), "ch": (t.get("chamber") or p.get("chamber") or "")[:1].upper(),
        "st": (p.get("_stateId") or "").upper(),
        "s": tick[:-3].replace("/", "-").replace(".", "-"), "iss": iss.get("issuerName") or "",
        "sec": iss.get("sector") or "", "type": t.get("txType") or "", "opt": inst,
        "tx": t.get("txDate"), "filed": t.get("filingDate") or (t.get("pubDate") or "")[:10],
        "pub": (t.get("pubDate") or "")[:10], "val": t.get("value") or 0, "own": t.get("owner") or "",
        "url": t.get("filingURL") or "", "gap": t.get("reportingGap"),
    }


def update_raw():
    """Fetch new stock and stock-option trades (newest filings first) until we reach ones we already have."""
    raw = {}
    if RAW.exists():
        try:
            raw = {t["id"]: t for t in json.loads(RAW.read_text())}
        except ValueError:
            raw = {}
    first_run = not raw
    new_ids, fetched = [], 0
    for asset in ("stock", "stock-options"):
        page = 1
        while True:
            d = get(f"{API}?page={page}&pageSize=100&assetType={asset}&sortBy=-pubDate")
            fetched += 1
            pages = d["meta"]["paging"]["totalPages"]
            batch = [s for s in map(slim, d.get("data") or []) if s]
            fresh = [t for t in batch if t["id"] not in raw]
            for t in fresh:
                new_ids.append(t["id"])
            for t in batch:
                raw[t["id"]] = t
            # stop once a whole page is already known (two pages of overlap guards against late inserts)
            if (not first_run and not fresh and page >= 2) or page >= pages:
                break
            page += 1
            time.sleep(0.8)
    RAW.write_text(json.dumps(list(raw.values()), separators=(",", ":")))
    print(f"{len(raw)} stock and option trades on file, {len(new_ids)} new, {fetched} pages fetched")
    return list(raw.values()), (set() if first_run else set(new_ids))


def load_prices(tickers, start):
    """Daily closes for tickers (+SPY). Small batches; one retry pass for whatever came back empty."""
    want = sorted(set(tickers) | {"SPY"})
    cols = {}
    for attempt in range(3):
        missing = [t for t in want if t not in cols]
        if not missing or (attempt and len(missing) < 0.12 * len(want)):  # ~8% are delisted
            break
        if attempt:
            print(f"retrying {len(missing)} tickers with no prices")
            time.sleep(60 * attempt)
        for i in range(0, len(missing), 60):
            chunk = missing[i:i + 60]
            try:
                df = yf.download(chunk, start=start, auto_adjust=True, progress=False, threads=True)["Close"]
                if isinstance(df, pd.Series):
                    df = df.to_frame(chunk[0])
                for c in df.columns:
                    if df[c].notna().sum() > 0:
                        cols[c] = df[c]
            except Exception as ex:
                print("price chunk failed:", str(ex)[:100])
            time.sleep(3)
    px = pd.DataFrame(cols).sort_index()
    px.index = pd.to_datetime(px.index).tz_localize(None)
    return px


def main():
    dry = "--dry-run" in sys.argv
    trades, new_ids = update_raw()
    today = pd.Timestamp(dt.date.today())
    start = (min(pd.Timestamp(t["tx"]) for t in trades if t["tx"]) - pd.Timedelta(days=7)).date().isoformat()
    # prices are only needed for buys (scoring) and for trades in the feed
    feed_cut = (today - pd.Timedelta(days=FEED_DAYS + 5)).date().isoformat()
    want = {t["s"] for t in trades if t["type"] == "buy" or (t["filed"] or "") >= feed_cut}
    px = load_prices(want, start)
    have = px.shape[1]
    print(f"prices for {have} of {len(want) + 1} tickers")
    if "SPY" not in px or px["SPY"].notna().sum() < 200 or have < 0.7 * len(want):
        sys.exit("Not enough price data (Yahoo rate limit?); leaving data/congress.json unchanged.")
    spy = px["SPY"].dropna()

    def close_on_or_before(series, day):
        s = series.loc[:day].dropna()
        return (s.index[-1], float(s.iloc[-1])) if len(s) else (None, None)

    def close_after(series, day):
        s = series.loc[day + pd.Timedelta(days=1):].dropna()
        return (s.index[0], float(s.iloc[0])) if len(s) else (None, None)

    def excess(sym, d0, p0):
        """Stock return minus SPY return from d0 to min(d0 + HOLD_DAYS, last close)."""
        s = px[sym].dropna() if sym in px else None
        if s is None or d0 is None or not p0:
            return None, None
        d1, p1 = close_on_or_before(s, min(d0 + pd.Timedelta(days=HOLD_DAYS), s.index[-1]))
        _, b0 = close_on_or_before(spy, d0)
        _, b1 = close_on_or_before(spy, d1)
        if not (p1 and b0 and b1) or d1 <= d0:
            return None, None
        r = p1 / p0 - 1
        return r, r - (b1 / b0 - 1)

    members, feed = {}, []
    feed_from = today - pd.Timedelta(days=FEED_DAYS)
    for t in trades:
        m = members.setdefault(t["pid"], {"pid": t["pid"], "name": t["name"], "party": t["party"], "ch": t["ch"],
                                          "st": t["st"], "buys": 0, "sells": 0, "scored": [], "tscored": [],
                                          "gaps": [], "last": "", "vol": 0})
        m["last"] = max(m["last"], t["tx"] or "")
        m["vol"] += t["val"]
        if isinstance(t["gap"], (int, float)):
            m["gaps"].append(t["gap"])
        is_buy = t["type"] == "buy"
        sign = -1 if t["opt"] == "put" else 1     # buying puts is a bet against the stock
        m["buys" if is_buy else "sells"] += t["type"] in ("buy", "sell")
        s = px[t["s"]].dropna() if t["s"] in px else None
        ret_since = None
        if s is not None and len(s):
            filed = pd.Timestamp(t["filed"])
            d_copy, p_copy = close_after(s, filed)
            if is_buy and d_copy is not None and (today - d_copy).days >= MIN_AGE_DAYS:
                r, x = excess(t["s"], d_copy, p_copy)
                if x is not None:
                    m["scored"].append((sign * r, max(-CLIP, min(CLIP, sign * x))))
                d_tx, p_tx = close_on_or_before(s, pd.Timestamp(t["tx"]))
                r2, x2 = excess(t["s"], d_tx, p_tx)
                if x2 is not None:
                    m["tscored"].append(max(-CLIP, min(CLIP, sign * x2)))
            if d_copy is not None and p_copy:
                ret_since = float(s.iloc[-1]) / p_copy - 1
        if pd.Timestamp(t["filed"]) >= feed_from and t["type"] in ("buy", "sell"):
            feed.append({k: t[k] for k in ("id", "pid", "s", "iss", "type", "opt", "tx", "filed", "val", "own", "url", "gap")}
                        | {"rng": RANGES.get(t["val"], f"${t['val']:,}"),
                           "ret": None if ret_since is None or math.isnan(ret_since) else round(ret_since, 4)})

    board = []
    for m in members.values():
        n = len(m["scored"])
        row = {k: m[k] for k in ("pid", "name", "party", "ch", "st", "buys", "sells", "last")}
        row["vol"] = m["vol"]
        row["gap"] = round(sorted(m["gaps"])[len(m["gaps"]) // 2]) if m["gaps"] else None
        row["n"] = n
        if n:
            row["copy"] = round(sum(x for _, x in m["scored"]) / n, 4)
            row["score"] = round(sum(x for _, x in m["scored"]) / (n + SHRINK), 4)
            row["hit"] = round(sum(x > 0 for _, x in m["scored"]) / n, 3)
            row["raw"] = round(sum(r for r, _ in m["scored"]) / n, 4)
        if m["tscored"]:
            row["trade"] = round(sum(m["tscored"]) / len(m["tscored"]), 4)
        board.append(row)
    ranked = sorted([b for b in board if b["n"] >= MIN_BUYS], key=lambda b: -b["score"])
    for i, b in enumerate(ranked, 1):
        b["rank"] = i
    others = sorted([b for b in board if b["n"] < MIN_BUYS], key=lambda b: b["last"], reverse=True)
    feed.sort(key=lambda f: (f["filed"], f["tx"]), reverse=True)

    print(f"{len(members)} members, {len(ranked)} ranked (≥{MIN_BUYS} scored buys), {len(feed)} trades in feed")
    for b in ranked[:15]:
        print(f"  {b['rank']:>2} {b['name']:24} {b['party']}-{b['ch']} buys {b['n']:>4}  score {b['score']*100:+5.1f}  copy {b['copy']*100:+6.1f}%  "
              f"trade {b.get('trade', 0)*100:+6.1f}%  hit {b['hit']*100:4.0f}%  gap {b['gap']}d")
    if dry:
        return

    data = {"updated": dt.datetime.now(dt.timezone.utc).isoformat(timespec="seconds"),
            "trades": len(trades), "since": start, "minBuys": MIN_BUYS, "holdDays": HOLD_DAYS,
            "ranked": ranked, "others": others, "feed": feed[:900]}
    OUT.parent.mkdir(exist_ok=True)
    OUT.write_text(json.dumps(data, separators=(",", ":")), encoding="utf-8")
    print(f"wrote {OUT.relative_to(ROOT)} ({OUT.stat().st_size / 1024:.0f} KB)")

    topic = os.environ.get("NTFY_TOPIC", "").strip()
    top = {b["pid"]: b for b in ranked[:ALERT_TOP]}
    hits = [f for f in feed if f["id"] in new_ids and f["pid"] in top]
    if topic and hits:
        for f in hits[:8]:
            b = top[f["pid"]]
            body = {"topic": topic, "title": f"{b['name']} {'bought' if f['type'] == 'buy' else 'sold'} {f['s']}",
                    "message": f"{f['iss']}{' ' + f['opt'] + ' options' if f['opt'] else ''} · {f['rng']} · traded {f['tx']}, filed {f['filed']}\n"
                               f"#{b['rank']} on the leaderboard ({b['copy'] * 100:+.1f}% avg vs SPY copying filings)",
                    "click": "https://blee1236.github.io/congress.html", "tags": ["classical_building"],
                    "priority": 4 if f["type"] == "buy" else 3}
            req = urllib.request.Request("https://ntfy.sh/", data=json.dumps(body).encode(),
                                         headers={"Content-Type": "application/json"})
            try:
                urllib.request.urlopen(req, timeout=20).read()
            except Exception as ex:
                print("ntfy failed:", ex)
        print(f"sent {min(len(hits), 8)} alerts")


if __name__ == "__main__":
    main()

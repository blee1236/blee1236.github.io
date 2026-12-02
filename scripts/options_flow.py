"""Scan options chains for large and unusual activity -> data/options_flow.json.

Runs from .github/workflows/options-flow.yml every 15 minutes during US market hours.
Universe: every S&P 500 stock on movers.html plus the most-traded ETFs.
Source: Yahoo Finance option chains via yfinance (about 15 minutes delayed).

This is a daily-volume screen, not a trade-by-trade tape: for each contract it uses today's
volume, open interest, last price and the current bid/ask. Premium = volume x last x 100.

Spike measures (so cheap or quiet names aren't drowned out by expensive, busy ones):
  * vol / OI      - today's contract volume vs its open interest (new positions)
  * % of stock    - contracts x 100 as a share of the stock's average daily share volume
  * since last    - contracts traded since the previous scan (~30 min)
  * rvol (ticker) - today's option volume vs the ticker's 20-session average, pace-adjusted
                    for time of day (needs 5 sessions of history in data/options_history.json)

    python scripts/options_flow.py            # write data/options_flow.json
    python scripts/options_flow.py --dry-run  # print a summary only
"""
import datetime as dt
import json
import math
import os
import re
import sys
import threading
import time
import urllib.request
from concurrent.futures import ThreadPoolExecutor
from pathlib import Path
from zoneinfo import ZoneInfo

import yfinance as yf

ROOT = Path(__file__).resolve().parent.parent
OUT = ROOT / "data" / "options_flow.json"
HIST = ROOT / "data" / "options_history.json"   # each ticker's daily option volume, for relative volume
STATE = ROOT / ".options_state.json"            # last scan's contract volumes (Actions cache, gitignored)
ALERT_LOG = ROOT / "data" / "options_alerts.json"  # every alert + how the stock did afterwards
HORIZONS = (1, 5, 20)                           # trading days after the alert
ET = ZoneInfo("America/New_York")

MAX_DTE = 45            # only expirations in the next 45 days
MAX_EXPIRIES = 6        # and at most the nearest 6 of them
MIN_PREMIUM = 100_000   # smallest contract-day kept in the file
MAX_ROWS = 700
MAX_SPIKE_ROWS = 400    # extra smaller contracts kept because they're spiking, not because they're big
MIN_SPIKE_PREMIUM = 25_000
BASE_DAYS = 20          # relative volume compares today with the average of the last 20 sessions
MIN_BASE_DAYS = 5       # ...once at least 5 are on file

# Phone alerts (ntfy). Each contract / ticker alerts at most once per session.
ALERT_MIN_PREMIUM = int(os.environ.get("OPT_ALERT_MIN_PREMIUM") or 250_000)
ALERT_MIN_RATIO = float(os.environ.get("OPT_ALERT_MIN_RATIO") or 5)      # volume >= 5x open interest
ALERT_BURST = int(os.environ.get("OPT_ALERT_BURST") or 2000)             # contracts since the last scan
ALERT_RVOL = float(os.environ.get("OPT_ALERT_RVOL") or 3)                # ticker volume vs its 20-day average
MAX_ALERTS = 6
MAX_ITM = 0.40          # drop contracts more than 40% in the money (dividend / stock-replacement trades)
WORKERS = 4
MIN_GAP = 0.1           # at most ~10 Yahoo requests a second across all threads

_lock = threading.Lock()
_next = [0.0]


def throttle():
    with _lock:
        wait = _next[0] - time.monotonic()
        _next[0] = max(_next[0], time.monotonic()) + MIN_GAP
    if wait > 0:
        time.sleep(wait)

ETFS = [
    ("SPY", "SPDR S&P 500 ETF"), ("QQQ", "Invesco QQQ (Nasdaq-100)"), ("IWM", "iShares Russell 2000"),
    ("DIA", "SPDR Dow Jones"), ("SMH", "VanEck Semiconductor"), ("XLF", "Financial Select SPDR"),
    ("XLE", "Energy Select SPDR"), ("XLK", "Technology Select SPDR"), ("XLV", "Health Care Select SPDR"),
    ("KRE", "SPDR Regional Banking"), ("XBI", "SPDR Biotech"), ("ARKK", "ARK Innovation"),
    ("GLD", "SPDR Gold"), ("SLV", "iShares Silver"), ("TLT", "iShares 20+ Yr Treasury"),
    ("HYG", "iShares High Yield Corp Bond"), ("EEM", "iShares MSCI Emerging Markets"),
    ("FXI", "iShares China Large-Cap"), ("USO", "United States Oil Fund"), ("VXX", "iPath VIX Short-Term"),
]


def universe():
    html = (ROOT / "movers.html").read_text(encoding="utf-8")
    m = re.search(r"const UNIVERSE = (\[.*?\]);", html, re.S)
    stocks = [(s, n, sec) for s, n, sec in json.loads(m.group(1))]
    return stocks + [(s, n, "ETF") for s, n in ETFS]


def num(x, default=0.0):
    try:
        x = float(x)
        return default if math.isnan(x) else x
    except (TypeError, ValueError):
        return default


def scan_ticker(item):
    sym, name, sector = item
    ysym = sym.replace(".", "-")
    today = dt.datetime.now(ET).date()
    for attempt in range(3):
        try:
            tk = yf.Ticker(ysym)
            throttle()
            exps = [e for e in tk.options if 0 <= (dt.date.fromisoformat(e) - today).days <= MAX_DTE][:MAX_EXPIRIES]
            out, meta = [], {"spot": None, "chg": None, "adv": 0, "earn": None, "oi": 0}
            for e in exps:
                throttle()
                ch = tk.option_chain(e)
                und = getattr(ch, "underlying", None) or {}
                meta["spot"] = meta["spot"] or num(und.get("regularMarketPrice")) or None
                if meta["chg"] is None:
                    meta["chg"] = und.get("regularMarketChangePercent")
                meta["adv"] = meta["adv"] or num(und.get("averageDailyVolume3Month"))
                ets = und.get("earningsTimestampStart") or und.get("earningsTimestamp")
                if ets and not meta["earn"]:
                    ed = dt.datetime.fromtimestamp(ets, ET).date()
                    if ed >= today:
                        meta["earn"] = ed.isoformat()
                for kind, df in (("C", ch.calls), ("P", ch.puts)):
                    meta["oi"] += int(df.openInterest.fillna(0).sum())
                    for r in df.itertuples(index=False):
                        vol = num(r.volume)
                        if vol <= 0 or r.lastTradeDate is None:
                            continue
                        ltd = r.lastTradeDate.tz_convert(ET) if r.lastTradeDate.tzinfo else r.lastTradeDate.tz_localize("UTC").tz_convert(ET)
                        out.append({
                            "k": kind, "x": e, "K": num(r.strike), "v": int(vol), "oi": int(num(r.openInterest)),
                            "l": num(r.lastPrice), "b": num(r.bid), "a": num(r.ask), "iv": num(r.impliedVolatility),
                            "t": ltd.isoformat(timespec="minutes"), "d": ltd.date().isoformat(),
                        })
            return sym, name, sector, meta, out, None
        except Exception as ex:  # rate limits, empty chains, delisted symbols
            err = f"{type(ex).__name__}: {str(ex)[:80]}"
            time.sleep((15 if "RateLimit" in err else 2) * (attempt + 1))
    return sym, name, sector, {"spot": None}, [], err


def fill_side(last, bid, ask):
    if bid <= 0 or ask <= 0 or ask <= bid:
        return ""
    pos = (last - bid) / (ask - bid)
    return "ask" if pos >= 0.8 else "bid" if pos <= 0.2 else "mid"


def day_elapsed(session):
    """Fraction of the 9:30-4:00 session that has passed (1.0 once the day is over)."""
    now = dt.datetime.now(ET)
    if now.date().isoformat() != session:
        return 1.0
    mins = (now.hour * 60 + now.minute) - (9 * 60 + 30)
    return min(1.0, max(0.08, mins / 390))


def load_json(path, default):
    try:
        return json.loads(path.read_text())
    except (OSError, ValueError):
        return default


def money(n):
    return f"${n/1e6:.1f}M" if n >= 1e6 else f"${n/1e3:.0f}k"


def where(otm):
    if abs(otm) < 0.005:
        return "at the money"
    return f"{otm*100:.0f}% out of the money" if otm > 0 else f"{-otm*100:.0f}% in the money"


def base_fields(r, kind):
    return {"kind": kind, "s": r["s"], "dir": 1 if r["k"] == "C" else -1, "fill": r["f"], "er": r.get("er", 0),
            "x": r["x"], "K": r["K"], "p": r["p"], "ratio": round(r["v"] / max(r["oi"], 1), 1)}


def log_alerts(alerts, sent_keys, spots, session):
    """Append this scan's alerts (all of them, sent or not) to the public track record."""
    log = load_json(ALERT_LOG, {"alerts": []})
    have = {a["id"] for a in log["alerts"]}
    now = dt.datetime.now(ET).strftime("%H:%M")
    added = 0
    for a in alerts:
        aid = f"{session}|{a['key']}"
        if aid in have or not spots.get(a["s"]) or not spots.get("SPY"):
            continue
        log["alerts"].append({"id": aid, "d": session, "t": now, "kind": a["kind"], "s": a["s"], "dir": a["dir"],
                              "fill": a["fill"], "er": a["er"], "x": a["x"], "K": a["K"], "p": round(a["p"]),
                              "ratio": a["ratio"], "title": a["title"], "spot": spots[a["s"]], "spy": spots["SPY"],
                              "sent": a["key"] in sent_keys})
        added += 1
    log["alerts"] = log["alerts"][-5000:]
    return log, added


def update_outcomes(log):
    """Fill in 1/5/20-trading-day stock moves (and vs SPY) for alerts whose horizon has closed."""
    today = dt.datetime.now(ET).date().isoformat()
    pending = [a for a in log["alerts"] if any(f"r{h}" not in a for h in HORIZONS)]
    if not pending:
        return 0
    start = min(a["d"] for a in pending)
    try:
        px = yf.download(sorted({a["s"] for a in pending} | {"SPY"}), start=start, auto_adjust=False,
                         progress=False, threads=True)["Close"]
    except Exception as ex:
        print("outcome prices failed:", ex)
        return 0
    px.index = [d.date().isoformat() for d in px.index]
    days = [d for d in px.index if d < today and not math.isnan(px["SPY"].get(d, float("nan")))]
    filled = 0
    for a in pending:
        after = [d for d in days if d > a["d"]]
        for h in HORIZONS:
            if f"r{h}" in a or len(after) < h or a["s"] not in px:
                continue
            p1, b1 = px[a["s"]].get(after[h - 1]), px["SPY"].get(after[h - 1])
            if p1 is None or b1 is None or math.isnan(p1) or math.isnan(b1):
                continue
            r = float(p1) / a["spot"] - 1
            a[f"r{h}"] = round(r, 4)
            a[f"x{h}"] = round(r - (float(b1) / a["spy"] - 1), 4)
            filled += 1
    return filled


def find_alerts(rows, tickers, prev_seen):
    """Spikes worth a phone alert: new positions, sudden bursts, and tickers far above their normal volume."""
    out = []
    etf = {t["s"] for t in tickers if t["sec"] == "ETF"}
    for r in rows:
        if r["dte"] < 1 or r["otm"] < -0.10:            # skip same-day churn and deep in-the-money trades
            continue
        ratio = r["v"] / max(r["oi"], 1)
        kind = "C" if r["k"] == "C" else "P"
        label = f"{r['s']} ${r['K']:g} {'call' if kind == 'C' else 'put'}s {dt.date.fromisoformat(r['x']):%b} {int(r['x'][8:])}"
        er = " · expires after earnings" if r.get("er") else ""
        fill = {"ask": " · filled near the ask", "bid": " · filled near the bid"}.get(r["f"], "")
        burst_usd = (r.get("d30") or 0) * r["l"] * 100
        if (r.get("d30") or 0) >= ALERT_BURST and burst_usd >= ALERT_MIN_PREMIUM:
            out.append({**base_fields(r, "burst"), "key": f"burst|{r['s']}|{r['k']}|{r['K']:g}|{r['x']}", "score": burst_usd * 2,
                        "title": f"Burst: {label}",
                        "msg": f"+{r['d30']:,} contracts (~{money(burst_usd)}) in the last scan window; "
                               f"{r['v']:,} today vs {r['oi']:,} open{fill}{er}", "prio": 4})
        elif (r["v"] >= 1000 and ratio >= ALERT_MIN_RATIO and r["p"] >= ALERT_MIN_PREMIUM
              and r["dte"] >= 3 and r["s"] not in etf):   # next-day index churn isn't positioning
            out.append({**base_fields(r, "new"), "key": f"new|{r['s']}|{r['k']}|{r['K']:g}|{r['x']}", "score": r["p"] * min(ratio, 20) / 5,
                        "title": f"New position: {label}",
                        "msg": f"{r['v']:,} contracts vs {r['oi']:,} open ({ratio:.0f}x) · {money(r['p'])} premium · "
                               f"{where(r['otm'])}{fill}{er}", "prio": 4 if r["p"] >= 1_000_000 else 3})
    for t in tickers:
        if t.get("rvol") and t["rvol"] >= ALERT_RVOL and t["cv"] + t["pv"] >= 5000 and t["sec"] != "ETF":
            calls = t["cv"] / (t["cv"] + t["pv"])
            lean = 1 if calls >= 0.65 else -1 if calls <= 0.35 else 0
            out.append({"kind": "rvol", "s": t["s"], "dir": lean, "fill": "", "er": 0, "x": None, "K": None,
                        "p": t["cp"] + t["pp"], "ratio": t["rvol"],
                        "key": f"rvol|{t['s']}", "score": (t["cp"] + t["pp"]) * t["rvol"] / 10,
                        "title": f"{t['s']} options volume {t['rvol']:.1f}x normal",
                        "msg": f"{t['cv'] + t['pv']:,} contracts so far vs a {t['avg']:,}/day average · "
                               f"{calls*100:.0f}% calls · {money(t['cp'] + t['pp'])} premium"
                               + (f" · earnings {t['earn']}" if t.get("earn") else ""), "prio": 4})
    best = {}
    for a in sorted((a for a in out if a["key"] not in prev_seen), key=lambda a: -a["score"]):
        best.setdefault(a["key"].split("|")[1], a)      # one alert per ticker per scan
    return list(best.values())


def send_alerts(alerts, topic):
    sent = []
    for a in alerts[:MAX_ALERTS]:
        body = {"topic": topic, "title": a["title"], "message": a["msg"], "priority": a["prio"],
                "tags": ["chart_with_upwards_trend"], "click": "https://blee1236.github.io/options.html"}
        req = urllib.request.Request("https://ntfy.sh/", data=json.dumps(body).encode(),
                                     headers={"Content-Type": "application/json"})
        try:
            urllib.request.urlopen(req, timeout=20).read()
            sent.append(a["key"])
        except Exception as ex:
            print("ntfy failed:", ex)
    if len(alerts) > MAX_ALERTS:
        extra = {"topic": topic, "title": f"+{len(alerts) - MAX_ALERTS} more options spikes",
                 "message": ", ".join(a["title"] for a in alerts[MAX_ALERTS:MAX_ALERTS + 8]),
                 "priority": 2, "click": "https://blee1236.github.io/options.html"}
        try:
            urllib.request.urlopen(urllib.request.Request("https://ntfy.sh/", data=json.dumps(extra).encode(),
                                   headers={"Content-Type": "application/json"}), timeout=20).read()
        except Exception as ex:
            print("ntfy failed:", ex)
    return sent


def main():
    dry = "--dry-run" in sys.argv
    t0 = time.time()
    items = universe()
    with ThreadPoolExecutor(WORKERS) as ex:
        results = list(ex.map(scan_ticker, items))
    failed = [i for i, r in enumerate(results) if r[5]]
    if failed:  # one slower retry pass for anything that hit a rate limit
        print(f"retrying {len(failed)} tickers")
        time.sleep(30)
        for i in failed:
            results[i] = scan_ticker(items[i])

    # Yahoo keeps yesterday's volume on contracts that haven't traded yet today,
    # so only count contracts whose last trade is in the latest session.
    dates = [c["d"] for *_, out, _ in results for c in out]
    if not dates:
        print("No option data returned; leaving the file unchanged.")
        return
    session = max(dates)
    today = dt.date.fromisoformat(session)
    elapsed = day_elapsed(session)

    # Each ticker's daily option volume over past sessions (baseline for relative volume).
    history = load_json(HIST, {})
    past = sorted(d for d in history if d < session)[-BASE_DAYS:]
    # Contract volumes from the previous scan, to measure what traded since then.
    state = load_json(STATE, {})
    prev = state.get("vols", {}) if state.get("session") == session else {}
    prev_at = state.get("at") if prev else None
    new_vols = {}

    rows, tickers, errors = [], [], []
    tot = {"cp": 0.0, "pp": 0.0, "cv": 0, "pv": 0}
    today_hist, spots = {}, {}
    for sym, name, sector, meta, out, err in results:
        if err:
            errors.append(sym)
        spot = meta.get("spot")
        if not spot:
            continue
        spots[sym] = round(spot, 2)
        adv = meta.get("adv") or 0
        earn = meta.get("earn")
        agg = {"cp": 0.0, "pp": 0.0, "cv": 0, "pv": 0, "u": 0, "burst": 0}
        for c in out:
            if c["d"] != session:
                continue
            key = f"{sym}|{c['k']}|{c['K']:g}|{c['x']}"
            if c["v"] >= 20:
                new_vols[key] = c["v"]
            d30 = c["v"] - prev[key] if key in prev else (c["v"] if prev else None)
            prem = c["v"] * c["l"] * 100
            call = c["k"] == "C"
            agg["cp" if call else "pp"] += prem
            agg["cv" if call else "pv"] += c["v"]
            otm = (c["K"] / spot - 1) if call else (1 - c["K"] / spot)
            ratio = c["v"] / max(c["oi"], 1)
            unusual = c["v"] >= 500 and c["v"] > c["oi"]
            agg["u"] += unusual
            if d30:
                agg["burst"] += max(0, d30)
            pct_adv = c["v"] * 100 / adv if adv else 0
            # keep big-money contracts, plus smaller ones that are spiking against their own baseline
            spiking = c["v"] >= 500 and prem >= MIN_SPIKE_PREMIUM and (
                ratio >= 3 or pct_adv >= 0.01 or (d30 or 0) >= 1000)
            if otm < -MAX_ITM or not (prem >= MIN_PREMIUM or spiking):
                continue
            rows.append({
                "s": sym, "k": c["k"], "x": c["x"], "dte": (dt.date.fromisoformat(c["x"]) - today).days,
                "K": c["K"], "p": round(prem), "v": c["v"], "oi": c["oi"], "l": round(c["l"], 2),
                "b": round(c["b"], 2), "a": round(c["a"], 2), "f": fill_side(c["l"], c["b"], c["a"]),
                "iv": round(c["iv"], 3), "otm": round(otm, 4), "t": c["t"][11:16],
                "adv": round(pct_adv, 5), "d30": d30,
                "er": 1 if earn and earn <= c["x"] else 0,
            })
        for k in tot:
            tot[k] += agg[k]
        vol = agg["cv"] + agg["pv"]
        today_hist[sym] = [agg["cv"], agg["pv"]]
        if not vol:
            continue
        base = [sum(history[d].get(sym, [0, 0])) for d in past if sym in history[d]]
        avg = sum(base) / len(base) if len(base) >= MIN_BASE_DAYS else None
        tickers.append({
            "s": sym, "n": name, "sec": sector, "spot": round(spot, 2),
            "chg": round(meta["chg"], 2) if isinstance(meta.get("chg"), (int, float)) else None,
            "cp": round(agg["cp"]), "pp": round(agg["pp"]), "cv": agg["cv"], "pv": agg["pv"], "u": agg["u"],
            "oi": meta.get("oi", 0), "turn": round(vol / max(meta.get("oi", 0), 1), 3),
            "avg": round(avg) if avg else None, "rvol": round(vol / (avg * elapsed), 2) if avg else None,
            "adv": round(vol * 100 / adv, 4) if adv else None,
            "burst": agg["burst"] if prev else None, "earn": earn,
        })

    rows.sort(key=lambda r: -r["p"])
    big = rows[:MAX_ROWS]
    spikes = sorted((r for r in rows[MAX_ROWS:] if r["v"] >= 500),
                    key=lambda r: -(r["v"] / max(r["oi"], 1)))[:MAX_SPIKE_ROWS]
    rows = big + spikes
    used = {r["s"] for r in rows}
    tickers.sort(key=lambda t: -(t["cp"] + t["pp"]))
    tickers = [t for i, t in enumerate(tickers) if i < 80 or t["s"] in used
               or (t["rvol"] or 0) >= 2 or t["turn"] >= 0.5]

    data = {
        "session": session, "elapsed": round(elapsed, 3),
        "scanned": len(items), "errors": len(errors),
        "baseDays": len(past), "prevScan": prev_at,
        "totals": {k: round(v) for k, v in tot.items()},
        "tickers": tickers, "rows": rows,
    }
    print(f"session {session} · {len(items)} tickers ({len(errors)} failed) · {len(rows)} rows "
          f"({len(spikes)} spike-only) · baseline {len(past)} days · prev scan {prev_at or 'none'} · "
          f"calls ${tot['cp']/1e9:.2f}B puts ${tot['pp']/1e9:.2f}B · {time.time()-t0:.0f}s")
    seen = set(state.get("alerted", [])) if state.get("session") == session else set()
    live = dt.datetime.now(ET).date().isoformat() == session and elapsed < 1.0   # only during the trading day
    alerts = find_alerts(rows, tickers, seen)
    if dry:
        print(f"{len(alerts)} alerts would fire" + ("" if live else " (outside market hours, so none would be sent)"))
        for a in alerts[:MAX_ALERTS]:
            print(f"  [{a['title']}] {a['msg']}")
        for r in sorted(rows, key=lambda r: -r["v"] / max(r["oi"], 1))[:12]:
            print(f"  {r['s']:6} {r['x']} {r['K']:>8g}{r['k']}  ${r['p']:>12,}  vol {r['v']:>7,} oi {r['oi']:>7,}  "
                  f"adv {r['adv']*100:.2f}%  d30 {r['d30']}  er {r['er']}")
        return

    now_iso = dt.datetime.now(dt.timezone.utc).isoformat(timespec="seconds")
    topic = os.environ.get("NTFY_TOPIC", "").strip()
    sent = []
    if topic and live and alerts:
        sent = send_alerts(alerts, topic)
        print(f"sent {len(sent)} alerts ({len(alerts)} spikes)")
    if live:
        seen.update(a["key"] for a in alerts)                   # each spike alerts (and is logged) once a day
        log, added = log_alerts(alerts, set(sent), spots, session)
    else:
        log, added = load_json(ALERT_LOG, {"alerts": []}), 0
    filled = update_outcomes(log)
    if added or filled:
        log["updated"] = now_iso
        ALERT_LOG.write_text(json.dumps(log, separators=(",", ":")), encoding="utf-8")
        print(f"alert log: {added} new, {filled} outcomes filled, {len(log['alerts'])} total")
    STATE.write_text(json.dumps({"session": session, "at": now_iso, "vols": new_vols, "alerted": sorted(seen)},
                                separators=(",", ":")))
    history[session] = today_hist
    for d in sorted(history)[:-(BASE_DAYS + 2)]:
        del history[d]

    # Skip the write (and the commit) when nothing but the clock changed, e.g. after the close.
    if OUT.exists():
        old = load_json(OUT, {})
        if {k: old.get(k) for k in ("session", "totals", "rows")} == {k: data[k] for k in ("session", "totals", "rows")}:
            print("No change since the last scan.")
            return
    data["updated"] = now_iso
    OUT.parent.mkdir(exist_ok=True)
    OUT.write_text(json.dumps(data, separators=(",", ":")), encoding="utf-8")
    HIST.write_text(json.dumps(history, separators=(",", ":")), encoding="utf-8")
    print(f"wrote {OUT.relative_to(ROOT)} ({OUT.stat().st_size/1024:.0f} KB) and {HIST.relative_to(ROOT)}")


if __name__ == "__main__":
    main()

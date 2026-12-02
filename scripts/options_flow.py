"""Scan options chains for large and unusual activity -> data/options_flow.json.

Runs from .github/workflows/options-flow.yml every 15 minutes during US market hours.
Universe: every S&P 500 stock on movers.html plus the most-traded ETFs.
Source: Yahoo Finance option chains via yfinance (about 15 minutes delayed).

This is a daily-volume screen, not a trade-by-trade tape: for each contract it uses today's
volume, open interest, last price and the current bid/ask. Premium = volume x last x 100.

    python scripts/options_flow.py            # write data/options_flow.json
    python scripts/options_flow.py --dry-run  # print a summary only
"""
import datetime as dt
import json
import math
import re
import sys
import threading
import time
from concurrent.futures import ThreadPoolExecutor
from pathlib import Path
from zoneinfo import ZoneInfo

import yfinance as yf

ROOT = Path(__file__).resolve().parent.parent
OUT = ROOT / "data" / "options_flow.json"
ET = ZoneInfo("America/New_York")

MAX_DTE = 45            # only expirations in the next 45 days
MAX_EXPIRIES = 6        # and at most the nearest 6 of them
MIN_PREMIUM = 100_000   # smallest contract-day kept in the file
MAX_ROWS = 700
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
            out, spot, chg = [], None, None
            for e in exps:
                throttle()
                ch = tk.option_chain(e)
                und = getattr(ch, "underlying", None) or {}
                spot = spot or num(und.get("regularMarketPrice")) or None
                chg = chg if chg is not None else und.get("regularMarketChangePercent")
                for kind, df in (("C", ch.calls), ("P", ch.puts)):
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
            return sym, name, sector, spot, chg, out, None
        except Exception as ex:  # rate limits, empty chains, delisted symbols
            err = f"{type(ex).__name__}: {str(ex)[:80]}"
            time.sleep((15 if "RateLimit" in err else 2) * (attempt + 1))
    return sym, name, sector, None, None, [], err


def fill_side(last, bid, ask):
    if bid <= 0 or ask <= 0 or ask <= bid:
        return ""
    pos = (last - bid) / (ask - bid)
    return "ask" if pos >= 0.8 else "bid" if pos <= 0.2 else "mid"


def main():
    dry = "--dry-run" in sys.argv
    t0 = time.time()
    items = universe()
    with ThreadPoolExecutor(WORKERS) as ex:
        results = list(ex.map(scan_ticker, items))
    failed = [i for i, r in enumerate(results) if r[6]]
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

    rows, tickers, errors = [], [], []
    tot = {"cp": 0.0, "pp": 0.0, "cv": 0, "pv": 0}
    for sym, name, sector, spot, chg, out, err in results:
        if err:
            errors.append(sym)
        if not spot:
            continue
        agg = {"cp": 0.0, "pp": 0.0, "cv": 0, "pv": 0, "u": 0}
        for c in out:
            if c["d"] != session:
                continue
            prem = c["v"] * c["l"] * 100
            call = c["k"] == "C"
            agg["cp" if call else "pp"] += prem
            agg["cv" if call else "pv"] += c["v"]
            otm = (c["K"] / spot - 1) if call else (1 - c["K"] / spot)
            unusual = c["v"] >= 500 and c["v"] > c["oi"]
            agg["u"] += unusual
            if prem < MIN_PREMIUM or otm < -MAX_ITM:
                continue
            rows.append({
                "s": sym, "k": c["k"], "x": c["x"], "dte": (dt.date.fromisoformat(c["x"]) - today).days,
                "K": c["K"], "p": round(prem), "v": c["v"], "oi": c["oi"], "l": round(c["l"], 2),
                "b": round(c["b"], 2), "a": round(c["a"], 2), "f": fill_side(c["l"], c["b"], c["a"]),
                "iv": round(c["iv"], 3), "otm": round(otm, 4), "t": c["t"][11:16],
            })
        for key in tot:
            tot[key] += agg[key]
        if agg["cp"] + agg["pp"] > 0:
            tickers.append({"s": sym, "n": name, "sec": sector, "spot": round(spot, 2),
                            "chg": round(chg, 2) if isinstance(chg, (int, float)) else None,
                            "cp": round(agg["cp"]), "pp": round(agg["pp"]), "cv": agg["cv"], "pv": agg["pv"], "u": agg["u"]})

    rows.sort(key=lambda r: -r["p"])
    rows = rows[:MAX_ROWS]
    used = {r["s"] for r in rows}
    tickers.sort(key=lambda t: -(t["cp"] + t["pp"]))
    tickers = [t for i, t in enumerate(tickers) if i < 80 or t["s"] in used]

    data = {
        "session": session,
        "scanned": len(items), "errors": len(errors),
        "totals": {k: round(v) for k, v in tot.items()},
        "tickers": tickers, "rows": rows,
    }
    print(f"session {session} · {len(items)} tickers ({len(errors)} failed) · {len(rows)} rows · "
          f"calls ${tot['cp']/1e9:.2f}B puts ${tot['pp']/1e9:.2f}B · {time.time()-t0:.0f}s")
    if dry:
        for r in rows[:12]:
            print(f"  {r['s']:6} {r['x']} {r['K']:>8g}{r['k']}  ${r['p']:>12,}  vol {r['v']:>7,} oi {r['oi']:>7,}  {r['f']}")
        return

    # Skip the write (and the commit) when nothing but the clock changed, e.g. after the close.
    if OUT.exists():
        try:
            old = json.loads(OUT.read_text())
            if {k: old.get(k) for k in ("session", "totals", "rows")} == {k: data[k] for k in ("session", "totals", "rows")}:
                print("No change since the last scan.")
                return
        except ValueError:
            pass
    data["updated"] = dt.datetime.now(dt.timezone.utc).isoformat(timespec="seconds")
    OUT.parent.mkdir(exist_ok=True)
    OUT.write_text(json.dumps(data, separators=(",", ":")), encoding="utf-8")
    print(f"wrote {OUT.relative_to(ROOT)} ({OUT.stat().st_size/1024:.0f} KB)")


if __name__ == "__main__":
    main()

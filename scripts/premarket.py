"""Build data/premarket.json and premarket.html: premarket quotes for Bennett's watchlist.

The weekday morning markets email reads data/premarket.json for its premarket table.

Tickers: data/premarket_watchlist.txt, plus any ticker in the HOLDINGS_CSV secret (ticker only;
dates, costs and share counts are never read past the first column or written anywhere).

Per ticker (Yahoo Finance chart API, the same source as update_portfolio.py):
  * prior close and the prior day's % move (daily bars, last two sessions before today)
  * premarket last price, $ and % change vs prior close, time of last premarket trade,
    premarket volume (1-minute bars with includePrePost, today's pre-market window only)
  * regular-session price once the market is open
One bad ticker never breaks the file: it gets status "error" and the rest still publish.

Run from the repo root:  python scripts/premarket.py
Uses only the standard library (certifi is used if installed).
"""
from __future__ import annotations

import datetime as dt
import html
import json
import os
import ssl
import sys
import time
import urllib.request
from pathlib import Path
from zoneinfo import ZoneInfo

ROOT = Path(__file__).resolve().parent.parent
WATCHLIST = ROOT / "data" / "premarket_watchlist.txt"
OUT_JSON = ROOT / "data" / "premarket.json"
OUT_HTML = ROOT / "premarket.html"
LOCAL_HOLDINGS = ROOT / "holdings.csv"
ET = ZoneInfo("America/New_York")

try:
    import certifi

    CTX = ssl.create_default_context(cafile=certifi.where())
except ImportError:
    CTX = ssl.create_default_context()

UA = "Mozilla/5.0 (Windows NT 10.0; Win64; x64) AppleWebKit/537.36 (KHTML, like Gecko) Chrome/124 Safari/537.36"


# ---------------------------------------------------------------- tickers
def load_tickers() -> list[str]:
    out: list[str] = []

    def add(t: str) -> None:
        t = t.strip().upper()
        if t and t not in out:
            out.append(t)

    for raw in WATCHLIST.read_text().splitlines():
        line = raw.split("#", 1)[0].strip()
        if line:
            add(line)
    # Holdings: first column only. Nothing else from the secret is used.
    text = os.environ.get("HOLDINGS_CSV", "").strip()
    if not text and LOCAL_HOLDINGS.exists():
        text = LOCAL_HOLDINGS.read_text()
    for raw in text.splitlines():
        line = raw.strip()
        if not line or line.startswith("#") or line.lower().startswith("ticker"):
            continue
        add(line.split(",")[0])
    return out


# ---------------------------------------------------------------- Yahoo
def fetch_chart(symbol: str, query: str) -> dict:
    sym = urllib.request.quote(symbol)
    last_err: Exception | None = None
    for host in ("query1", "query2"):
        url = f"https://{host}.finance.yahoo.com/v8/finance/chart/{sym}?{query}"
        for attempt in range(3):
            try:
                req = urllib.request.Request(url, headers={"User-Agent": UA})
                with urllib.request.urlopen(req, timeout=20, context=CTX) as r:
                    data = json.load(r)
                res = (data.get("chart") or {}).get("result")
                if not res:
                    err = (data.get("chart") or {}).get("error") or "empty result"
                    raise RuntimeError(f"Yahoo: {err}")
                return res[0]
            except Exception as e:  # noqa: BLE001
                last_err = e
                time.sleep(1 + 2 * attempt)
    raise RuntimeError(f"{symbol}: {last_err}")


def bars(res: dict) -> list[tuple[int, float | None, float | None]]:
    ts = res.get("timestamp") or []
    q = (res.get("indicators", {}).get("quote") or [{}])[0]
    close = q.get("close") or [None] * len(ts)
    vol = q.get("volume") or [None] * len(ts)
    return list(zip(ts, close, vol))


def et_date(ts: int) -> dt.date:
    return dt.datetime.fromtimestamp(ts, ET).date()


def et_iso(ts: int) -> str:
    return dt.datetime.fromtimestamp(ts, ET).isoformat(timespec="minutes")


def pct(a: float, b: float) -> float:
    return round((a / b - 1) * 100, 2)


# ---------------------------------------------------------------- one ticker
def quote(symbol: str, today: dt.date) -> dict:
    q: dict = {"symbol": symbol, "status": "error"}
    try:
        intra = fetch_chart(symbol, "range=2d&interval=1m&includePrePost=true")
        daily = fetch_chart(symbol, "range=1mo&interval=1d")
    except Exception as e:  # noqa: BLE001
        q["error"] = str(e)[:200]
        return q

    meta = intra.get("meta", {})
    q["name"] = meta.get("longName") or meta.get("shortName") or daily.get("meta", {}).get("shortName")
    q["currency"] = meta.get("currency")

    # Prior close and prior day's move: last two daily closes dated before today.
    # Yahoo stamps daily bars anywhere from ~23:00 ET the evening before to the 9:30 open,
    # so shift 6 hours before taking the date (23:00 -> 05:00 same day; 09:30 -> 15:30).
    # Yahoo often leaves the latest daily bar's close empty until the next session, so fill it
    # from the chart's regularMarketPrice (the official last close before the open), or else
    # from the last regular-session 1-minute bar of that day.
    by_day: dict[dt.date, float | None] = {}
    for t, c, _ in bars(daily):
        d = et_date(t + 6 * 3600)
        if d < today:
            by_day[d] = c
    dmeta = daily.get("meta", {})
    lp, lt = dmeta.get("regularMarketPrice"), dmeta.get("regularMarketTime")
    if lp and lt and et_date(lt) < today:
        by_day[et_date(lt)] = lp
    for d, c in by_day.items():
        if c is None:
            last = [c2 for t2, c2, _ in bars(intra) if c2 is not None and et_date(t2) == d
                    and dt.time(9, 30) <= dt.datetime.fromtimestamp(t2, ET).time() < dt.time(16, 0)]
            by_day[d] = last[-1] if last else None
    closes = sorted((d, c) for d, c in by_day.items() if c is not None)
    if closes:
        q["prev_close_date"] = closes[-1][0].isoformat()
        q["prev_close"] = round(closes[-1][1], 4)
        if len(closes) > 1:
            q["prior_day_change_pct"] = pct(closes[-1][1], closes[-2][1])
    prev = closes[-1][1] if closes else None

    period = meta.get("currentTradingPeriod") or {}
    pre, reg = period.get("pre") or {}, period.get("regular") or {}
    trading_today = bool(reg.get("start")) and et_date(reg["start"]) == today
    if not trading_today:
        q["status"] = "market_closed"
        return q

    pre_bars = [(t, c, v) for t, c, v in bars(intra)
                if c is not None and pre.get("start", 0) <= t < pre.get("end", 0) and et_date(t) == today]
    reg_bars = [(t, c, v) for t, c, v in bars(intra)
                if c is not None and reg["start"] <= t < reg.get("end", 0) and et_date(t) == today]

    if pre_bars:
        t, c, _ = pre_bars[-1]
        q["premarket_price"] = round(c, 4)
        q["premarket_time"] = et_iso(t)
        q["premarket_volume"] = int(sum(v or 0 for _, _, v in pre_bars))
        if prev:
            q["premarket_change"] = round(c - prev, 4)
            q["premarket_change_pct"] = pct(c, prev)
    if reg_bars:
        t, c, _ = reg_bars[-1]
        q["regular_price"] = round(c, 4)
        q["regular_time"] = et_iso(t)
        if prev:
            q["regular_change_pct"] = pct(c, prev)
        q["status"] = "regular"
    elif pre_bars:
        q["status"] = "premarket"
    else:
        q["status"] = "no_premarket_trades"
    return q


# ---------------------------------------------------------------- page
def fmt_pct(x: float | None) -> str:
    if x is None:
        return "—"
    return f"{x:+.2f}%".replace("-", "−")


def fmt_num(x: float | None, sign: bool = False) -> str:
    if x is None:
        return "—"
    s = f"{x:+,.2f}" if sign else f"{x:,.2f}"
    return s.replace("-", "−")


def cls(x: float | None) -> str:
    if x is None or abs(x) < 0.005:
        return "flat"
    return "up" if x > 0 else "down"


STATUS_LABEL = {
    "premarket": "",
    "regular": "market open",
    "no_premarket_trades": "no premarket trades",
    "market_closed": "market closed today",
    "error": "quote unavailable",
}


def render(payload: dict) -> str:
    def key(q: dict) -> tuple:
        v = q.get("premarket_change_pct")
        return (v is None, -(v or 0))

    rows = []
    for q in sorted(payload["quotes"], key=key):
        p = q.get("premarket_change_pct")
        when = q.get("premarket_time", "")[11:16]
        note = STATUS_LABEL.get(q["status"], "")
        if q["status"] == "regular" and q.get("regular_price") is not None:
            note = f"open: {fmt_num(q['regular_price'])} ({fmt_pct(q.get('regular_change_pct'))})"
        rows.append(
            "<tr>"
            f"<th scope=\"row\">{html.escape(q['symbol'])}"
            f"<div class=\"nm\">{html.escape(q.get('name') or '')}</div></th>"
            f"<td>{fmt_num(q.get('premarket_price'))}</td>"
            f"<td class=\"{cls(p)}\">{fmt_num(q.get('premarket_change'), sign=True)}</td>"
            f"<td class=\"{cls(p)}\"><b>{fmt_pct(p)}</b></td>"
            f"<td>{when or '—'}</td>"
            f"<td>{fmt_num(q.get('prev_close'))}</td>"
            f"<td class=\"{cls(q.get('prior_day_change_pct'))}\">{fmt_pct(q.get('prior_day_change_pct'))}</td>"
            f"<td class=\"st\">{html.escape(note)}</td>"
            "</tr>"
        )
    stamp = dt.datetime.fromisoformat(payload["generated_at"]).strftime("%a %b %-d, %Y at %-I:%M %p ET")
    return f"""<!DOCTYPE html>
<html lang="en">
<head>
  <meta charset="UTF-8">
  <meta name="viewport" content="width=device-width, initial-scale=1.0">
  <title>Premarket — Bennett Lee</title>
  <meta name="robots" content="noindex">
  <style>
    :root {{ --columbia: #B9D9EB; --columbia-soft: #E6F1F8; --navy: #1D4F91; --deep: #0C2340; --bg: #F7FAFC;
      --text: #1A2B3C; --muted: #55697D; --up: #0f7a45; --down: #b8232f; }}
    * {{ box-sizing: border-box; margin: 0; padding: 0; }}
    body {{ font-family: -apple-system, BlinkMacSystemFont, "Segoe UI", Roboto, "Helvetica Neue", Arial, sans-serif;
      background: var(--bg); color: var(--text); line-height: 1.5; }}
    a {{ color: var(--navy); }}
    main {{ max-width: 1000px; margin: 0 auto; padding: 2rem 1.2rem 3rem; }}
    h1 {{ color: var(--deep); font-size: 1.8rem; }}
    .stamp {{ color: var(--muted); font-size: 0.9rem; margin: 0.3rem 0 1.2rem; }}
    .tablewrap {{ overflow-x: auto; background: #fff; border-radius: 14px; box-shadow: 0 2px 10px rgba(12,35,64,.07); }}
    table {{ border-collapse: collapse; width: 100%; min-width: 720px; font-size: 0.92rem; font-variant-numeric: tabular-nums; }}
    th, td {{ padding: 0.45rem 0.6rem; text-align: right; white-space: nowrap; border-bottom: 1px solid #E3EBF2; }}
    thead th {{ font-size: 0.72rem; text-transform: uppercase; letter-spacing: 0.05em; color: var(--muted); }}
    thead th:first-child, tbody th {{ text-align: left; }}
    tbody th {{ color: var(--deep); }}
    .nm {{ font-size: 0.75rem; color: var(--muted); font-weight: 400; max-width: 220px; overflow: hidden; text-overflow: ellipsis; }}
    .st {{ color: var(--muted); font-size: 0.82rem; text-align: left; }}
    .up {{ color: var(--up); }} .down {{ color: var(--down); }}
    tbody tr:hover {{ background: var(--columbia-soft); }}
    .notes {{ color: var(--muted); font-size: 0.85rem; margin-top: 1rem; }}
  </style>
</head>
<body>
  <main>
    <h1>Premarket watchlist</h1>
    <p class="stamp">Updated {stamp} · {payload['with_premarket_quote']} of {payload['count']} names have premarket trades ·
      <a href="data/premarket.json">JSON</a></p>
    <div class="tablewrap">
      <table>
        <thead><tr><th>Ticker</th><th>Pre last</th><th>Pre $ chg</th><th>Pre % chg</th><th>As of (ET)</th>
          <th>Prior close</th><th>Prior day</th><th></th></tr></thead>
        <tbody>
{chr(10).join(rows)}
        </tbody>
      </table>
    </div>
    <p class="notes">Changes are vs the prior regular-session close. Prices from Yahoo Finance and may be delayed.
      Not investment advice.</p>
  </main>
</body>
</html>
"""


# ---------------------------------------------------------------- main
def main() -> None:
    tickers = load_tickers()
    now = dt.datetime.now(ET)
    today = now.date()
    quotes = []
    for t in tickers:
        quotes.append(quote(t, today))
        time.sleep(0.25)

    ok = [q for q in quotes if q["status"] != "error"]
    if not ok:
        sys.exit("Every ticker failed; keeping the last published file. Errors: "
                 + "; ".join(q.get("error", "") for q in quotes[:3]))

    payload = {
        "generated_at": now.isoformat(timespec="seconds"),
        "date": today.isoformat(),
        "source": "Yahoo Finance chart API (1-minute bars incl. pre-market); changes vs prior close",
        "count": len(quotes),
        "with_premarket_quote": sum(1 for q in quotes if "premarket_price" in q),
        "quotes": quotes,
    }
    OUT_JSON.write_text(json.dumps(payload, indent=1) + "\n")
    OUT_HTML.write_text(render(payload))
    errs = [q["symbol"] for q in quotes if q["status"] == "error"]
    print(f"Wrote {OUT_JSON.name}: {payload['with_premarket_quote']}/{len(quotes)} with premarket quotes"
          + (f"; errors: {', '.join(errs)}" if errs else ""))


if __name__ == "__main__":
    main()

"""Push alerts for whale bets on Polymarket and Kalshi.

Runs every few minutes from GitHub Actions (.github/workflows/whale-alerts.yml).
It never commits anything: state (what was already alerted) lives in
.whale_state.json, which the workflow carries between runs with actions/cache.

Secrets / variables (all optional, read from the environment):
  NTFY_TOPIC                  ntfy.sh topic to push to (phone app)
  SMTP_USER, SMTP_PASS        Gmail address + app password for an email digest
  ALERT_EMAIL                 where to send the digest (defaults to SMTP_USER)
  SMTP_HOST, SMTP_PORT        default smtp.gmail.com:465
  PM_MIN                      Polymarket minimum bet in USD (default 50000)
  KALSHI_MIN                  Kalshi minimum order in USD (default 25000)
  INCLUDE_SPORTS              "1" to include sports/esports (default: skip)

Run locally:  python scripts/whale_alerts.py --dry-run
Uses only the standard library (certifi is used if installed).
"""
from __future__ import annotations

import calendar
import json
import os
import re
import smtplib
import ssl
import sys
import time
import urllib.error
import urllib.parse
import urllib.request
from collections import defaultdict
from email.message import EmailMessage
from pathlib import Path

try:
    import certifi

    CTX = ssl.create_default_context(cafile=certifi.where())
except ImportError:
    CTX = ssl.create_default_context()

ROOT = Path(__file__).resolve().parent.parent
STATE = ROOT / ".whale_state.json"
UA = "whale-alerts/1.0 (personal site)"
PM = "https://data-api.polymarket.com/v2/trades"
GAMMA = "https://gamma-api.polymarket.com/events?slug="
KALSHI = "https://api.elections.kalshi.com/trade-api/v2"

DRY = "--dry-run" in sys.argv
PM_MIN = float(os.environ.get("PM_MIN") or 50000)
KALSHI_MIN = float(os.environ.get("KALSHI_MIN") or 25000)
INCLUDE_SPORTS = os.environ.get("INCLUDE_SPORTS") == "1"
FIRST_RUN_LOOKBACK = 15 * 60      # seconds to look back when there is no state
MAX_LOOKBACK = 3 * 3600           # never scan further back than this

SPORTS_TAGS = {"sports", "esports", "games"}
SPORTS_RX = re.compile(r"\bvs\.?\s|map \d|game \d|\bo/u\b|spread:|\(bo\d\)|set \d winner", re.I)
CRYPTO_RX = re.compile(r"up or down|\b(btc|eth|sol|xrp|bitcoin|ethereum|solana)\b.*\b(\d{1,2}(:\d\d)?\s?(am|pm)|above|below|price)", re.I)
KALSHI_SKIP_CATEGORIES = {"Sports", "Crypto"}


def log(*a):
    print(*a, file=sys.stderr, flush=True)


def get_json(url: str, retries: int = 4):
    for attempt in range(retries + 1):
        try:
            req = urllib.request.Request(url, headers={"User-Agent": UA, "Accept": "application/json"})
            with urllib.request.urlopen(req, timeout=25, context=CTX) as r:
                return json.load(r)
        except urllib.error.HTTPError as e:
            if e.code in (429, 500, 502, 503, 504) and attempt < retries:
                time.sleep(2 * (attempt + 1))
                continue
            raise
        except urllib.error.URLError:
            if attempt < retries:
                time.sleep(2 * (attempt + 1))
                continue
            raise


def money(v: float) -> str:
    if v >= 1e6:
        return f"${v / 1e6:.2f}M"
    if v >= 1e3:
        return f"${v / 1e3:.0f}k" if v >= 1e5 else f"${v / 1e3:.1f}k"
    return f"${v:,.0f}"


# ------------------------------------------------------------------ state
def load_state() -> dict:
    try:
        return json.loads(STATE.read_text())
    except (OSError, json.JSONDecodeError):
        return {}


def save_state(state: dict) -> None:
    state["seen"] = state.get("seen", [])[-3000:]
    STATE.write_text(json.dumps(state))


# ------------------------------------------------------------------ Polymarket
_tag_cache: dict[str, list[str]] = {}


def pm_tags(slug: str) -> list[str]:
    if slug not in _tag_cache:
        try:
            d = get_json(GAMMA + urllib.parse.quote(slug))
            ev = d[0] if isinstance(d, list) and d else {}
            _tag_cache[slug] = [str(t.get("slug", "")).lower() for t in ev.get("tags") or []]
        except Exception:  # noqa: BLE001
            _tag_cache[slug] = []
    return _tag_cache[slug]


def polymarket(since: int, seen: set[str]) -> list[dict]:
    q = urllib.parse.urlencode({"filter_type": "CASH", "filter_amount": int(PM_MIN), "taker_only": "true", "limit": 500})
    rows = get_json(f"{PM}?{q}").get("data", [])
    out = []
    for t in rows:
        ts = int(t.get("timestamp") or 0)
        k = "pm:" + "|".join(str(t.get(f, "")) for f in ("transaction_hash", "token_id", "side", "size"))
        if ts < since or k in seen:
            continue
        price = float(t.get("price") or 0)
        usd = float(t.get("size") or 0) * price
        title = t.get("title") or ""
        if usd < PM_MIN or price >= 0.97 or price <= 0.03 or CRYPTO_RX.search(title):
            continue
        if not INCLUDE_SPORTS:
            tags = pm_tags(t.get("event_slug") or "")
            if (tags and SPORTS_TAGS & set(tags)) or (not tags and SPORTS_RX.search(title)):
                continue
        who = t.get("name") if t.get("name") and not re.match(r"0x[0-9a-fA-F]{40}", t.get("name")) else t.get("pseudonym")
        out.append(dict(
            key=k, venue="Polymarket", ts=ts, usd=usd,
            title=f"{money(usd)} {'buy' if t.get('side') == 'BUY' else 'sell'}: {t.get('outcome')} @ {round(price * 100)}¢",
            body=f"{title} · {who or (t.get('proxy_wallet') or '')[:10]}",
            url="https://polymarket.com/event/" + urllib.parse.quote(t.get("event_slug") or t.get("slug") or ""),
        ))
    return out


# ------------------------------------------------------------------ Kalshi
# Kalshi's all-markets trade feed runs 10k+ fills a minute (mostly 15-minute
# crypto and parlays), too much to scan every few minutes. Instead we keep a
# watchlist of its most active non-sports, non-crypto markets, rebuilt every
# few hours, and pull each one's recent trades.
WATCH_SIZE = 60
WATCH_MUST = {"Financials", "Economics", "Companies", "Commodities"}
WATCH_REFRESH = 6 * 3600
EVENT_PAGES = 100


def kalshi_watchlist(state: dict) -> list[dict]:
    wl = state.get("kalshi_watch") or {}
    if wl.get("built", 0) > time.time() - WATCH_REFRESH and wl.get("markets"):
        return wl["markets"]
    cands, cursor = [], ""
    for _ in range(EVENT_PAGES):
        q = {"limit": 200, "status": "open", "with_nested_markets": "true"}
        if cursor:
            q["cursor"] = cursor
        d = get_json(f"{KALSHI}/events?{urllib.parse.urlencode(q)}")
        for ev in d.get("events", []):
            cat = ev.get("category") or ""
            if cat in KALSHI_SKIP_CATEGORIES and not (INCLUDE_SPORTS and cat == "Sports"):
                continue
            for m in ev.get("markets") or []:
                px = float(m.get("last_price_dollars") or 0.5)
                dollars = float(m.get("volume_24h_fp") or 0) * max(px, 0.05)
                if dollars <= 0:
                    continue
                cands.append(dict(ticker=m["ticker"], usd24=dollars, category=cat, event=ev.get("title") or "",
                                  pick=m.get("yes_sub_title") or "", series=ev.get("series_ticker") or ""))
        cursor = d.get("cursor") or ""
        if not cursor or not d.get("events"):
            break
        time.sleep(0.25)
    cands.sort(key=lambda c: -c["usd24"])
    picked = cands[:WATCH_SIZE]
    have = {c["ticker"] for c in picked}
    picked += [c for c in cands if c["category"] in WATCH_MUST and c["ticker"] not in have][:15]
    state["kalshi_watch"] = {"built": int(time.time()), "markets": picked}
    log(f"  Kalshi: rebuilt watchlist ({len(picked)} markets from {len(cands)} candidates)")
    return picked


def kalshi(since: int, seen: set[str], state: dict) -> list[dict]:
    out = []
    for w in kalshi_watchlist(state):
        q = {"ticker": w["ticker"], "min_ts": since, "limit": 1000}
        trades = get_json(f"{KALSHI}/markets/trades?{urllib.parse.urlencode(q)}").get("trades", [])
        time.sleep(0.25)
        # Big orders fill as many small trades, so group fills by side and second.
        orders: dict[tuple, dict] = defaultdict(lambda: {"usd": 0.0, "contracts": 0.0, "px": 0.0, "ids": [], "block": False})
        for t in trades:
            side = t.get("taker_outcome_side") or t.get("taker_side") or ""
            px = float((t.get("yes_price_dollars") if side == "yes" else t.get("no_price_dollars")) or 0)
            n = float(t.get("count_fp") or 0)
            o = orders[(side, (t.get("created_time") or "")[:19])]
            o["usd"] += n * px
            o["contracts"] += n
            o["px"] = px
            o["ids"].append(t.get("trade_id") or "")
            o["block"] = o["block"] or bool(t.get("is_block_trade"))
        for (side, sec), o in orders.items():
            if o["usd"] < KALSHI_MIN or o["px"] >= 0.97 or o["px"] <= 0.03:
                continue
            k = "k:" + min(o["ids"])
            if k in seen:
                continue
            label = ("Yes" if side == "yes" else "No") + (f" – {w['pick']}" if w["pick"] else "")
            out.append(dict(
                key=k, venue="Kalshi", ts=calendar.timegm(time.strptime(sec, "%Y-%m-%dT%H:%M:%S")) if sec else int(time.time()),
                usd=o["usd"],
                title=f"{money(o['usd'])} {label} @ {round(o['px'] * 100)}¢" + (" (block)" if o["block"] else ""),
                body=f"{w['event'] or w['ticker']} · {o['contracts']:,.0f} contracts",
                url=f"https://kalshi.com/markets/{(w['series'] or w['ticker'].split('-')[0]).lower()}",
            ))
    return out


# ------------------------------------------------------------------ delivery
def push_ntfy(topic: str, a: dict) -> None:
    body = json.dumps({
        "topic": topic, "title": f"{a['venue']} whale: {a['title']}", "message": a["body"],
        "click": a["url"], "tags": ["whale"], "priority": 5 if a["usd"] >= 4 * (PM_MIN if a["venue"] == "Polymarket" else KALSHI_MIN) else 4,
    }).encode()
    req = urllib.request.Request("https://ntfy.sh/", data=body, headers={"Content-Type": "application/json", "User-Agent": UA})
    urllib.request.urlopen(req, timeout=20, context=CTX).read()


def send_email(alerts: list[dict]) -> None:
    user, pw = os.environ.get("SMTP_USER"), os.environ.get("SMTP_PASS")
    to = os.environ.get("ALERT_EMAIL") or user
    if not (user and pw and to):
        return
    msg = EmailMessage()
    msg["Subject"] = f"Whale alert: {len(alerts)} big bet{'s' if len(alerts) > 1 else ''} ({alerts[0]['title']})"
    msg["From"], msg["To"] = user, to
    lines = [f"[{a['venue']}] {a['title']}\n  {a['body']}\n  {a['url']}" for a in alerts]
    msg.set_content("\n\n".join(lines) + "\n\nSent by the Whale Watch job on blee1236.github.io.")
    host, port = os.environ.get("SMTP_HOST") or "smtp.gmail.com", int(os.environ.get("SMTP_PORT") or 465)
    with smtplib.SMTP_SSL(host, port, context=CTX, timeout=30) as s:
        s.login(user, pw)
        s.send_message(msg)


def main() -> int:
    state = load_state()
    now = int(time.time())
    seen = set(state.get("seen", []))
    since_pm = max(int(state.get("pm_ts") or now - FIRST_RUN_LOOKBACK), now - MAX_LOOKBACK) - 60
    since_k = max(int(state.get("kalshi_ts") or now - FIRST_RUN_LOOKBACK), now - MAX_LOOKBACK) - 60

    alerts, ok = [], {}
    for name, fn, since in (("pm", polymarket, since_pm), ("kalshi", lambda a, b: kalshi(a, b, state), since_k)):
        try:
            found = fn(since, seen)
            alerts += found
            ok[name] = True
            log(f"{name}: {len(found)} new whale bet(s) since {time.strftime('%H:%M:%S', time.gmtime(since))} UTC")
        except Exception as e:  # noqa: BLE001
            ok[name] = False
            log(f"{name}: FAILED {type(e).__name__}: {e}")

    alerts.sort(key=lambda a: -a["usd"])
    topic = os.environ.get("NTFY_TOPIC", "").strip()
    if DRY or not topic:
        for a in alerts:
            print(f"[{a['venue']}] {a['title']} | {a['body']} | {a['url']}")
    if not DRY and alerts:
        if topic:
            if len(alerts) > 8:   # avoid a notification storm: top 7 + a summary
                for a in alerts[:7]:
                    push_ntfy(topic, a)
                rest = alerts[7:]
                push_ntfy(topic, dict(venue="Whale Watch", usd=0, title=f"+{len(rest)} more whale bets",
                                      body=", ".join(f"{x['venue']} {money(x['usd'])}" for x in rest[:10]),
                                      url="https://blee1236.github.io/whales.html"))
            else:
                for a in alerts:
                    push_ntfy(topic, a)
                    time.sleep(0.3)
        try:
            send_email(alerts)
        except Exception as e:  # noqa: BLE001
            log(f"email: FAILED {type(e).__name__}: {e}")

    if DRY:
        state.pop("seen", None)
        save_state(state)   # keep the Kalshi watchlist between dry runs
    else:
        state["seen"] = state.get("seen", []) + [a["key"] for a in alerts]
        if ok.get("pm"):
            state["pm_ts"] = now
        if ok.get("kalshi"):
            state["kalshi_ts"] = now
        save_state(state)
    return 0 if any(ok.values()) else 1


if __name__ == "__main__":
    sys.exit(main())

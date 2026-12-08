"""Pull a stock-screening universe from LSEG Workspace -> data/screener.local.json (never committed).

Runs on your own Mac with LSEG (Refinitiv) Workspace open and signed in. LSEG data is licensed
to you personally, so the output file is gitignored and must not be pushed to the public site.
screener.html picks the file up automatically when the page is served from your own machine
(--serve does that); on the public site the screener simply starts empty.

One-time setup:
    python3 -m venv ~/.venvs/lseg && ~/.venvs/lseg/bin/pip install lseg-data
    In Workspace, search "APPKEY", open the App Key Generator, register an app, copy the key.
    export LSEG_APP_KEY=<key>        # e.g. in ~/.zshrc; never paste it into a repo file

Usage:
    ~/.venvs/lseg/bin/python scripts/lseg_screener.py --serve            # every US-listed stock, then open the page
    ~/.venvs/lseg/bin/python scripts/lseg_screener.py -u site           # only the stocks the site mentions
    ~/.venvs/lseg/bin/python scripts/lseg_screener.py -u spx            # just the S&P 500
    ~/.venvs/lseg/bin/python scripts/lseg_screener.py -u "0#.NDX"       # another chain
    ~/.venvs/lseg/bin/python scripts/lseg_screener.py -u "AAPL.O,MSFT.O,NVDA.O"
    ~/.venvs/lseg/bin/python scripts/lseg_screener.py -u 'SCREEN(U(IN(Equity(active,public,primary))),IN(TR.ExchangeCountryCode,"US"),TR.CompanyMarketCap(Scale=9)>=2,CURN=USD)'
    python3 scripts/lseg_screener.py --demo --serve                      # fake data, no Workspace needed
    ~/.venvs/lseg/bin/python scripts/lseg_screener.py --install-agent    # keep a data server running in the
        # background so blee1236.github.io/screener.html can show your data on this Mac (with a Refresh button)

"us" (the default) is every operating company with a primary listing on a US exchange (~4,800; no OTC,
funds or SPACs), plus every stock the site mentions (S&P 500 list on movers.html, dashboard watchlist,
track-record holdings, research pitches, congress-trade tickers), which adds ADRs, BRK.B and foreign pitches.

Field codes below are LSEG "TR." data items. Each field can list several candidate codes; the script
uses the first that returns data on your entitlement and tells you which fields came back empty.
Test a code with --probe "TR.Foo,TR.Bar"; look up codes in Workspace's Data Item Browser (search "DIB").
"""
import argparse
import datetime as dt
import functools
import http.server
import json
import math
import os
import random
import re
import sys
import threading
import time
import webbrowser
from pathlib import Path

ROOT = Path(__file__).resolve().parent.parent
OUT = ROOT / "data" / "screener.local.json"
CHUNK = 250  # instruments per request; keeps each call well under LSEG's per-request limits

# key, LSEG field code(s), label, display format, multiplier.
# A tuple of codes means "try these in order, use the first that returns data on your entitlement".
# Formats: text | cat (filter by checklist) | tags (list) | usd | bn ($ billions) | pct | x (multiple) | num
# Keys starting with "_" are helpers used for derived columns and are not shown.
FIELDS = [
    ("name",       "TR.CommonName",                         "Name",              "text", None),
    ("sector",     "TR.GICSSector",                         "Sector",            "cat",  None),
    ("industry",   "TR.GICSIndustry",                       "Industry",          "cat",  None),
    ("country",    ("TR.HeadquartersCountry", "TR.HQCountryCode"), "HQ country", "cat",  None),
    ("price",      ("TR.PriceClose(Curn=USD)", "TR.PriceClose"), "Price ($)",    "usd",  None),
    ("mktcap",     "TR.CompanyMarketCap(Curn=USD)",         "Mkt cap",           "bn",   1e-9),
    ("ev",         ("TR.EV(Curn=USD)", "TR.EnterpriseValue(Curn=USD)"), "EV",   "bn",   1e-9),
    ("pe",         ("TR.PE", "TR.PERatio"),                 "P/E (TTM)",         "x",    None),
    ("fwd_pe",     ("TR.PtoEPSMeanEst(Period=FY1)", "TR.PECurrentFY"), "P/E (FY1)", "x", None),
    ("ev_ebitda",  ("TR.EVToEBITDA", "TR.EVtoEBITDA", "TR.EVEBITDA"), "EV/EBITDA", "x",  None),
    ("pb",         ("TR.PriceToBVPerShare", "TR.PricetoBVPerShare"), "P/B",       "x",    None),
    ("div_yld",    "TR.DividendYield",                      "Div yield",         "pct",  None),
    ("roe",        ("TR.ReturnonAvgTotEqtyPctNetIncomeBeforeExtraItems", "TR.ROE"), "ROE", "pct", None),
    ("ret_1m",     "TR.TotalReturn1Mo",                     "1M return",         "pct",  None),
    ("ret_ytd",    "TR.TotalReturnYTD",                     "YTD return",        "pct",  None),
    ("ret_1y",     "TR.TotalReturn52Wk",                    "1Y return",         "pct",  None),
    ("beta",       ("TR.WACCBeta", "TR.BetaFiveYear", "TR.Beta"), "Beta",        "num",  None),
    ("rec",        "TR.RecMean",                            "Rec (1=Buy, 5=Sell)", "num", None),
    # "info" fields aren't table columns: the page shows them in the card you get by clicking a ticker.
    ("desc",       "TR.BusinessSummary",                    "About",             "info", None),
    ("hq_city",    "TR.HeadquartersCity",                   "HQ city",           "info", None),
    ("_target",    "TR.PriceTargetMean(Curn=USD)",          "",                  "",     None),
    ("_rev_fy0",   "TR.Revenue(Period=FY0,Curn=USD)",       "",                  "",     None),
    ("_rev_fy1",   "TR.RevenueMean(Period=FY1,Curn=USD)",   "",                  "",     None),
    # LSEG has no direct FCF-yield or short-%-of-float item on this entitlement, so they're calculated:
    # FCF yield = LTM free cash flow / mkt cap; short % = shares short / free-float shares;
    # days to cover = shares short / 3-month average daily volume. Short interest is US exchange data only.
    ("_fcf",       "TR.FreeCashFlow(Period=LTM,Curn=USD)",  "",                  "",     None),
    ("_si_shares", "TR.ShortInterest",                      "",                  "",     None),
    ("_float",     "TR.FreeFloat",                          "",                  "",     None),
    ("_adv",       "TR.AvgDailyVolume3M",                   "",                  "",     None),
]

# key, label, format, inserted after this key, fn(row) -> value. A derived value only fills a blank,
# so if you later find a direct LSEG field for one of these, add it to FIELDS and it wins.
DERIVED = [
    ("fcf_yld", "FCF yield", "pct", "div_yld",
     lambda r: _ratio_pct(r.get("_fcf"), (r.get("mktcap") or 0) * 1e9)),   # mktcap is already in $bn here
    ("rev_growth", "Rev growth (FY1)", "pct", "roe",
     lambda r: _pct_change(r.get("_rev_fy1"), r.get("_rev_fy0"))),
    ("short_pct", "Short int (% float)", "pct", "rev_growth",
     lambda r: _ratio_pct(r.get("_si_shares"), r.get("_float"))),
    ("days_cover", "Days to cover", "num", "short_pct",
     lambda r: round(r["_si_shares"] / r["_adv"], 1) if isinstance(r.get("_si_shares"), (int, float))
     and isinstance(r.get("_adv"), (int, float)) and r["_adv"] > 0 else None),
    ("upside", "Target upside", "pct", "rec",
     lambda r: _pct_change(r.get("_target"), r.get("price"))),
]

# Every operating company whose primary listing is on a US national exchange (NYSE, Nasdaq tiers, NYSE
# American, Arca, Cboe BZX). OTC/pink sheets are left out. Funds, SPACs and other shells have no GICS
# sector, and are dropped after the screen runs.
US_SCREEN = ('SCREEN(U(IN(Equity(active,public,primary))),'
             'IN(TR.ExchangeMarketIdCode,"XNYS","XNMS","XNCM","XNGS","XASE","ARCX","BATS"))')

# Probe instruments used to check which field codes work on this entitlement.
SAMPLE = ["AAPL.O", "MSFT.O", "JPM.N", "XOM.N", "GME.N", "F.N"]

ETFS = {"SPY", "QQQ", "IWM", "SCHA", "DIA", "VOO", "VTI", "IVV", "XLF", "XLE", "XLK", "SMH", "TLT", "GLD", "HYG", "EEM", "ARKK"}
# Research pitches that don't trade under a plain US ticker.
RIC_OVERRIDES = {"PETR4": "PETR4.SA", "3407": "3407.T"}


def _pct_change(new, old):
    if new is None or old is None or old <= 0:
        return None
    return round((new / old - 1) * 100, 2)


_ABBREV = re.compile(r"(?:\b(?:Inc|Corp|Co|Ltd|Plc|Cos|No|Nos|St|Mr|Ms|Dr|Jr|Sr|vs|etc|approx|Bros|Intl|Ave)"
                     r"|\b[A-Z]|\b(?:U\.S|U\.K|S\.A|N\.A|N\.V|S\.p\.A|L\.P|e\.g|i\.e))\.$")


def first_sentences(text, n=3, max_chars=480):
    """First n sentences of a business summary, without splitting on 'Inc.' or 'U.S.'."""
    if not isinstance(text, str):
        return None
    text = re.sub(r"\s+", " ", text).strip()
    out, start = [], 0
    for m in re.finditer(r"[.!?](?=\s+[A-Z(\"'])", text):
        piece = text[start:m.end()]
        if _ABBREV.search(piece):
            continue
        out.append(piece.strip())
        start = m.end()
        if len(out) == n or len(" ".join(out)) >= max_chars:
            break
    rest = text[start:].strip()
    if rest and len(out) < n and len(" ".join(out)) < max_chars:
        out.append(rest)
    res = " ".join(out)
    while len(out) > 2 and len(res) > max_chars:   # keep at least two sentences
        out.pop()
        res = " ".join(out)
    return res if len(res) <= max_chars + 200 else res[:max_chars].rsplit(" ", 1)[0] + "…"


def _ratio_pct(num, den):
    if not isinstance(num, (int, float)) or not isinstance(den, (int, float)) or den <= 0:
        return None
    return round(num / den * 100, 2)


def clean(v):
    """pandas/numpy cell -> plain JSON value."""
    if v is None:
        return None
    if hasattr(v, "item"):  # numpy scalar
        try:
            v = v.item()
        except (ValueError, AttributeError):
            pass
    if isinstance(v, float):
        return None if math.isnan(v) or math.isinf(v) else round(v, 4)
    if isinstance(v, (int, bool)):
        return v
    s = str(v).strip()
    return None if s in ("", "nan", "NaN", "<NA>", "None", "NaT") else s


def chunks(seq, n):
    for i in range(0, len(seq), n):
        yield seq[i:i + n]


def norm(t):
    """Ticker/RIC root -> comparable form: BRK-B, BRK.B, BRKb -> BRKB."""
    return re.sub(r"[^A-Z0-9]", "", t.upper())


# --------------------------------------------------------------------------- site universe

def site_universe():
    """Every stock the site mentions: {ticker: set of where it appears}."""
    found = {}

    def add(t, where):
        t = t.strip().upper()
        if t and t not in ETFS:
            found.setdefault(t, set()).add(where)

    def page(name):
        p = ROOT / name
        return p.read_text(encoding="utf-8") if p.exists() else ""

    m = re.search(r"const UNIVERSE = (\[.*?\]);", page("movers.html"), re.S)
    for t, *_ in (json.loads(m.group(1)) if m else []):
        add(t, "S&P 500")
    m = re.search(r"const DEFAULT = (\[.*?\]);", page("dashboard.html"), re.S)
    for t in (json.loads(m.group(1)) if m else []):
        add(t, "Watchlist")
    for t in re.findall(r'<th scope="row">([A-Z][A-Z0-9.\-]{0,6})</th>', page("portfolio.html")):
        add(t, "Track record")
    for f in sorted((ROOT / "research").glob("*.pdf")):
        add(f.name.split("_")[0], "Research")
    cj = ROOT / "data" / "congress.json"
    if cj.exists():
        for tr in json.loads(cj.read_text()).get("feed", []):
            if tr.get("s"):
                add(tr["s"], "Congress")
    return found


def map_to_rics(ld, tickers, spx_map):
    """Ticker -> RIC. S&P names come from the index chain; the rest are found by trying exchange suffixes."""
    out, todo = {}, []
    for t in tickers:
        if t in RIC_OVERRIDES:
            out[t] = RIC_OVERRIDES[t]
        elif norm(t) in spx_map:
            out[t] = spx_map[norm(t)]
        else:
            todo.append(t)
    if not todo:
        return out, []

    def root(t):  # share classes are lower-case in RICs: BRK-B -> BRKb
        m = re.match(r"^([A-Z0-9]+)[.\-/]([A-Z])$", t)
        return m.group(1) + m.group(2).lower() if m else t

    suffixes = [".O", ".N", ".A", ".P", ".K", ".PK"]
    cands = [root(t) + s for t in todo for s in suffixes]
    names = {}
    for chunk in chunks(cands, 500):
        try:
            df = get_data(ld, chunk, ["TR.CommonName"])
        except Exception as e:
            if is_lost(e):
                sys.exit(LOST)
            continue
        for ric, name in df.itertuples(index=False, name=None):
            if clean(name):
                names[ric] = name
    missing = []
    for t in todo:
        hit = next((root(t) + s for s in suffixes if root(t) + s in names), None)
        if hit:
            out[t] = hit
        else:
            missing.append(t)
    return out, missing


# --------------------------------------------------------------------------- LSEG

def open_session(ld):
    key = os.environ.get("LSEG_APP_KEY")
    try:
        if key:
            session = ld.session.desktop.Definition(app_key=key).get_session()
            ld.session.set_default(session)
            session.open()
        else:  # falls back to an lseg-data.config.json in the working directory
            session = ld.open_session()
        opened = session.open_state == ld.OpenState.Opened
    except Exception as e:
        opened, why = False, f" ({e})"
    else:
        why = ""
    if not opened:
        sys.exit(f"Couldn't connect to LSEG Workspace{why}.\n"
                 "Make sure Workspace is open AND signed in (its data connection only starts after sign-in),\n"
                 "and that LSEG_APP_KEY is set (echo $LSEG_APP_KEY). Then run this again.")


LOST = ("Lost the connection to LSEG Workspace partway through (was it closed or signed out?).\n"
        "Keep Workspace open and signed in for the whole run, then run this again.")


def is_lost(e):
    s = str(e).lower()
    return "connection refused" in s or "session is not opened" in s


def get_data(ld, universe, fields, tries=3):
    for attempt in range(tries):
        try:
            return ld.get_data(universe=universe, fields=fields)
        except Exception as e:
            if is_lost(e):
                sys.exit(LOST)
            if attempt == tries - 1:
                raise
            time.sleep(2 * (attempt + 1))


def resolve_universe(ld, universe):
    df = get_data(ld, universe, ["TR.CommonName"])
    rics = [] if df is None else [r for r in df["Instrument"].tolist() if isinstance(r, str) and r]
    if not rics and isinstance(universe, str) and universe.startswith("0#"):
        rics = list(ld.discovery.Chain(universe).constituents)
    return list(dict.fromkeys(rics))  # de-dupe, keep order


def pick_codes(ld, verbose=False):
    """For each field, the first candidate code that returns data for the sample names."""
    chosen, dropped = {}, []
    for key, codes, *_ in FIELDS:
        codes = codes if isinstance(codes, tuple) else (codes,)
        for code in codes:
            try:
                df = ld.get_data(universe=SAMPLE, fields=[code])
            except Exception as e:
                if is_lost(e):
                    sys.exit(LOST)
                verbose and print(f"    {code}: {str(e).splitlines()[0][:100]}", file=sys.stderr)
                continue
            vals = [clean(v) for v in df.iloc[:, 1]] if df is not None and df.shape[1] >= 2 else []
            if any(v is not None for v in vals):
                chosen[key] = code
                verbose and print(f"    {code}: OK  e.g. {vals[:3]}")
                break
            verbose and print(f"    {code}: no data", file=sys.stderr)
        else:
            dropped.append(key)
    return chosen, dropped


def fetch_live(universe):
    try:
        import lseg.data as ld
    except ImportError:
        sys.exit("lseg-data isn't installed in this Python. Run the setup at the top of this file, "
                 "then use that venv's python (e.g. ~/.venvs/lseg/bin/python).")
    open_session(ld)
    try:
        print("Checking which field codes work on your entitlement ...")
        chosen, dropped = pick_codes(ld)
        print(f"  {len(chosen)} of {len(FIELDS)} fields OK" + (f"; no data for: {', '.join(dropped)}" if dropped else ""))
        if "name" not in chosen:
            sys.exit("Even TR.CommonName returned nothing. Check your Workspace entitlements.")

        if universe in ("us", "site"):
            us = []
            if universe == "us":
                print("Screening every US-listed operating company ...")
                df = get_data(ld, US_SCREEN, ["TR.GICSSector"])
                us = [r for r, sec in df.itertuples(index=False, name=None) if clean(sec)]
                print(f"  {len(us)} with a GICS sector (funds and shells left out)")
            # Stocks on the site: S&P 500 page, watchlist, track record, research, congress trades.
            # In "us" mode this adds names whose primary listing isn't a US exchange (BRK.B, ADRs, PETR4).
            found = site_universe()
            spx = resolve_universe(ld, "0#.SPX")
            known = {norm(r.split(".")[0]): r for r in us + spx}
            ric_of, missing = map_to_rics(ld, sorted(found), known)
            if missing:
                print(f"  site tickers with no RIC ({len(missing)}): {', '.join(missing[:40])}")
            rics = list(dict.fromkeys(us + list(ric_of.values())))
        else:
            print(f"Resolving universe {universe!r} ...")
            rics = resolve_universe(ld, universe)
        if not rics:
            sys.exit("The universe resolved to zero instruments. Check the chain RIC / SCREEN expression.")
        print(f"  {len(rics)} instruments")

        keys = list(chosen)
        codes = [chosen[k] for k in keys]
        rows = {ric: {"ric": ric} for ric in rics}
        for i, chunk in enumerate(chunks(rics, CHUNK)):
            print(f"  fetching {i * CHUNK + 1}-{i * CHUNK + len(chunk)} of {len(rics)}")
            df = get_data(ld, chunk, codes)
            if df is None or df.shape[1] != len(codes) + 1:
                sys.exit(f"Unexpected response shape {None if df is None else df.shape}; try again.")
            for rec in df.itertuples(index=False, name=None):
                row = rows.get(rec[0])
                if row is None:
                    continue
                for k, val in zip(keys, rec[1:]):
                    if row.get(k) is None:
                        row[k] = clean(val)
        # Exchange-specific RICs carry only that venue's volume: NYSE-family .N/.A/.P -> bare root (UNP)
        # is the consolidated tape; Nasdaq .OQ (what the S&P chain returns) -> .O is consolidated.
        # Days to cover needs the full tape.
        if "_adv" in chosen:
            def consolidated(r):
                root, _, sfx = r.rpartition(".")
                return root if sfx in ("N", "A", "P") else root + ".O" if sfx == "OQ" else r
            cons = {r: consolidated(r) for r in rics}
            by_cons = {}
            for chunk in chunks(sorted(set(cons.values())), CHUNK):
                df = get_data(ld, chunk, [chosen["_adv"]])
                for ric, v in df.itertuples(index=False, name=None):
                    if clean(v) is not None:
                        by_cons[ric] = clean(v)
            for r, c in cons.items():
                if c in by_cons:
                    rows[r]["_adv"] = by_cons[c]
        out = [r for r in rows.values() if not _is_fund(r)]
        return out, [k for k in dropped if not k.startswith("_")], chosen
    finally:
        try:
            ld.close_session()
        except Exception:
            pass


def _is_fund(r):
    name = str(r.get("name") or "")
    return not r.get("sector") and re.search(r"\b(ETF|Fund|Index|Trust)\b", name, re.I) is not None


# --------------------------------------------------------------------------- demo data

def fetch_demo(n=300):
    """Clearly fake rows so the page can be tried without Workspace."""
    rnd = random.Random(7)
    sectors = {
        "Information Technology": ["Software", "Semiconductors", "IT Services"],
        "Health Care": ["Biotechnology", "Health Care Equipment", "Pharmaceuticals"],
        "Financials": ["Banks", "Insurance", "Capital Markets"],
        "Industrials": ["Machinery", "Aerospace & Defense", "Building Products"],
        "Consumer Discretionary": ["Specialty Retail", "Hotels, Restaurants & Leisure"],
        "Consumer Staples": ["Food Products", "Beverages"],
        "Energy": ["Oil, Gas & Consumable Fuels"],
        "Utilities": ["Electric Utilities"],
        "Materials": ["Chemicals", "Metals & Mining"],
        "Real Estate": ["Specialized REITs"],
        "Communication Services": ["Interactive Media & Services", "Entertainment"],
    }
    rows = []
    for i in range(1, n + 1):
        sector = rnd.choice(list(sectors))
        price = round(rnd.lognormvariate(4.3, 0.8), 2)
        eps = price / rnd.uniform(6, 60) if rnd.random() > 0.08 else -rnd.uniform(0.1, 3)
        rows.append({
            "ric": f"DEMO{i:03d}.X", "name": f"Demo Company {i:03d} (fake)",
            "sector": sector, "industry": rnd.choice(sectors[sector]),
            "country": rnd.choices(["United States", "Ireland", "United Kingdom", "Netherlands"], [20, 2, 1, 1])[0],
            "price": price, "mktcap": round(rnd.lognormvariate(3.5, 1.2) * 1e9, 0), "ev": None,
            "pe": round(price / eps, 2), "fwd_pe": round(price / abs(eps) * rnd.uniform(0.7, 1.0), 2),
            "ev_ebitda": round(rnd.uniform(5, 35), 2), "pb": round(rnd.uniform(0.6, 15), 2),
            "div_yld": round(max(0, rnd.gauss(1.6, 1.4)), 2), "roe": round(rnd.gauss(15, 12), 2),
            "ret_1m": round(rnd.gauss(1, 7), 2), "ret_ytd": round(rnd.gauss(12, 25), 2),
            "ret_1y": round(rnd.gauss(14, 28), 2), "beta": round(rnd.uniform(0.4, 1.9), 2),
            "rec": round(rnd.uniform(1.4, 3.6), 2), "_target": round(price * rnd.uniform(0.8, 1.45), 2),
            "_rev_fy0": 1000.0, "_rev_fy1": round(1000 * rnd.uniform(0.94, 1.3), 1),
            "fcf_yld": round(rnd.gauss(3.5, 3), 2), "short_pct": round(rnd.lognormvariate(1, 0.8), 2),
            "days_cover": round(rnd.uniform(0.5, 9), 1),
            "lists": sorted(rnd.sample(["S&P 500", "Watchlist", "Congress", "Track record", "Research"],
                                       rnd.choice([1, 1, 1, 2]))),
        })
        rows[-1]["ev"] = round(rows[-1]["mktcap"] * rnd.uniform(0.9, 1.3), 0)
    return rows, []


# --------------------------------------------------------------------------- output

def build(rows, dropped, universe, source, codes=None):
    codes = codes or {}
    mults = {f[0]: f[4] for f in FIELDS if f[4]}
    helpers = [f[0] for f in FIELDS if f[0].startswith("_")]
    out_rows = []
    for r in rows:
        r = dict(r)
        for k, m in mults.items():
            if isinstance(r.get(k), (int, float)):
                r[k] = round(r[k] * m, 3)
        for key, _, _, _, fn in DERIVED:
            if r.get(key) is None:          # a direct field beats the calculated fallback
                r[key] = fn(r)
        for h in helpers:
            r.pop(h, None)
        if r.get("desc"):
            r["desc"] = first_sentences(r["desc"])
        r["ticker"] = r["ric"].split(".")[0]
        r.pop("lists", None)
        out_rows.append({k: v for k, v in r.items() if v is not None})

    present = {k for r in out_rows for k in r}
    columns = [{"key": "ticker", "label": "Ticker", "fmt": "text"}]
    for key, _, label, fmt, _ in FIELDS:
        if not key.startswith("_") and fmt != "info" and key in present:
            col = {"key": key, "label": label, "fmt": fmt}
            if key in codes:
                col["code"] = codes[key]
            columns.append(col)
    have = {c["key"] for c in columns}
    for key, label, fmt, after, _ in DERIVED:
        if key in present and key not in have:
            idx = next((i for i, c in enumerate(columns) if c["key"] == after), len(columns) - 1)
            columns.insert(idx + 1, {"key": key, "label": label, "fmt": fmt, "code": "calculated"})
            have.add(key)
    columns.sort(key=lambda c: c["key"] == "sector")   # sector goes last
    shown = {c["key"] for c in columns}
    dropped = [k for k in dropped if k not in shown]

    return {
        "generated": dt.datetime.now(dt.timezone.utc).isoformat(timespec="seconds"),
        "source": source,
        "universe": universe if isinstance(universe, str) else ",".join(universe),
        "dropped_fields": dropped,
        "columns": columns,
        "rows": out_rows,
    }


def probe(codes):
    import lseg.data as ld
    open_session(ld)
    try:
        for code in [c.strip() for c in codes.split(";" if ";" in codes else ",") if c.strip()]:
            try:
                df = ld.get_data(universe=SAMPLE, fields=[code])
                print(f"{code}:\n{df.to_string(index=False)}\n")
            except Exception as e:
                print(f"{code}: ERROR {str(e).splitlines()[0][:160]}\n")
    finally:
        ld.close_session()


# The public page (blee1236.github.io/screener.html) may read your data from this Mac's local server.
# Only these origins get CORS access, and the server only listens on 127.0.0.1, so the data never
# leaves this machine: another visitor's browser would be asking *their own* computer, which has nothing.
SITE_ORIGINS = {"https://blee1236.github.io"}
PLIST = Path.home() / "Library" / "LaunchAgents" / "io.github.blee1236.screener.plist"
LOG = Path.home() / "Library" / "Logs" / "lseg-screener.log"

REFRESH = {"running": False, "started": None, "finished": None, "ok": None, "tail": []}
_refresh_lock = threading.Lock()


def _run_refresh():
    """Re-run the pull in a child process; the server keeps serving the old file until it's replaced."""
    import subprocess
    REFRESH.update(running=True, started=dt.datetime.now(dt.timezone.utc).isoformat(timespec="seconds"),
                   finished=None, ok=None, tail=[])
    try:
        proc = subprocess.Popen([sys.executable, "-W", "ignore", str(Path(__file__).resolve())],
                                cwd=str(ROOT), stdout=subprocess.PIPE, stderr=subprocess.STDOUT, text=True)
        for line in proc.stdout:
            line = line.rstrip()
            if line and "FutureWarning" not in line and "infer_objects" not in line:
                REFRESH["tail"] = (REFRESH["tail"] + [line])[-6:]
        REFRESH["ok"] = proc.wait() == 0
    except Exception as e:
        REFRESH.update(ok=False, tail=REFRESH["tail"] + [str(e)])
    finally:
        REFRESH.update(running=False, finished=dt.datetime.now(dt.timezone.utc).isoformat(timespec="seconds"))


class Handler(http.server.SimpleHTTPRequestHandler):
    def __init__(self, *a, **k):
        super().__init__(*a, directory=str(ROOT), **k)

    def log_message(self, *a):
        pass

    def _origin_ok(self):
        o = self.headers.get("Origin")
        return o is None or o in SITE_ORIGINS or o.startswith(("http://127.0.0.1:", "http://localhost:"))

    def _cors(self):
        o = self.headers.get("Origin")
        if o and self._origin_ok():
            self.send_header("Access-Control-Allow-Origin", o)
            self.send_header("Access-Control-Allow-Private-Network", "true")
            self.send_header("Access-Control-Allow-Methods", "GET, POST")
            self.send_header("Vary", "Origin")
        self.send_header("Cache-Control", "no-store")

    def _json(self, code, obj=None, raw=None):
        body = raw if raw is not None else json.dumps(obj).encode()
        self.send_response(code)
        self.send_header("Content-Type", "application/json")
        self.send_header("Content-Length", str(len(body)))
        self._cors()
        self.end_headers()
        self.wfile.write(body)

    def do_OPTIONS(self):
        self.send_response(204 if self._origin_ok() else 403)
        self._cors()
        self.send_header("Access-Control-Allow-Headers", "Content-Type")
        self.end_headers()

    def do_GET(self):
        path = self.path.split("?")[0]
        if path == "/screener.json":
            if not self._origin_ok():
                return self._json(403, {"error": "origin not allowed"})
            if not OUT.exists():
                return self._json(404, {"error": "no data yet: run a refresh"})
            return self._json(200, raw=OUT.read_bytes())
        if path == "/status":
            return self._json(200, {**REFRESH, "has_data": OUT.exists()})
        if self.headers.get("Origin") and not self._origin_ok():
            return self._json(403, {"error": "origin not allowed"})
        return super().do_GET()

    def do_POST(self):
        if self.path.split("?")[0] != "/refresh":
            return self._json(404, {"error": "not found"})
        if not self.headers.get("Origin") or not self._origin_ok():   # only our pages may trigger a pull
            return self._json(403, {"error": "origin not allowed"})
        with _refresh_lock:
            if not REFRESH["running"]:
                threading.Thread(target=_run_refresh, daemon=True).start()
                REFRESH["running"] = True
        return self._json(202, {"started": True})


def serve(port, open_browser=True):
    httpd = http.server.ThreadingHTTPServer(("127.0.0.1", port), Handler)  # localhost only
    url = f"http://127.0.0.1:{port}/screener.html"
    print(f"Serving {url}  (Ctrl-C to stop)", flush=True)
    if open_browser:
        threading.Timer(0.5, webbrowser.open, [url]).start()
    try:
        httpd.serve_forever()
    except KeyboardInterrupt:
        print()


def install_agent(port):
    """Run the data server in the background at login (macOS launchd), so the public page can always reach it."""
    import plistlib
    import subprocess
    py = Path(sys.executable)
    # zsh -i so the server (and the refreshes it starts) see LSEG_APP_KEY from ~/.zshrc
    cmd = f"exec '{py}' '{Path(__file__).resolve()}' --serve-only --no-browser --port {port}"
    PLIST.parent.mkdir(parents=True, exist_ok=True)
    LOG.parent.mkdir(parents=True, exist_ok=True)
    PLIST.write_bytes(plistlib.dumps({
        "Label": PLIST.stem,
        "ProgramArguments": ["/bin/zsh", "-ic", cmd],
        "WorkingDirectory": str(ROOT),
        "RunAtLoad": True,
        "KeepAlive": True,
        "StandardOutPath": str(LOG),
        "StandardErrorPath": str(LOG),
    }))
    uid = os.getuid()
    subprocess.run(["launchctl", "bootout", f"gui/{uid}", str(PLIST)], capture_output=True)
    r = subprocess.run(["launchctl", "bootstrap", f"gui/{uid}", str(PLIST)], capture_output=True, text=True)
    if r.returncode:
        sys.exit(f"launchctl bootstrap failed: {r.stderr.strip()}")
    print(f"Installed {PLIST.name}: the screener data server now runs at login on 127.0.0.1:{port}.\n"
          f"Log: {LOG}\nRemove it with: {py} {Path(__file__).resolve()} --uninstall-agent")


def uninstall_agent():
    import subprocess
    subprocess.run(["launchctl", "bootout", f"gui/{os.getuid()}", str(PLIST)], capture_output=True)
    PLIST.unlink(missing_ok=True)
    print("Removed the background screener data server.")


def main():
    ap = argparse.ArgumentParser(description=__doc__.split("\n")[0])
    ap.add_argument("-u", "--universe", default="us",
                    help="'us' (every US-listed operating company plus every stock on the site), 'site' (only the "
                         "site's stocks), 'spx', a chain RIC (0#.NDX), comma-separated RICs, or a SCREEN(...) expression")
    ap.add_argument("--probe", metavar="CODES", help="test comma-separated TR. field codes on a few big names and exit")
    ap.add_argument("--demo", action="store_true", help="write fake data instead of calling LSEG")
    ap.add_argument("--serve", action="store_true", help="then serve the site on localhost and open the screener")
    ap.add_argument("--serve-only", action="store_true", help="skip the pull, just serve the existing file")
    ap.add_argument("--port", type=int, default=8765)
    ap.add_argument("--no-browser", action="store_true", help="with --serve/--serve-only, don't open a browser tab")
    ap.add_argument("--install-agent", action="store_true",
                    help="run the data server in the background at login, so blee1236.github.io/screener.html can load your data")
    ap.add_argument("--uninstall-agent", action="store_true", help="remove that background server")
    args = ap.parse_args()

    if args.probe:
        return probe(args.probe)
    if args.install_agent:
        return install_agent(args.port)
    if args.uninstall_agent:
        return uninstall_agent()
    if not args.serve_only:
        u = args.universe.strip()
        u = "0#.SPX" if u.lower() == "spx" else u
        universe = u if u in ("us", "site") or u.startswith(("0#", "SCREEN(")) or "," not in u else [x.strip() for x in u.split(",") if x.strip()]
        if args.demo:
            rows, dropped = fetch_demo()
            data = build(rows, dropped, "demo", "Demo data (fake)")
        else:
            rows, dropped, chosen = fetch_live(universe)
            data = build(rows, dropped, universe, "LSEG Workspace", chosen)
            data["universe"] = {"us": f"US-listed stocks", "site": "stocks on the site"}.get(universe, data["universe"])
        OUT.parent.mkdir(exist_ok=True)
        tmp = OUT.with_suffix(".tmp")
        tmp.write_text(json.dumps(data, separators=(",", ":")))
        tmp.replace(OUT)
        print(f"Wrote {len(data['rows'])} rows x {len(data['columns'])} columns -> {OUT.relative_to(ROOT)}")
        if data["dropped_fields"]:
            print(f"No data for: {', '.join(data['dropped_fields'])} (find the right code in Workspace's Data Item Browser, add it to FIELDS)")

    if args.serve or args.serve_only:
        serve(args.port, open_browser=not args.no_browser)


if __name__ == "__main__":
    main()

// Kalshi relay for blee1236.github.io/whales.html  (Cloudflare Worker, free plan)
//
// Kalshi's public trade data can't be read from a web page directly (it rejects
// cross-site browser requests), so this Worker fetches it server-side, groups
// fills into orders, keeps the large ones, and hands them to the page.
// No API key, no storage, no secrets: it only relays public market data.
//
// Deploy: Cloudflare dashboard -> Workers & Pages -> Create -> Worker ->
// paste this file -> Deploy. The page then calls  https://<name>.<you>.workers.dev/trades

const KALSHI = "https://api.elections.kalshi.com/trade-api/v2";
const ALLOWED_ORIGINS = ["https://blee1236.github.io", "http://localhost:8000", "http://127.0.0.1:8000"];
const SKIP_PREFIXES = ["KXBTC", "KXETH", "KXSOL", "KXXRP", "KXDOGE", "KXMVE"]; // 15-min crypto + parlays
const SKIP_CATEGORIES = new Set(["Crypto"]);
const FLOOR_USD = 1000;          // smallest order kept in memory
const SCAN_EVERY_MS = 8000;      // at most one Kalshi scan per 8s, shared by all visitors
const MAX_PAGES = 2;             // 1000 fills per page; keeps each request light
const META_LOOKUPS_PER_SCAN = 8;
const KEEP_HOURS = 6;

// Best-effort memory: lives as long as Cloudflare keeps this Worker instance warm.
const orders = new Map();   // ticker|side|second -> order
const markets = new Map();  // ticker -> {event, pick, category, series}
const events = new Map();   // event_ticker -> event
let lastTs = 0, lastScanAt = 0, scanning = null;

async function kalshi(path) {
  const r = await fetch(KALSHI + path, { headers: { Accept: "application/json", "User-Agent": "whale-watch-relay/1.0" } });
  if (!r.ok) throw new Error(`Kalshi ${r.status}`);
  return r.json();
}

async function marketMeta(ticker) {
  if (markets.has(ticker)) return markets.get(ticker);
  const m = (await kalshi(`/markets/${encodeURIComponent(ticker)}`)).market || {};
  let ev = events.get(m.event_ticker);
  if (!ev && m.event_ticker) {
    ev = (await kalshi(`/events/${encodeURIComponent(m.event_ticker)}`)).event || {};
    events.set(m.event_ticker, ev);
  }
  ev = ev || {};
  const meta = { event: ev.title || m.title || ticker, pick: m.yes_sub_title || "", category: ev.category || "", series: ev.series_ticker || "" };
  markets.set(ticker, meta);
  return meta;
}

async function scan() {
  const now = Math.floor(Date.now() / 1000);
  const since = lastTs ? lastTs - 5 : now - 180;
  let cursor = "", newest = lastTs;
  for (let page = 0; page < MAX_PAGES; page++) {
    const q = new URLSearchParams({ limit: "1000", min_ts: String(since) });
    if (cursor) q.set("cursor", cursor);
    const d = await kalshi(`/markets/trades?${q}`);
    const trades = d.trades || [];
    for (const t of trades) {
      const ticker = t.ticker || "";
      if (SKIP_PREFIXES.some(p => ticker.startsWith(p))) continue;
      const side = t.taker_outcome_side || t.taker_side || "";
      const price = Number(side === "yes" ? t.yes_price_dollars : t.no_price_dollars) || 0;
      const n = Number(t.count_fp) || 0;
      const sec = (t.created_time || "").slice(0, 19);
      const ts = Math.floor(Date.parse(sec + "Z") / 1000) || now;
      newest = Math.max(newest, ts);
      const key = `${ticker}|${side}|${sec}`;
      let o = orders.get(key);
      if (!o) { o = { key, ticker, side, price, contracts: 0, usd: 0, ts, block: false, ids: new Set() }; orders.set(key, o); }
      if (o.ids.has(t.trade_id)) continue;          // overlapping scans
      o.ids.add(t.trade_id);
      o.contracts += n; o.usd += n * price; o.price = price;
      o.block = o.block || !!t.is_block_trade;
    }
    cursor = d.cursor || "";
    if (!cursor || !trades.length) break;
  }
  lastTs = newest || now;

  // prune small/old orders, then label the big ones
  const cutoff = now - KEEP_HOURS * 3600;
  let lookups = 0;
  for (const [k, o] of orders) {
    if (o.ts < cutoff || (o.usd < FLOOR_USD && o.ts < now - 120)) { orders.delete(k); continue; }
    if (o.usd >= FLOOR_USD && !o.meta && lookups < META_LOOKUPS_PER_SCAN) {
      lookups++;
      try { o.meta = await marketMeta(o.ticker); } catch { /* retry next scan */ }
    }
  }
  if (orders.size > 3000) {
    [...orders.values()].sort((a, b) => a.ts - b.ts).slice(0, orders.size - 3000).forEach(o => orders.delete(o.key));
  }
  lastScanAt = Date.now();
}

export default {
  async fetch(request) {
    const origin = request.headers.get("Origin") || "";
    const headers = {
      "Access-Control-Allow-Origin": ALLOWED_ORIGINS.includes(origin) ? origin : ALLOWED_ORIGINS[0],
      "Access-Control-Allow-Methods": "GET, OPTIONS",
      Vary: "Origin",
      "Cache-Control": "no-store",
      "Content-Type": "application/json",
    };
    if (request.method === "OPTIONS") return new Response(null, { headers });
    const url = new URL(request.url);
    if (url.pathname !== "/trades") {
      return new Response(JSON.stringify({ ok: true, usage: "/trades?min_usd=5000" }), { headers });
    }
    let error = null;
    if (Date.now() - lastScanAt > SCAN_EVERY_MS) {
      scanning = scanning || scan().finally(() => { scanning = null; });
      try { await scanning; } catch (e) { error = String(e.message || e); }
    }
    const min = Math.max(FLOOR_USD, Number(url.searchParams.get("min_usd")) || 5000);
    const data = [...orders.values()]
      .filter(o => o.usd >= min && o.meta && !SKIP_CATEGORIES.has(o.meta.category))
      .sort((a, b) => b.ts - a.ts)
      .slice(0, 300)
      .map(o => ({ key: o.key, ticker: o.ticker, side: o.side, price: o.price, contracts: Math.round(o.contracts),
        usd: Math.round(o.usd), ts: o.ts, block: o.block, ...o.meta }));
    return new Response(JSON.stringify({ updated: lastScanAt, error, data }), { headers });
  },
};

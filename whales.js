// Shared script for whales.html (Polymarket) and kalshi.html (Kalshi).
// Each page sets <body data-venue="Polymarket|Kalshi">.
(() => {
  "use strict";
  const VENUE = document.body.dataset.venue === "Kalshi" ? "Kalshi" : "Polymarket";
  const KALSHI = VENUE === "Kalshi";
  const PM_API = "https://data-api.polymarket.com/v2/trades";
  const GAMMA = "https://gamma-api.polymarket.com/events?slug=";
  const KALSHI_RELAY = "https://kalshi-relay.bennett-lee97.workers.dev";   // Cloudflare Worker (relay/kalshi-worker.js)
  const POLL_MS = 15000, KEEP = 900, KALSHI_HOURS = 6;
  const $ = id => document.getElementById(id);

  // ---------- settings (per-viewer, browser only)
  const store = {
    get(k, d) { try { const v = localStorage.getItem("whales:" + k); return v === null ? d : JSON.parse(v); } catch { return d; } },
    set(k, v) { try { localStorage.setItem("whales:" + k, JSON.stringify(v)); } catch {} },
  };
  const S = Object.assign({ minSize: 10000, kalshiMin: 1000, side: "", kSide: "", hideSports: true, hideCrypto: true, hideSure: true,
    alertMin: 50000, browserNotify: false, pagePush: false, topic: "" }, store.get("settings", {}));
  const save = () => store.set("settings", S);

  // ---------- state
  const trades = new Map();       // key -> trade
  const tags = new Map(Object.entries(store.get("tags", {})));  // Polymarket event_slug -> [tags]
  const pendingTags = new Set();
  const alerted = new Set();
  const fresh = new Set();
  let paused = false, firstLoad = true, lastOk = 0;

  // The relay's memory resets whenever Cloudflare starts a fresh copy, so the
  // page keeps its own record of recent Kalshi orders.
  const kalshiCutoff = () => Date.now() / 1000 - KALSHI_HOURS * 3600;
  if (KALSHI) for (const t of store.get("kalshi", [])) if (t && t.key && t.timestamp > kalshiCutoff()) trades.set(t.key, t);
  const saveKalshi = () => store.set("kalshi", [...trades.values()].filter(t => t.timestamp > kalshiCutoff())
    .sort((a, b) => b.timestamp - a.timestamp).slice(0, 400));

  const key = t => t.key || [t.transaction_hash, t.token_id, t.side, t.size, t.proxy_wallet].join("|");
  const usd = t => t.usd ?? Number(t.size) * Number(t.price);
  const fmt$ = v => v >= 1e6 ? "$" + (v / 1e6).toFixed(2) + "M" : v >= 1e3 ? "$" + (v / 1e3).toFixed(v >= 1e5 ? 0 : 1) + "k" : "$" + Math.round(v);
  const esc = s => String(s ?? "").replace(/[&<>"']/g, c => ({ "&": "&amp;", "<": "&lt;", ">": "&gt;", '"': "&quot;", "'": "&#39;" }[c]));
  const ago = ts => { const s = Math.max(0, Date.now() / 1000 - ts); return s < 60 ? Math.floor(s) + "s ago" : s < 3600 ? Math.floor(s / 60) + "m ago" : s < 86400 ? Math.floor(s / 3600) + "h ago" : Math.floor(s / 86400) + "d ago"; };
  const etTime = ts => new Date(ts * 1000).toLocaleString("en-US", { timeZone: "America/New_York", month: "short", day: "numeric", hour: "numeric", minute: "2-digit", second: "2-digit" }) + " ET";
  const marketUrl = t => t.url || "https://polymarket.com/event/" + encodeURIComponent(t.event_slug || t.slug || "");
  const walletUrl = w => "https://polymarket.com/profile/" + encodeURIComponent(w);
  const traderName = t => t.name && !/^0x[0-9a-f]{40}/i.test(t.name) ? t.name : t.pseudonym || (t.proxy_wallet || "").slice(0, 8) + "…";

  const SPORTS_TAGS = new Set(["sports", "esports", "games"]);
  const SPORTS_RX = /\bvs\.?\s|map \d|game \d|\bo\/u\b|spread:|\(bo\d\)|set \d winner|total (goals|points|kills|maps)/i;
  const SHORT_RX = /up or down|\b15 ?min\b|\b(btc|eth|sol|xrp|bitcoin|ethereum|solana)\b.*\b(\d{1,2}(:\d\d)?\s?(am|pm)|above|below|price)/i;
  const isSports = t => {
    if (KALSHI) return t.category === "Sports";
    const tg = tags.get(t.event_slug);
    return tg ? tg.some(x => SPORTS_TAGS.has(x)) : SPORTS_RX.test(t.title || "");
  };
  const isShort = t => SHORT_RX.test(t.title || "");
  const isSure = t => Number(t.price) >= 0.97 || Number(t.price) <= 0.03;
  const minSize = () => KALSHI ? S.kalshiMin : S.minSize;
  const sideOk = t => KALSHI ? (!S.kSide || t.outcome === S.kSide) : (!S.side || t.side === S.side);

  const pass = t => usd(t) >= minSize() && sideOk(t) &&
    !(S.hideSports && isSports(t)) && !(S.hideCrypto && isShort(t)) && !(S.hideSure && isSure(t));

  // ---------- data
  async function fetchPolymarket() {
    const amt = Math.min(S.minSize, 5000);   // wider net so changing the filter is instant
    const r = await fetch(`${PM_API}?filter_type=CASH&filter_amount=${amt}&taker_only=true&limit=500`, { cache: "no-store" });
    if (!r.ok) throw new Error("HTTP " + r.status);
    return ((await r.json()).data || []).map(t => Object.assign(t, { venue: "Polymarket" }));
  }

  async function fetchKalshi() {
    const r = await fetch(`${KALSHI_RELAY}/trades?min_usd=${Math.min(S.kalshiMin, 1000)}`, { cache: "no-store" });
    if (!r.ok) throw new Error("HTTP " + r.status);
    return ((await r.json()).data || []).map(o => ({
      venue: "Kalshi", key: "k:" + o.key, title: o.event || o.ticker, pick: o.pick || "",
      outcome: o.side === "yes" ? "Yes" : "No", side: "BUY", price: o.price, size: o.contracts, usd: o.usd,
      timestamp: o.ts, slug: o.ticker, category: o.category, block: o.block,
      url: "https://kalshi.com/markets/" + encodeURIComponent((o.series || o.ticker.split("-")[0]).toLowerCase()),
    }));
  }

  async function lookupTags() {
    if (KALSHI) return false;
    const slugs = [...new Set([...trades.values()].map(t => t.event_slug).filter(s => s && !tags.has(s) && !pendingTags.has(s)))].slice(0, 12);
    if (!slugs.length) return false;
    slugs.forEach(s => pendingTags.add(s));
    await Promise.all(slugs.map(async s => {
      try {
        const r = await fetch(GAMMA + encodeURIComponent(s));
        const d = r.ok ? await r.json() : [];
        const ev = Array.isArray(d) ? d[0] : null;
        tags.set(s, ev ? (ev.tags || []).map(x => String(x.slug || "").toLowerCase()) : []);
      } catch { /* retry later */ }
      pendingTags.delete(s);
    }));
    store.set("tags", Object.fromEntries([...tags].slice(-800)));
    return true;
  }

  async function tick() {
    if (paused) return;
    try {
      const rows = await (KALSHI ? fetchKalshi() : fetchPolymarket());
      for (const t of rows) {
        const k = key(t), prev = trades.get(k);
        if (!prev && !firstLoad) fresh.add(k);
        if (!prev || (KALSHI && usd(t) >= usd(prev))) trades.set(k, t);   // a Kalshi order can grow as fills land
      }
      if (KALSHI) {
        for (const [k, t] of trades) if (t.timestamp < kalshiCutoff()) trades.delete(k);
        saveKalshi();
      } else if (trades.size > KEEP) {
        [...trades.entries()].sort((a, b) => a[1].timestamp - b[1].timestamp).slice(0, trades.size - KEEP).forEach(([k]) => trades.delete(k));
      }
      lastOk = Date.now();
      const all = trades.size, shown = [...trades.values()].filter(pass).length;
      setStatus("live", `Live · ${shown}/${all} shown · ${new Date().toLocaleTimeString([], { hour: "numeric", minute: "2-digit", second: "2-digit" })}`);
      render();
      if (await lookupTags()) render();
      if (firstLoad) { for (const k of trades.keys()) alerted.add(k); firstLoad = false; }
      else notifyNew();
    } catch (e) {
      setStatus("err", (KALSHI ? "Kalshi relay" : "Polymarket") + " unreachable, retrying…");
    }
    setTimeout(() => fresh.clear(), 9000);
  }

  function setStatus(kind, text) {
    $("status").className = "pill " + (kind === "live" ? "live" : kind === "err" ? "err" : "");
    $("statusText").textContent = text;
  }

  // ---------- render
  const betLabel = t => KALSHI ? `Buy ${t.outcome}` : `${t.side === "BUY" ? "Buy" : "Sell"} ${t.outcome}`;
  const betClass = t => KALSHI ? (t.outcome === "Yes" ? "buy" : "sell") : (t.side === "BUY" ? "buy" : "sell");

  function render() {
    const list = [...trades.entries()].filter(([, t]) => pass(t)).sort((a, b) => b[1].timestamp - a[1].timestamp);
    const tb = $("rows");
    if (!list.length) {
      const why = KALSHI && trades.size
        ? `${trades.size} Kalshi order${trades.size > 1 ? "s" : ""} so far, all hidden by your filters. Try a lower minimum or untick “Hide sports”.`
        : KALSHI ? "Watching Kalshi… big orders appear here as they trade. This fills in while the page is open."
        : "No trades match these filters yet. Try a lower minimum or untick a filter.";
      tb.innerHTML = `<tr><td colspan="6" class="empty">${why}</td></tr>`;
    } else {
      tb.innerHTML = list.slice(0, 250).map(([k, t]) => {
        const v = usd(t);
        const tier = v >= 250000 ? "250k+" : v >= 100000 ? "100k+" : "";
        const sub = KALSHI ? [t.pick, t.category].filter(Boolean).map(esc).join(" · ") : "";
        const who = KALSHI
          ? `<span class="muted">${Math.round(t.size).toLocaleString()} contracts${t.block ? " · block" : ""}</span>`
          : `<a href="${esc(walletUrl(t.proxy_wallet))}" target="_blank" rel="noopener">${esc(traderName(t))}</a>`;
        return `<tr class="${fresh.has(k) ? "fresh" : ""}">
          <td class="t" title="${esc(etTime(t.timestamp))}">${ago(t.timestamp)}</td>
          <td class="m"><a href="${esc(marketUrl(t))}" target="_blank" rel="noopener">${esc(t.title)}</a>${sub ? `<small>${sub}</small>` : ""}</td>
          <td><span class="bet ${betClass(t)}">${esc(betLabel(t))}</span></td>
          <td class="r num">${Math.round(Number(t.price) * 100)}¢</td>
          <td class="r num"><span class="size">${fmt$(v)}</span>${tier ? `<span class="tier">${tier}</span>` : ""}</td>
          <td class="who hide-sm">${who}</td>
        </tr>`;
      }).join("");
    }
    renderStats(list.map(([, t]) => t));
  }

  function renderStats(list) {
    const total = list.reduce((s, t) => s + usd(t), 0);
    const green = list.filter(t => betClass(t) === "buy").reduce((s, t) => s + usd(t), 0);
    $("kCount").textContent = list.length.toLocaleString();
    $("kSpan").textContent = list.length ? "since " + ago(Math.min(...list.map(t => t.timestamp))) : " ";
    $("kVol").textContent = list.length ? fmt$(total) : "–";
    $("kSplit").textContent = list.length
      ? `${Math.round(green / total * 100)}% ${KALSHI ? "Yes" : "buys"} · ${Math.round((total - green) / total * 100)}% ${KALSHI ? "No" : "sells"}` : " ";
    const max = list.reduce((m, t) => (!m || usd(t) > usd(m) ? t : m), null);
    $("kMax").textContent = max ? fmt$(usd(max)) : "–";
    $("kMaxMkt").textContent = max ? `${betLabel(max)}${max.pick ? " – " + max.pick : ""} · ${max.title}` : " ";

    // money by market
    const byM = new Map();
    for (const t of list) {
      const m = byM.get(t.slug) || { title: t.title + (t.pick ? ": " + t.pick : ""), url: marketUrl(t), g: 0, r: 0, n: 0 };
      betClass(t) === "buy" ? (m.g += usd(t)) : (m.r += usd(t)); m.n++;
      byM.set(t.slug, m);
    }
    const top = [...byM.values()].sort((a, b) => (b.g + b.r) - (a.g + a.r)).slice(0, 8);
    $("kTop").textContent = top[0] ? top[0].title : "–";
    $("kTopV").textContent = top[0] ? `${fmt$(top[0].g + top[0].r)} in ${top[0].n} bet${top[0].n > 1 ? "s" : ""}` : " ";
    const maxM = top[0] ? top[0].g + top[0].r : 1;
    $("flow").innerHTML = top.length ? top.map(m => `<div class="bar">
        <div class="top"><a href="${esc(m.url)}" target="_blank" rel="noopener" title="${esc(m.title)}">${esc(m.title)}</a><span class="num">${fmt$(m.g + m.r)}</span></div>
        <div class="track" style="width:${Math.max(6, (m.g + m.r) / maxM * 100)}%"><i class="b" style="flex:${m.g}"></i><i class="s" style="flex:${m.r}"></i></div>
      </div>`).join("") : `<div class="empty">Waiting for trades…</div>`;

    if (KALSHI) {
      $("kMarkets").textContent = byM.size ? byM.size.toLocaleString() : "–";
      const blocks = list.filter(t => t.block).length;
      $("kBlocks").textContent = blocks ? `${blocks} block trade${blocks > 1 ? "s" : ""}` : " ";
      return;
    }

    // repeat wallets (Polymarket only: Kalshi doesn't publish who traded)
    const byW = new Map();
    for (const t of list) {
      const w = byW.get(t.proxy_wallet) || { name: traderName(t), wallet: t.proxy_wallet, v: 0, n: 0, mk: new Set() };
      w.v += usd(t); w.n++; w.mk.add(t.title); byW.set(t.proxy_wallet, w);
    }
    $("kWallets").textContent = byW.size ? byW.size.toLocaleString() : "–";
    const reps = [...byW.values()].filter(w => w.n > 1).sort((a, b) => b.v - a.v).slice(0, 8);
    $("kRepeat").textContent = reps.length ? `${reps.length} placed 2+ whale bets` : " ";
    const maxW = reps[0] ? reps[0].v : 1;
    $("repeat").innerHTML = reps.length ? reps.map(w => `<div class="bar">
        <div class="top"><a href="${esc(walletUrl(w.wallet))}" target="_blank" rel="noopener" title="${esc([...w.mk].join(" · "))}">${esc(w.name)}</a><span class="num">${fmt$(w.v)} · ${w.n} bets</span></div>
        <div class="track" style="width:${Math.max(6, w.v / maxW * 100)}%"><i class="b" style="flex:1;background:var(--accent)"></i></div>
        <div class="muted" style="font-size:11px;margin-top:3px;overflow:hidden;text-overflow:ellipsis;white-space:nowrap">${esc([...w.mk].slice(0, 3).join(" · "))}</div>
      </div>`).join("") : `<div class="empty">No wallet has placed two whale bets yet.</div>`;
  }

  // ---------- alerts
  const validTopic = s => /^[A-Za-z0-9_-]{1,64}$/.test(s);

  async function ntfy(title, message, click, priority = 4) {
    if (!validTopic(S.topic)) return false;
    try {
      const r = await fetch("https://ntfy.sh/", { method: "POST", headers: { "Content-Type": "application/json" },
        body: JSON.stringify({ topic: S.topic, title, message, click, priority, tags: ["whale"] }) });
      return r.ok;
    } catch { return false; }
  }

  function notifyNew() {
    const hits = [...trades.entries()].filter(([k, t]) => !alerted.has(k) && pass(t) && usd(t) >= S.alertMin);
    for (const k of trades.keys()) alerted.add(k);
    for (const [, t] of hits.slice(0, 5)) {
      const title = `${fmt$(usd(t))} ${betLabel(t).toLowerCase()}${t.pick ? " – " + t.pick : ""} @ ${Math.round(Number(t.price) * 100)}¢`;
      const body = KALSHI ? t.title : `${t.title} · ${traderName(t)}`;
      if (S.browserNotify && "Notification" in window && Notification.permission === "granted") {
        try { const n = new Notification("🐋 " + title, { body, tag: key(t) }); n.onclick = () => window.open(marketUrl(t), "_blank"); } catch {}
      }
      if (S.pagePush) ntfy(`${VENUE} whale: ${title}`, body, marketUrl(t));
    }
  }

  async function loadHistory() {
    const box = $("hist");
    if (!validTopic(S.topic)) { box.innerHTML = `<div class="muted">Save your ntfy topic to see alerts from the 24/7 job here.</div>`; return; }
    const other = KALSHI ? "Polymarket" : "Kalshi";
    try {
      const r = await fetch(`https://ntfy.sh/${encodeURIComponent(S.topic)}/json?poll=1&since=12h`);
      const lines = (await r.text()).split("\n").filter(Boolean).map(l => { try { return JSON.parse(l); } catch { return null; } })
        .filter(m => m && m.event === "message" && !String(m.title || "").startsWith(other))
        .sort((a, b) => b.time - a.time).slice(0, 40);
      box.innerHTML = lines.length ? lines.map(m => `<div><b>${m.click ? `<a href="${esc(m.click)}" target="_blank" rel="noopener">${esc(m.title || "Alert")}</a>` : esc(m.title || "Alert")}</b>
        <span class="muted">${esc(m.message || "")}</span><br><small class="muted">${esc(etTime(m.time))}</small></div>`).join("")
        : `<div class="muted">No ${VENUE} alerts on this topic in the last 12 hours.</div>`;
    } catch { box.innerHTML = `<div class="muted">Couldn't reach ntfy.sh.</div>`; }
  }

  // ---------- controls
  function bind() {
    const sel = (id, k, num) => {
      const el = $(id); if (!el) return;
      el.value = String(S[k]);
      el.addEventListener("change", e => { S[k] = num ? Number(e.target.value) : e.target.value; save(); render(); if (k === "minSize" || k === "kalshiMin") tick(); });
    };
    const chk = (id, k) => {
      const el = $(id); if (!el) return;
      el.checked = !!S[k];
      el.addEventListener("change", e => { S[k] = e.target.checked; save(); render(); });
    };
    sel("minSize", KALSHI ? "kalshiMin" : "minSize", true);
    sel("side", KALSHI ? "kSide" : "side", false);
    sel("alertMin", "alertMin", true);
    chk("hideSports", "hideSports"); chk("hideCrypto", "hideCrypto"); chk("hideSure", "hideSure"); chk("pagePush", "pagePush");
    $("browserNotify").checked = S.browserNotify && "Notification" in window && Notification.permission === "granted";
    $("browserNotify").addEventListener("change", async e => {
      if (e.target.checked) {
        if (!("Notification" in window)) { alert("This browser doesn't support notifications."); e.target.checked = false; return; }
        e.target.checked = (await Notification.requestPermission()) === "granted";
      }
      S.browserNotify = e.target.checked; save();
    });
    $("topic").value = S.topic || "";
    $("saveTopic").addEventListener("click", () => {
      const v = $("topic").value.trim();
      if (v && !validTopic(v)) { alert("Use letters, numbers, - or _ only (max 64)."); return; }
      S.topic = v; save(); loadHistory();
    });
    $("testPush").addEventListener("click", async () => {
      const v = $("topic").value.trim();
      if (!validTopic(v)) { alert("Enter your ntfy topic first."); return; }
      S.topic = v; save();
      const ok = await ntfy("Whale Watch test", "If you see this, phone alerts are working.", location.href, 3);
      $("testPush").textContent = ok ? "Sent ✓" : "Failed";
      setTimeout(() => { $("testPush").textContent = "Send test"; }, 3000);
      loadHistory();
    });
    $("pauseBtn").addEventListener("click", () => {
      paused = !paused;
      $("pauseBtn").setAttribute("aria-pressed", String(paused));
      $("pauseBtn").textContent = paused ? "Resume" : "Pause";
      if (paused) setStatus("", "Paused"); else tick();
    });
    document.addEventListener("visibilitychange", () => { if (!document.hidden && Date.now() - lastOk > POLL_MS) tick(); });
  }

  bind();
  if (KALSHI && trades.size) render();
  tick();
  loadHistory();
  setInterval(tick, POLL_MS);
  setInterval(loadHistory, 60000);
  setInterval(render, 30000);   // keep "x ago" fresh
})();

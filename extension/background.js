// Vyral Companion: asks Vyral for the next approved video that's due, opens the site's upload page, and reports
// back what happened. The page itself (common.js + sites/*.js) puts the video in and fills in the caption.
const DEFAULTS = { address: "http://127.0.0.1:47821", token: "", enabled: false, paused: false, every: 5, label: "" };
const LIMIT_MS = 25 * 60 * 1000; // a post that hasn't finished in 25 minutes is given up on (it waits an hour in Vyral)

async function settings() {
  return { ...DEFAULTS, ...(await chrome.storage.local.get(Object.keys(DEFAULTS))), instance: await instance() };
}

// This install's id: one per Chrome profile, so Vyral sends each profile only the posts of the accounts it's signed into.
async function instance() {
  let { instance: id } = await chrome.storage.local.get("instance");
  if (!id) { id = crypto.randomUUID(); await chrome.storage.local.set({ instance: id }); }
  return id;
}

async function call(cfg, path, init = {}) {
  let r;
  try {
    r = await fetch(cfg.address.replace(/\/$/, "") + path, {
      ...init, headers: { Authorization: "Bearer " + cfg.token, "Content-Type": "application/json", ...(init.headers || {}) } });
  } catch (e) {
    throw new Error(`${e.message} at ${cfg.address}. Is Vyral open, with the bridge on in Settings › Muse & posting on that port?`);
  }
  if (r.status === 401) throw new Error("wrong token. Paste the bridge token from Vyral › Settings › Muse & posting.");
  if (!r.ok) throw new Error(`Vyral said ${r.status}: ${(await r.text()).slice(0, 200)}`);
  return r.json();
}

async function note(text) {
  await chrome.storage.local.set({ last: { text, at: new Date().toISOString() } });
  await log(text);
}

// A running log of what the extension did and what went wrong (no token, no passwords): the popup's "Copy report".
let logging = Promise.resolve();
function log(text, where = "extension") {
  logging = logging.then(async () => {
    const { log: lines = [] } = await chrome.storage.local.get("log");
    lines.push(`${new Date().toISOString()} [${where}] ${String(text).slice(0, 600)}`);
    await chrome.storage.local.set({ log: lines.slice(-300) });
  }).catch(() => {});
  return logging;
}
self.addEventListener("error", (e) => log(`error: ${e.message} (${e.filename}:${e.lineno})`));
self.addEventListener("unhandledrejection", (e) => log(`unhandled: ${e.reason?.message || e.reason}`));

function notify(title, message) {
  chrome.notifications.create({ type: "basic", iconUrl: "icon.png", title, message, priority: 2 });
}

// Tells Vyral the extension is here: its version, whether posting is on, and who each site showed as signed in
// (only what accounts.js shows: signed in or not, and the visible handle or channel name). Vyral answers with the
// version it carries; when that's newer and nothing is posting, the extension reloads to pick up the new files
// Vyral copied into the folder Chrome loads it from.
async function heartbeat() {
  const cfg = await settings();
  if (!cfg.token) return;
  const { status = {} } = await chrome.storage.local.get("status");
  const version = chrome.runtime.getManifest().version;
  let bundled, openPages;
  try {
    ({ bundled_version: bundled, open_pages: openPages } = await call(cfg, "/companion/status", { method: "POST",
      body: JSON.stringify({ version, enabled: !!cfg.enabled && !cfg.paused, paused: !!cfg.paused, every: Number(cfg.every) || 5, seen: status,
        instance: cfg.instance, label: cfg.label }) }));
  } catch { return; } // tick() says when Vyral can't be reached
  if (openPages) openAccounts(); // Vyral just started and opened this profile
  const { job } = await chrome.storage.session.get("job");
  if (bundled && newer(bundled, version) && !job) {
    const { reloadedFor } = await chrome.storage.local.get("reloadedFor");
    if (reloadedFor === bundled) { // reloaded once already and still old: Chrome loads it from another folder
      await note(`Vyral has version ${bundled}: load the extension from the folder shown in Vyral's Settings`);
      return;
    }
    await chrome.storage.local.set({ reloadedFor: bundled });
    await note(`Updating to ${bundled}`);
    chrome.runtime.reload();
  }
}

function newer(a, b) {
  const x = String(a).split(".").map(Number), y = String(b).split(".").map(Number);
  for (let i = 0; i < Math.max(x.length, y.length); i++) if ((x[i] || 0) !== (y[i] || 0)) return (x[i] || 0) > (y[i] || 0);
  return false;
}

async function tick() {
  await sweep();
  await heartbeat();
  const cfg = await settings();
  if (!cfg.enabled || cfg.paused || !cfg.token) return;
  const { job } = await chrome.storage.session.get("job");
  if (job) {
    if (Date.now() - job.started > LIMIT_MS) await finish(job, { posted: false, reason: "It didn't finish within 25 minutes" });
    return; // one post at a time
  }
  let next, why;
  try { ({ job: next, why } = await call(cfg, "/companion/next?instance=" + cfg.instance)); } catch (e) { await note(`Can't reach Vyral: ${e.message}`); return; }
  await start(next, why);
  waitLoop(); // the alarm also restarts the fast loop if Chrome put the worker to sleep
}

let starting = false; // the alarm tick and the wait loop never open the same post twice
async function start(next, why) {
  if (!next) { await note(`Nothing due right now${why ? ": " + why : ""}`); return; }
  if (starting || (await chrome.storage.session.get("job")).job) return;
  starting = true;
  try {
    const tab = await openSiteTab(next.upload_page, { active: true, navigate: true, own: true }); // one tab per site, reused for every post
    await chrome.storage.session.set({ job: { ...next, tab: tab.id, started: Date.now() } });
    await note(`Posting to ${next.destination?.name || next.platform}${next.auto ? " (Auto-post)" : ": fill-in, you press Post"}`);
  } finally { starting = false; }
}

// Long poll: Vyral answers as soon as a video is due (your Approve), so it starts posting within seconds.
// One request at a time; backs off when Vyral can't be reached; stops when posting is turned off.
let waiting = false;
async function waitLoop() {
  if (waiting) return;
  waiting = true;
  let backoff = 2000;
  try {
    for (;;) {
      const cfg = await settings();
      if (!cfg.enabled || cfg.paused || !cfg.token) return;
      if ((await chrome.storage.session.get("job")).job) { await new Promise((r) => setTimeout(r, 5000)); continue; } // one post at a time
      try {
        const { job: next, why } = await call(cfg, "/companion/wait?timeout=25&instance=" + cfg.instance);
        backoff = 2000;
        if (next) await start(next, why);
      } catch (e) {
        await note(`Can't reach Vyral: ${e.message}`);
        await new Promise((r) => setTimeout(r, backoff));
        backoff = Math.min(backoff * 2, 60000);
      }
    }
  } finally { waiting = false; }
}

async function finish(job, result) {
  const cfg = await settings();
  await chrome.storage.session.remove("job");
  // Done with it either way (the reason is in the popup and in Vyral): close the tab so tabs don't pile up. An alarm,
  // not a timer: the worker can be stopped before a timer fires. A tab waiting on you (login, captcha) stays.
  await closeLater(job.tab, result.posted ? 8000 : 3000);
  try {
    await call(cfg, "/companion/result", { method: "POST", body: JSON.stringify({ output_id: job.output_id, ...result }) });
  } catch (e) { await note(`Couldn't tell Vyral: ${e.message}`); }
  if (result.posted) {
    await note(`Posted to ${job.destination?.name || job.platform}`);
  } else {
    await note(`Not posted: ${result.reason}`);
    notify("Vyral Companion: not posted", `${job.destination?.name || job.platform}: ${result.reason}`);
  }
}

chrome.runtime.onMessage.addListener((msg, sender, reply) => {
  (async () => {
    const { job } = await chrome.storage.session.get("job");
    if (msg.type === "job") { // a site page asks whether it has work: only the tab opened for it does
      const cfg = await settings();
      reply(job && sender.tab && sender.tab.id === job.tab ? { job, address: cfg.address, token: cfg.token } : null);
    } else if (msg.type === "result" && job && sender.tab && sender.tab.id === job.tab) {
      await finish(job, msg.result);
      reply(true);
    } else if (msg.type === "attention" && job) { // a captcha, a login, or waiting for you to press Post
      notify("Vyral Companion needs you", msg.text);
      if (sender.tab && sender.tab.id === job.tab) await updateOwned(job.tab, (t) => { t.att = Date.now(); });
      try { // and a Discord ping from Vyral, so it reaches your phone
        await call(await settings(), "/companion/result", { method: "POST",
          body: JSON.stringify({ output_id: job.output_id, attention: true, stopped: !!msg.stopped, text: msg.text }) });
      } catch (e) { await note(`Couldn't tell Vyral: ${e.message}`); }
      reply(true);
    } else if (msg.type === "pressed" && job && sender.tab && sender.tab.id === job.tab) { // Post tapped on your phone?
      try { reply((await call(await settings(), `/companion/pressed/${job.output_id}`)).pressed); } catch { reply(false); }
    } else if (msg.type === "whoami" && sender.tab && SITES.includes(msg.platform)) { // a site page says who's signed in
      const { status = {} } = await chrome.storage.local.get("status");
      const seen = { signedIn: msg.seen?.signedIn ?? null, handle: String(msg.seen?.handle || "").slice(0, 60) || null,
        name: String(msg.seen?.name || "").slice(0, 100) || null, at: new Date().toISOString() };
      const changed = JSON.stringify({ ...status[msg.platform], at: 0 }) !== JSON.stringify({ ...seen, at: 0 });
      await chrome.storage.local.set({ status: { ...status, [msg.platform]: seen } });
      if (changed) heartbeat(); // Vyral's Settings shows the new light right away
      reply(true);
    } else if (msg.type === "accounts") {
      reply(await accounts());
    } else if (msg.type === "open") { // Sign in / Open buttons: the site's tab if there is one, else one new tab
      if (SITES.includes(msg.platform) && /^https:\/\//.test(msg.url) && SITE_OF[siteOf(msg.url)] === msg.platform) await openSiteTab(msg.url, { active: true, navigate: true });
      reply(true);
    } else if (msg.type === "refresh") {
      await refresh();
      reply(true);
    } else if (msg.type === "log") {
      await log(msg.text, sender.tab ? new URL(sender.tab.url || "about:blank").hostname : "page");
      reply(true);
    } else if (msg.type === "now") {
      await tick();
      reply(true);
    } else reply(null);
  })();
  return true;
});

// The video for the upload tab, in base64 pieces: only the tab opened for the job may ask, and only for its video.
chrome.runtime.onConnect.addListener((port) => {
  if (port.name !== "video") return;
  port.onMessage.addListener(async (msg) => {
    try {
      const { job } = await chrome.storage.session.get("job");
      if (!job || !port.sender.tab || port.sender.tab.id !== job.tab || msg.video !== job.video) throw new Error("Not the video for this post");
      const cfg = await settings();
      const r = await fetch(cfg.address.replace(/\/$/, "") + job.video, { headers: { Authorization: "Bearer " + cfg.token } });
      if (!r.ok) throw new Error(`Couldn't get the video from Vyral (${r.status})`);
      const reader = r.body.getReader();
      for (;;) {
        const { done, value } = await reader.read();
        if (done) break;
        let bin = "";
        for (let i = 0; i < value.length; i += 0x8000) bin += String.fromCharCode(...value.subarray(i, i + 0x8000));
        port.postMessage({ chunk: btoa(bin) });
      }
      port.postMessage({ done: true });
    } catch (e) { port.postMessage({ error: e.message || String(e) }); }
  });
});

chrome.tabs.onRemoved.addListener(async (tabId) => {
  await updateOwned(tabId, () => null);
  const { job } = await chrome.storage.session.get("job");
  if (job && job.tab === tabId) await finish(job, { posted: false, reason: "The upload tab was closed" });
});

// ---- Tabs Vyral opened: at most one per site in this profile, reused for every post, closed when no longer needed ----
// Their ids are kept in chrome.storage.local ("owned": id -> {site, at, closeAt?, att?}) so a restarted worker or a reloaded
// extension still knows them. A tab you opened yourself is reused when it's on the site but never closed by us.
const SITE_OF = { "tiktok.com": "tiktok", "instagram.com": "instagram", "youtube.com": "youtube" };
const GRACE_MS = 5 * 60 * 1000; // a tab we opened stays this long before an idle sweep may close it
const WAITING_MS = 2 * 60 * 60 * 1000; // a tab waiting on you (login, captcha) is left alone this long
const siteOf = (url) => { // youtube.com, studio.youtube.com and Google's sign-in page are one site
  try { const h = new URL(url || "").hostname.replace(/^(www|studio)\./, ""); return h === "accounts.google.com" ? "youtube.com" : h; } catch { return ""; }
};
const needsYou = (url) => { try { const u = new URL(url); return /login|signin|challenge|captcha|checkpoint|verify/i.test(u.pathname) || u.hostname === "accounts.google.com"; } catch { return false; } };

let ownedChain = Promise.resolve(); // every read-change-write of "owned" and every tab opening goes one at a time
function serial(fn) { const r = ownedChain.then(fn); ownedChain = r.catch(() => {}); return r; }
async function ownedTabs() { return (await chrome.storage.local.get("owned")).owned || {}; }
function updateOwned(id, change) { // change(entry) edits it; returning null forgets the tab
  return serial(async () => {
    const o = await ownedTabs();
    if (!o[id]) return;
    if (change(o[id]) === null) delete o[id];
    await chrome.storage.local.set({ owned: o });
  });
}

// The tab for this site in this profile: ours first, then any open one; a new tab only when there is none.
function openSiteTab(url, { active = false, navigate = false, own = false } = {}) {
  return serial(async () => {
    const site = siteOf(url), o = await ownedTabs();
    const tabs = (await chrome.tabs.query({})).filter((t) => siteOf(t.url || t.pendingUrl) === site);
    const same = tabs.find((t) => o[t.id]) || tabs[0];
    let tab = same, mine = same && o[same.id];
    if (same) {
      const { job } = await chrome.storage.session.get("job");
      const patch = { active, ...(navigate && !(job && job.tab === same.id) ? { url } : {}) }; // never pull the posting tab away
      tab = await chrome.tabs.update(same.id, patch);
      if (active) chrome.windows.update(same.windowId, { focused: true }).catch(() => {});
    } else {
      tab = await chrome.tabs.create({ url, active });
      if (own) { mine = true; o[tab.id] = { site, at: Date.now() }; }
    }
    if (mine) { delete o[tab.id].closeAt; o[tab.id].site = site; } // in use again: no longer due to close
    await chrome.storage.local.set({ owned: o });
    return tab;
  });
}

// Close an owned tab in a little while, from an alarm so it survives the worker being stopped.
async function closeLater(id, ms) {
  await updateOwned(id, (t) => { if (!t.att || Date.now() - t.att > WAITING_MS) t.closeAt = Date.now() + ms; });
  chrome.alarms.create("close", { when: Date.now() + Math.max(ms, 31000) }); // Chrome doesn't fire alarms sooner than 30s
}

// Closes the tabs we opened that are due or idle: not the one posting now, not one waiting on you, not one the
// person moved to another site. Runs from the alarms and each time the worker starts.
function sweep() {
  return serial(async () => {
    const o = await ownedTabs(), now = Date.now();
    const { job } = await chrome.storage.session.get("job");
    let later = 0;
    for (const [id, t] of Object.entries(o)) {
      const tab = await chrome.tabs.get(Number(id)).catch(() => null);
      const url = tab && (tab.url || tab.pendingUrl);
      if (!tab || (url && siteOf(url) !== t.site && !needsYou(url))) { delete o[id]; continue; } // gone, or not ours any more
      if (job && job.tab === Number(id)) continue;
      if (t.att && now - t.att < WAITING_MS) continue;
      if (t.closeAt ? t.closeAt > now : (now - t.at < GRACE_MS || needsYou(url))) { if (t.closeAt) later = Math.max(later, t.closeAt); continue; }
      await chrome.tabs.remove(tab.id).catch(() => {});
      delete o[id];
    }
    await chrome.storage.local.set({ owned: o });
    if (later) chrome.alarms.create("close", { when: Math.max(later, now + 31000) });
  }).catch((e) => log(`sweep: ${e.message}`));
}

// ---- Accounts: your Vyral pages, and who's signed in on each site in this Chrome (sites/whoami.js reads it off the page) ----
const SITES = ["tiktok", "instagram", "youtube"];
const SITE_TABS = ["https://www.tiktok.com/*", "https://www.instagram.com/*", "https://studio.youtube.com/*", "https://www.youtube.com/*"];

async function accounts() {
  const cfg = await settings();
  const { status = {}, openOnStart = {}, accountsCache = [] } = await chrome.storage.local.get(["status", "openOnStart", "accountsCache"]);
  if (!cfg.token) return { error: "Not set up: paste Vyral's bridge token above and Save." };
  try {
    const { accounts: list } = await call(cfg, "/companion/accounts");
    await chrome.storage.local.set({ accountsCache: list });
    return { accounts: list, status, openOnStart };
  } catch (e) {
    return accountsCache.length ? { accounts: accountsCache, status, openOnStart } : { error: `Can't reach Vyral: ${e.message}` };
  }
}

async function refresh() { // the open site tabs look again and report (no new tabs opened)
  for (const tab of await chrome.tabs.query({ url: SITE_TABS })) {
    try { await chrome.tabs.sendMessage(tab.id, { type: "whoami?" }); } catch { /* the page hasn't loaded the script yet */ }
  }
}

// When it's turned on, at Chrome startup and when Vyral starts: the upload page of each site with a page ticked that
// this profile was last seen signed into (all ticked ones until it has seen any), one tab per site.
async function openAccounts() {
  const got = await accounts();
  if (got.error) { await note(got.error); return; }
  const norm = (s) => String(s || "").trim().replace(/^@/, "").toLowerCase();
  const mine = (a) => { const s = got.status[a.platform]; return s && s.signedIn && [norm(a.handle), norm(a.display_name)].includes(norm(s.handle || s.name)); };
  const ticked = got.accounts.filter((a) => got.openOnStart[a.id] !== false);
  const pages = [...new Set((ticked.some(mine) ? ticked.filter(mine) : ticked).map((a) => a.upload_page))];
  for (const url of pages) await openSiteTab(url, { active: false, navigate: false, own: true }); // a site already open isn't opened again
}

chrome.storage.onChanged.addListener((c, area) => {
  if (area === "local" && c.enabled && c.enabled.newValue && !c.enabled.oldValue) { openAccounts(); waitLoop(); }
  if (area === "local" && c.paused && !c.paused.newValue && c.paused.oldValue) waitLoop(); // resumed
});

async function schedule() {
  const cfg = await settings();
  chrome.alarms.create("tick", { periodInMinutes: Math.max(1, Number(cfg.every) || 5) });
}
chrome.runtime.onInstalled.addListener(schedule);
chrome.runtime.onStartup.addListener(async () => { await chrome.storage.local.remove("owned"); }); // Chrome restarted: those tab ids are gone
chrome.runtime.onStartup.addListener(schedule);
chrome.runtime.onStartup.addListener(heartbeat);
chrome.runtime.onStartup.addListener(async () => { if ((await settings()).enabled) openAccounts(); });
sweep(); // each time the worker starts (also after a reload): close tabs an earlier run left behind
waitLoop(); // each time the worker starts
chrome.storage.onChanged.addListener((c) => { if (c.every) schedule(); });
chrome.alarms.onAlarm.addListener((a) => { if (a.name === "tick") tick(); else if (a.name === "close") sweep(); });

// Tab bookkeeping of background.js against a fake chrome API: node test/tabs.test.js
const vm = require("vm"), fs = require("fs"), assert = require("assert");
const store = { local: {}, session: {} };
const area = (o) => ({ get: async (k) => (typeof k === "string" ? { [k]: o[k] } : Object.fromEntries([].concat(k).map((x) => [x, o[x]]))),
  set: async (v) => Object.assign(o, JSON.parse(JSON.stringify(v))), remove: async (k) => { delete o[k]; } });
let tabs = [], nextId = 1, alarms = {};
const chrome = {
  storage: { local: area(store.local), session: area(store.session), onChanged: { addListener() {} } },
  tabs: {
    query: async () => tabs.map((t) => ({ ...t })),
    get: async (id) => { const t = tabs.find((x) => x.id === id); if (!t) throw new Error("no tab"); return { ...t }; },
    create: async ({ url, active }) => { const t = { id: nextId++, url, active, windowId: 1 }; tabs.push(t); return { ...t }; },
    update: async (id, p) => { const t = tabs.find((x) => x.id === id); Object.assign(t, p); return { ...t }; },
    remove: async (id) => { tabs = tabs.filter((t) => t.id !== id); },
    onRemoved: { addListener() {} },
  },
  windows: { update: async () => {} },
  alarms: { create: (n, o) => { alarms[n] = o; }, onAlarm: { addListener() {} } },
  runtime: { onMessage: { addListener() {} }, onConnect: { addListener() {} }, onInstalled: { addListener() {} }, onStartup: { addListener() {} },
    getManifest: () => ({ version: "1" }), reload() {} },
  notifications: { create() {} },
};
const ctx = vm.createContext({ chrome, self: { addEventListener() {} }, fetch: async () => { throw new Error("offline"); }, crypto: { randomUUID: () => "x" },
  console, setTimeout, URL, Date, JSON, Promise, Object, Number, String, Math, Error, Array });
vm.runInContext(fs.readFileSync(__dirname + "/../background.js", "utf8") + "\n;this.api = { openSiteTab, closeLater, sweep };", ctx);
const { openSiteTab, closeLater, sweep } = ctx.api;

(async () => {
  const TT = "https://www.tiktok.com/tiktokstudio/upload";
  // concurrent opens of one site make one tab; a second post reuses it
  const [a, b] = await Promise.all([openSiteTab(TT, { own: true }), openSiteTab(TT, { own: true, navigate: true })]);
  assert.equal(tabs.length, 1); assert.equal(a.id, b.id);
  await openSiteTab(TT, { own: true, navigate: true, active: true });
  assert.equal(tabs.length, 1);
  // youtube.com and studio.youtube.com are one site
  await openSiteTab("https://studio.youtube.com/", { own: true });
  await openSiteTab("https://www.youtube.com/", { own: true });
  assert.equal(tabs.length, 2);
  // a tab the person opened is reused but never closed
  tabs.push({ id: 99, url: "https://www.instagram.com/", windowId: 1 });
  await openSiteTab("https://www.instagram.com/accounts/login/", { own: true, navigate: true });
  assert.equal(tabs.length, 3); assert.ok(!store.local.owned[99]);
  await closeLater(99, 0); await sweep(); assert.ok(tabs.find((t) => t.id === 99));
  // a fresh idle tab survives the grace period; an old one is closed; one on a login page or posting is kept
  await sweep(); assert.equal(tabs.length, 3);
  for (const t of Object.values(store.local.owned)) t.at -= 10 * 60 * 1000;
  const yt = tabs.find((t) => /youtube/.test(t.url)); yt.url = "https://accounts.google.com/signin";
  const tt = tabs.find((t) => /tiktok/.test(t.url)); store.session.job = { tab: tt.id, started: Date.now() };
  await sweep(); assert.equal(tabs.length, 3);
  delete store.session.job; await sweep(); assert.deepEqual(tabs.map((t) => t.id), [yt.id, 99]);
  // close after a job: due only once its alarm time passes; reuse cancels it
  const t2 = await openSiteTab(TT, { own: true });
  await closeLater(t2.id, 1000); assert.ok(alarms.close.when > Date.now());
  await sweep(); assert.ok(tabs.find((t) => t.id === t2.id));
  store.local.owned[t2.id].closeAt = Date.now() - 1; await sweep(); assert.ok(!tabs.find((t) => t.id === t2.id));
  // a tab waiting on you is not closed after the job; the person moving it to another site drops it
  const t3 = await openSiteTab(TT, { own: true });
  store.local.owned[t3.id].att = Date.now(); await closeLater(t3.id, 0); assert.ok(!store.local.owned[t3.id].closeAt);
  tabs.find((t) => t.id === t3.id).url = "https://example.com/"; await sweep(); assert.ok(tabs.find((t) => t.id === t3.id) && !store.local.owned[t3.id]);
  console.log("ok");
})().catch((e) => { console.error(e); process.exit(1); });

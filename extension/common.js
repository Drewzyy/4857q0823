// Shared by the site scripts: asking for the job, waiting for the page, putting the video in, typing, and stopping
// for anything that needs a person (a captcha, a login, a check). Never works around any of them.
// Sites fill the caption with the file's name first, so it's named after the clip, never "vyral-376".
const fileName = (job) => (job.title || "clip").replace(/[\\/:*?"<>|#@]+/g, " ").replace(/\s+/g, " ").trim().slice(0, 60) || "clip";

const Vyral = {
  sleep: (ms) => new Promise((r) => setTimeout(r, ms)),

  async job() {
    return chrome.runtime.sendMessage({ type: "job" });
  },

  // A captcha, a login or a "confirm it's you" check: stop and hand over to the person.
  blocked() {
    if (/\/(login|accounts\/login|signin)/i.test(location.pathname)) return "The site wants you to log in";
    if (document.querySelector('iframe[src*="captcha" i], [id*="captcha" i], [class*="captcha" i], iframe[src*="challenge" i]'))
      return "The site is showing a captcha";
    if (/confirm (it'?s|that it'?s) you|verify (it'?s|that) you|are you a robot|unusual activity|suspicious/i.test(document.body.innerText))
      return "The site wants to check it's you";
    return null;
  },

  async waitFor(find, ms = 60000, what = "the page") {
    const end = Date.now() + ms;
    while (Date.now() < end) {
      const stop = this.blocked();
      if (stop) throw new Error(stop);
      const got = find();
      if (got) return got;
      await this.sleep(500);
    }
    throw new Error(`Timed out waiting for ${what} (the site may have changed)`);
  },

  byText(re, selector = 'button, div[role="button"], a[role="button"], span[role="button"]', root = document) {
    return [...root.querySelectorAll(selector)].find((el) => re.test((el.innerText || el.textContent || "").trim()) &&
      !el.disabled && el.getAttribute("aria-disabled") !== "true");
  },

  // The page is https, so it can't reach Vyral on this computer itself (Chrome blocks that): the background page
  // fetches the video and streams it over in pieces.
  video(job) {
    return new Promise((resolve, reject) => {
      const parts = [];
      const port = chrome.runtime.connect({ name: "video" });
      port.onMessage.addListener((m) => {
        if (m.error) { reject(new Error(m.error)); port.disconnect(); }
        else if (m.chunk) parts.push(Uint8Array.from(atob(m.chunk), (c) => c.charCodeAt(0)));
        else if (m.done) { resolve(new File(parts, `${fileName(job)}.mp4`, { type: "video/mp4" })); port.disconnect(); }
      });
      port.onDisconnect.addListener(() => reject(new Error("Couldn't get the video from Vyral (the connection dropped)")));
      port.postMessage({ video: job.video });
    });
  },

  putFile(input, file) {
    const dt = new DataTransfer();
    dt.items.add(file);
    input.files = dt.files;
    input.dispatchEvent(new Event("input", { bubbles: true }));
    input.dispatchEvent(new Event("change", { bubbles: true }));
  },

  // Typed the way the site's own editor expects (rich editors ignore a plain value change).
  type(el, text) {
    el.focus();
    document.execCommand("selectAll", false, null);
    document.execCommand("insertText", false, text);
    el.dispatchEvent(new Event("input", { bubbles: true }));
  },

  // Pasted the way a person pastes: the site's own editor (React / Draft.js) inserts the text itself, so nothing
  // outside it changes its nodes (that crashes TikTok's form: "removeChild ... pageCrash").
  paste(el, text, replace = true) {
    el.focus();
    const sel = window.getSelection();
    sel.selectAllChildren(el); // replace: what's there goes (TikTok puts the file name in first)
    if (!replace) sel.collapseToEnd(); // add to the end
    const data = new DataTransfer();
    data.setData("text/plain", text);
    el.dispatchEvent(new ClipboardEvent("paste", { clipboardData: data, bubbles: true, cancelable: true }));
  },

  log(text) {
    try { chrome.runtime.sendMessage({ type: "log", text }); } catch { /* the extension was reloaded */ }
  },

  // What the page shows when something fails: error boxes, toasts and dialogs (for the report).
  pageErrors() {
    return [...document.querySelectorAll('[role="alert"], [role="dialog"], [class*="toast" i], [class*="error" i], [class*="modal" i]')]
      .map((el) => (el.innerText || "").trim().replace(/\s+/g, " ")).filter((x) => x && x.length < 300).slice(0, 6);
  },

  // The last look before Post: the box holds exactly the caption, and no "vyral-123" file name. Fixed once if not;
  // if it's still wrong nothing is posted (the reason shows in the popup and Vyral).
  async verify(box, text, what = "caption") {
    const norm = (s) => (s || "").replace(/\s+/g, " ").trim();
    const bare = (s) => (s || "").toLowerCase().replace(/[^\p{L}\p{N}]+/gu, ""); // sites restyle #tags and @names: compare the words
    const ok = () => { const got = norm(box.innerText ?? box.value);
      return !/vyral-\d+/i.test(got) && bare(got).includes(bare(text)) && bare(got).length <= bare(text).length + 3; };
    for (let i = 0; i < 2 && !ok(); i++) {
      this.log(`${what} not right before posting (${JSON.stringify(norm(box.innerText ?? box.value).slice(0, 120))}): putting it in again`);
      if ("value" in box && box.tagName !== "DIV") { box.value = text; box.dispatchEvent(new Event("input", { bubbles: true })); }
      else if (i === 0) this.paste(box, text, true); else this.type(box, text);
      await this.sleep(1500);
    }
    if (!ok()) throw new Error(`The ${what} didn't come out right, so nothing was posted (it showed: ${norm(box.innerText ?? box.value).slice(0, 120)})`);
    this.log(`${what} checked`);
  },

  // Typed a character at a time at the caret (the editor's own input handling runs for each one, so its # and @
  // suggestion lists open the way they do for a person).
  async typeSlowly(el, text) {
    el.focus();
    for (const ch of text) {
      document.execCommand("insertText", false, ch);
      await this.sleep(70 + Math.random() * 90);
    }
  },

  // After typing "#fyp" or "@name": pick that exact entry from the site's suggestion list, so it's a real hashtag
  // or a real tag of that account. Returns false (left as text) if the list doesn't offer it.
  async pickSuggestion(token) {
    const want = token.slice(1).toLowerCase();
    const found = await (async () => {
      for (let i = 0; i < 10; i++) { // up to 5 s for the list to load
        const opts = [...document.querySelectorAll('[role="option"], [role="listbox"] li, [class*="mention" i] [class*="item" i], [class*="hashtag" i] [class*="item" i], [class*="suggest" i] [class*="item" i]')]
          .filter((el) => el.offsetParent !== null);
        const hit = opts.find((el) => {
          const words = (el.innerText || "").toLowerCase().split(/\s+/).map((w) => w.replace(/^[#@]/, ""));
          return words.includes(want);
        });
        if (hit) return hit;
        await this.sleep(500);
      }
      return null;
    })();
    if (!found) { this.log(`no suggestion offered for ${token}: left as text`); return false; }
    await this.sleep(400 + Math.random() * 400);
    found.scrollIntoView({ block: "nearest" });
    found.dispatchEvent(new MouseEvent("mousedown", { bubbles: true }));
    found.click();
    this.log(`picked ${token} from the list`);
    await this.sleep(600);
    return true;
  },

  // Look first, then act: a short pause so the page has settled before every click.
  async click(el, ms = 2000) {
    await this.sleep(ms);
    el.scrollIntoView({ block: "center" });
    el.click();
  },

  // Reading the screen: every visible field and button with what it's for, found by what a person would read
  // (labels, placeholders, the text on a button), not by one fixed spot in the page that a redesign moves.
  visible(el) {
    if (!el || !el.isConnected) return false;
    const r = el.getBoundingClientRect(), s = getComputedStyle(el);
    return r.width > 2 && r.height > 2 && s.visibility !== "hidden" && s.display !== "none" && s.opacity !== "0";
  },

  labelOf(el) {
    const bits = [el.getAttribute("aria-label"), el.getAttribute("aria-placeholder"), el.getAttribute("placeholder"),
      el.getAttribute("data-placeholder"), el.getAttribute("name"), el.id && document.querySelector(`label[for="${CSS.escape(el.id)}"]`)?.innerText];
    const by = el.getAttribute("aria-labelledby");
    if (by) bits.push(...by.split(/\s+/).map((i) => document.getElementById(i)?.innerText));
    // rich editors draw their placeholder as a sibling ("Add a caption...") rather than an attribute
    const box = el.parentElement;
    if (box) bits.push(...[...box.querySelectorAll('[class*="placeholder" i], [data-placeholder]')].map((x) => x.innerText || x.getAttribute("data-placeholder")));
    return bits.filter(Boolean).join(" ").replace(/\s+/g, " ").trim();
  },

  fields() {
    return [...document.querySelectorAll('textarea, input[type="text"], input:not([type]), [contenteditable="true"], [contenteditable="plaintext-only"]')]
      .filter((el) => this.visible(el) && !el.closest('[contenteditable="true"]:not(:scope)') && !el.disabled)
      .map((el) => ({ el, label: this.labelOf(el) }));
  },

  findField(re) {
    const hits = this.fields().filter((f) => re.test(f.label));
    hits.sort((a, b) => (b.el.offsetWidth * b.el.offsetHeight) - (a.el.offsetWidth * a.el.offsetHeight)); // the big box, not a search bar
    return hits[0]?.el || null;
  },

  // A button by its words, whatever the site built it from (button, div, span, a), climbing to the clickable part.
  findButton(re, root = document) {
    const els = [...root.querySelectorAll('button, [role="button"], a, div, span')].filter((el) => {
      const own = [...el.childNodes].filter((n) => n.nodeType === 3).map((n) => n.textContent).join("").trim();
      const text = (own || (el.children.length <= 1 ? el.innerText : "") || el.getAttribute("aria-label") || "").trim();
      return re.test(text) && this.visible(el);
    });
    for (const el of els) {
      const target = el.closest('button, [role="button"], a') || el;
      if (!target.disabled && target.getAttribute("aria-disabled") !== "true") return target;
    }
    return null;
  },

  // What's on screen, for the report: the fields and buttons it can see and what they say.
  describeScreen() {
    const f = this.fields().map((x) => `${x.el.tagName.toLowerCase()}[${x.label.slice(0, 40) || "?"}]`).slice(0, 12);
    const b = [...document.querySelectorAll('button, [role="button"]')].filter((el) => this.visible(el))
      .map((el) => (el.innerText || el.getAttribute("aria-label") || "").trim().slice(0, 25)).filter(Boolean).slice(0, 25);
    this.log(`screen: fields ${JSON.stringify(f)} buttons ${JSON.stringify(b)}`);
  },

  banner(text) {
    this.log(text);
    let b = document.getElementById("vyral-banner");
    if (!b) {
      b = document.createElement("div");
      b.id = "vyral-banner";
      b.style.cssText = "position:fixed;top:12px;left:50%;transform:translateX(-50%);z-index:2147483647;background:#111;color:#fff;" +
        "font:600 14px system-ui;padding:10px 16px;border-radius:10px;box-shadow:0 4px 20px rgba(0,0,0,.4);max-width:90vw";
      document.documentElement.appendChild(b);
    }
    b.textContent = "Vyral: " + text;
  },

  async press(button, job, ready, find) {
    if (job.auto) {
      await this.click(button); // 2 s to settle first
      return;
    }
    this.banner(ready + " (or tap Post it in the Discord ping on your phone)");
    chrome.runtime.sendMessage({ type: "attention", text: `${job.destination?.name || job.platform}: ${ready}` });
    // Posting from your phone: the Discord ping's link. Checked every few seconds while this page waits for you.
    (async () => {
      for (;;) {
        await this.sleep(3000);
        if (!document.contains(button) && !(find && find())) return; // posted by hand, or the page moved on
        if (await chrome.runtime.sendMessage({ type: "pressed" })) {
          const b = (find && find()) || button;
          this.banner("Post pressed from your phone: posting…");
          b.click();
          return;
        }
      }
    })();
  },

  report(result) {
    this.banner(result.posted ? "posted. Telling Vyral." : `stopped: ${result.reason}`);
    return chrome.runtime.sendMessage({ type: "result", result });
  },

  // Runs a site's steps for the job this tab was opened for; any stop is reported with why.
  async run(steps) {
    const got = await this.job();
    if (!got) return; // not a tab Vyral opened
    const { job } = got;
    // Errors on the page while posting go in the report (the site's own crashes included, as far as they reach here).
    window.addEventListener("error", (e) => this.log(`page error: ${e.message || e.error?.message || "?"}`));
    window.addEventListener("unhandledrejection", (e) => this.log(`page unhandled: ${e.reason?.message || e.reason}`));
    this.log(`job ${job.output_id} on ${location.href} (auto: ${!!job.auto})`);
    this.banner(`posting to ${job.destination?.name || job.platform}…`);
    try {
      const url = await steps(job, got);
      await this.report({ posted: true, post_url: url || null });
    } catch (e) {
      const why = e.message || String(e);
      this.describeScreen();
      this.log(`failed: ${why} | on screen: ${JSON.stringify(this.pageErrors())} | at ${location.href}`);
      if (this.blocked()) await chrome.runtime.sendMessage({ type: "attention", stopped: true, text: why });
      await this.report({ posted: false, reason: why });
    }
  },
};

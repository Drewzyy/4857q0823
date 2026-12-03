// TikTok Studio's upload page: the video, the caption, then Post (pressed by you, or by Auto-post).
Vyral.run(async (job, cfg) => {
  // Slow and one step at a time, like a person: each step waits for TikTok to settle before the next.
  const input = await Vyral.waitFor(() => document.querySelector('input[type="file"][accept*="video"]'), 90000, "the upload box");
  Vyral.banner("waiting for TikTok's upload page to finish loading…");
  await Vyral.sleep(6000);
  const file = await Vyral.video(job);
  Vyral.banner("adding the video…");
  Vyral.putFile(input, file);
  const editor = await Vyral.waitFor(() => document.querySelector(
    '[data-e2e="caption_container"] [contenteditable="true"], .public-DraftEditor-content[contenteditable="true"], div[contenteditable="true"]'),
  120000, "the caption box");
  const postButton = () => {
    const b = document.querySelector('button[data-e2e="post_video_button"]') || Vyral.findButton(/^post$/i);
    return b && !b.disabled && b.getAttribute("aria-disabled") !== "true" ? b : null;
  };
  // Post is clickable while the video is still uploading or being checked; pressing it then is what makes TikTok say
  // "Something went wrong". Wait until the upload says it's done and nothing is still processing.
  const busy = () => /uploading|processing|\d{1,2}(\.\d)?\s?%|checking/i.test(document.querySelector('[class*="upload" i]')?.innerText || "");
  let calmSince = 0; // if TikTok's wording changes: ready once nothing has looked busy for 20 s
  const uploaded = () => {
    if (busy()) { calmSince = 0; return false; }
    calmSince = calmSince || Date.now();
    return /uploaded|upload complete|100\s?%/i.test(document.body.innerText) || Date.now() - calmSince > 20000;
  };
  // TikTok asks "Turn on automatic content checks?". Skipping it is what made posts fail, so the extension says
  // yes (TikTok then checks the video for copyright and its rules) and waits for the checks to finish.
  const checksPopup = () => {
    const box = [...document.querySelectorAll('[role="dialog"], [class*="modal" i], [class*="popup" i]')]
      .find((el) => /automatic (content )?check/i.test(el.innerText || ""));
    return box ? [...box.querySelectorAll("button")].find((x) => /^turn on$|^turn on checks$|^enable$/i.test((x.innerText || "").trim())) : null;
  };
  const checking = () => /checking|in progress|running checks/i.test(
    [...document.querySelectorAll("*")].find((el) => el.children.length < 40 && /content check|copyright check/i.test(el.innerText || ""))?.innerText || "");
  const handleChecks = () => { const b = checksPopup(); if (b) { b.click(); calmSince = 0; } return !!b; };
  await Vyral.waitFor(() => { handleChecks(); return postButton() && uploaded() && !checking(); }, 15 * 60000, "the video to finish uploading and checking");
  Vyral.banner("video uploaded, letting TikTok finish…");
  await Vyral.sleep(8000); // let the cover and the checks settle
  // The caption goes in only now: TikTok rebuilds the form while the video uploads, and typing during that is what
  // crashed it. The caption box may have been replaced, so it's looked up again.
  const box = document.querySelector('[data-e2e="caption_container"] [contenteditable="true"], .public-DraftEditor-content[contenteditable="true"]')
    || Vyral.findField(/caption|description|describe/i) || editor;
  Vyral.describeScreen();
  Vyral.banner("adding the caption…");
  // Cleared, then typed out: plain words a character at a time, and each #hashtag / @tag picked from TikTok's own
  // list so it's a real hashtag or a real tag of that creator, not just text.
  box.focus();
  window.getSelection().selectAllChildren(box);
  document.execCommand("delete"); // clears the file name TikTok put in
  await Vyral.sleep(800);
  for (const token of (job.caption || "").split(/(\s+)/)) {
    if (!token) continue;
    if (/^[#@][\w.]{2,}$/.test(token)) {
      await Vyral.typeSlowly(box, token);
      if (!(await Vyral.pickSuggestion(token))) await Vyral.typeSlowly(box, " ");
    } else {
      await Vyral.typeSlowly(box, token);
    }
  }
  await Vyral.sleep(2000);
  const wrong = () => job.caption && (!(box.innerText || "").includes(job.caption.slice(0, 20)) || /vyral-\d+/i.test(box.innerText || "")
    || !(box.innerText || "").trim().startsWith(job.caption.trim().slice(0, 10)));
  if (wrong()) { Vyral.paste(box, job.caption, true); await Vyral.sleep(800); } // the file name or a half caption is left: replace it all
  if (wrong()) Vyral.type(box, job.caption); // paste ignored: type it (the form is settled now)
  await Vyral.sleep(500);
  document.activeElement?.dispatchEvent(new KeyboardEvent("keydown", { key: "Escape", bubbles: true })); // close hashtag suggestions
  box.blur();
  Vyral.banner("caption in, checking everything before Post…");
  await Vyral.sleep(5000);
  const failed = () => {
    const box = [...document.querySelectorAll('[role="dialog"], [role="alert"], [class*="toast" i], [class*="modal" i]')]
      .find((el) => /something went wrong|try again|couldn'?t (post|upload)|failed|too many|too often|limit/i.test(el.innerText || ""));
    return box ? (box.innerText || "").trim().slice(0, 200) : null;
  };
  const closeError = () => {
    const box = [...document.querySelectorAll('[role="dialog"], [class*="modal" i]')].find((el) => /something went wrong|try again/i.test(el.innerText || ""));
    [...(box?.querySelectorAll("button") || [])].find((x) => /ok|got it|close|cancel|try again/i.test(x.innerText || ""))?.click();
  };
  const done = () => /manage your posts|your video (has been|is being) (uploaded|posted)|video published|posted/i.test(document.body.innerText)
    || /\/tiktokstudio\/content/.test(location.pathname);
  let agains = 0;
  await Vyral.verify(document.querySelector('[data-e2e="caption_container"] [contenteditable="true"], .public-DraftEditor-content[contenteditable="true"]') || box, job.caption || "");
  await Vyral.press(postButton(), job, "filled in. Check it, then press Post.", postButton);
  for (let tries = 1; ; tries++) { // TikTok sometimes refuses the first press; one more try after a pause, like a person would
    let asked = false; // the checks popup can also come up after Post: turn them on, let them run, press Post again
    const what = await Vyral.waitFor(() => { if (handleChecks()) asked = true; return done() ? "done" : failed() || (asked && !checking() && postButton() ? "again" : null); },
      20 * 60000, "the post to go out");
    if (what === "again" && (agains = (agains || 0) + 1) <= 3) { await Vyral.sleep(3000); { const b = postButton(); if (b) await Vyral.click(b); } tries--; continue; }
    if (what === "again") throw new Error("TikTok kept asking to turn on content checks: turn them on in TikTok Studio's settings once, then try again");
    if (what === "done") break;
    if (tries >= 2 || /too many|too often|limit|later/i.test(what)) throw new Error(`TikTok said: ${what}`); // told to slow down: no retry, the page rests
    closeError();
    await Vyral.sleep(15000);
    const again = await Vyral.waitFor(() => postButton() && uploaded() ? postButton() : null, 120000, "the Post button again");
    await Vyral.click(again);
  }
  return null; // TikTok doesn't show the link here: Vyral finds it on your page
});

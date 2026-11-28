// TikTok Studio's upload page: the video, the caption, then Post (pressed by you, or by Auto-post).
Vyral.run(async (job, cfg) => {
  const input = await Vyral.waitFor(() => document.querySelector('input[type="file"][accept*="video"]'), 90000, "the upload box");
  Vyral.putFile(input, await Vyral.video(job));
  const editor = await Vyral.waitFor(() => document.querySelector(
    '[data-e2e="caption_container"] [contenteditable="true"], .public-DraftEditor-content[contenteditable="true"], div[contenteditable="true"]'),
  120000, "the caption box");
  await Vyral.sleep(1500); // TikTok fills in the file name first: replaced below
  Vyral.type(editor, job.caption);
  document.activeElement?.dispatchEvent(new KeyboardEvent("keydown", { key: "Escape", bubbles: true })); // close hashtag suggestions
  editor.blur();
  const postButton = () => {
    const b = document.querySelector('button[data-e2e="post_video_button"]') || Vyral.byText(/^post$/i, "button");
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
  await Vyral.waitFor(() => postButton() && uploaded(), 15 * 60000, "the video to finish uploading");
  await Vyral.sleep(4000); // let the cover and the checks settle
  const failed = () => {
    const box = [...document.querySelectorAll('[role="dialog"], [role="alert"], [class*="toast" i], [class*="modal" i]')]
      .find((el) => /something went wrong|try again|couldn'?t (post|upload)|failed/i.test(el.innerText || ""));
    return box ? (box.innerText || "").trim().slice(0, 200) : null;
  };
  const closeError = () => {
    const box = [...document.querySelectorAll('[role="dialog"], [class*="modal" i]')].find((el) => /something went wrong|try again/i.test(el.innerText || ""));
    [...(box?.querySelectorAll("button") || [])].find((x) => /ok|got it|close|cancel|try again/i.test(x.innerText || ""))?.click();
  };
  const done = () => /manage your posts|your video (has been|is being) (uploaded|posted)|video published|posted/i.test(document.body.innerText)
    || /\/tiktokstudio\/content/.test(location.pathname);
  await Vyral.press(postButton(), job, "filled in. Check it, then press Post.", postButton);
  for (let tries = 1; ; tries++) { // TikTok sometimes refuses the first press; one more try after a pause, like a person would
    const what = await Vyral.waitFor(() => done() ? "done" : failed(), 20 * 60000, "the post to go out");
    if (what === "done") break;
    if (tries >= 2) throw new Error(`TikTok said: ${what}`);
    closeError();
    await Vyral.sleep(15000);
    const again = await Vyral.waitFor(() => postButton() && uploaded() ? postButton() : null, 120000, "the Post button again");
    again.click();
  }
  return null; // TikTok doesn't show the link here: Vyral finds it on your page
});

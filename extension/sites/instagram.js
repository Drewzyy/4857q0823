// Instagram on the web: Create, the video, past the crop and edit steps, the caption, then Share.
Vyral.run(async (job, cfg) => {
  const create = await Vyral.waitFor(() => {
    const icon = document.querySelector('svg[aria-label="New post"], svg[aria-label="Create"]');
    return icon ? icon.closest('a, div[role="button"], span[role="link"], div[role="link"]') || icon : null;
  }, 60000, "the Create button");
  await Vyral.click(create);
  await Vyral.sleep(1500);
  { const p = Vyral.findButton(/^post$/i); if (p) await Vyral.click(p); } // newer menus ask Post or Live
  const input = await Vyral.waitFor(() => document.querySelector('div[role="dialog"] input[type="file"], form input[type="file"]'), 60000, "the upload box");
  Vyral.putFile(input, await Vyral.video(job));
  await Vyral.sleep(2500);
  { const ok = Vyral.findButton(/^ok$/i); if (ok) await Vyral.click(ok, 800); } // "video posts are now shared as reels"
  for (let i = 0; i < 2; i++) { // crop, then edit
    const next = await Vyral.waitFor(() => Vyral.findButton(/^next$/i), 120000, "the Next button");
    await Vyral.click(next);
    await Vyral.sleep(2000);
  }
  // The caption box is whichever field on screen says "caption" (Instagram has called it "Write a caption" and
  // "Add a caption"); clicked into first, then typed out a character at a time.
  const caption = await Vyral.waitFor(() => Vyral.findField(/caption/i), 60000, "the caption box");
  Vyral.describeScreen();
  await Vyral.click(caption, 1500);
  if (caption.tagName === "TEXTAREA") { caption.value = job.caption; caption.dispatchEvent(new Event("input", { bubbles: true })); }
  else await Vyral.typeSlowly(caption, job.caption || "");
  await Vyral.sleep(1500);
  document.activeElement?.dispatchEvent(new KeyboardEvent("keydown", { key: "Escape", bubbles: true })); // close a hashtag list
  const share = await Vyral.waitFor(() => Vyral.findButton(/^share$/i), 60000, "the Share button");
  await Vyral.verify(caption, job.caption || "");
  await Vyral.press(share, job, "filled in. Check it, then press Share.", () => Vyral.findButton(/^share$/i));
  await Vyral.waitFor(() => /your (reel|post) has been shared|reel shared|post shared/i.test(document.body.innerText), 20 * 60000, "the post to go out");
  return null; // Instagram doesn't show the link here
});

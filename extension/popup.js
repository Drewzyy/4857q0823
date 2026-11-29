async function show() {
  const { enabled, paused, token, last } = await chrome.storage.local.get(["enabled", "paused", "token", "last"]);
  const { job } = await chrome.storage.session.get("job");
  document.getElementById("state").textContent = !token ? "Not set up: open Settings and paste Vyral's bridge token."
    : !enabled ? "Off: turn it on in Settings." : paused ? `Paused: nothing new is posted until you resume${job ? " (the post already started finishes)" : ""}.` : job ? `Posting to ${job.destination?.name || job.platform} now.` : "On: checks for due videos.";
  const pause = document.getElementById("pause");
  pause.textContent = paused ? "Resume" : "Pause";
  pause.style.display = token && enabled ? "" : "none";
  document.getElementById("last").textContent = last ? `${last.text} (${new Date(last.at).toLocaleTimeString()})` : "";
}
document.getElementById("pause").onclick = async () => {
  const { paused } = await chrome.storage.local.get("paused");
  await chrome.storage.local.set({ paused: !paused });
  show();
};
document.getElementById("now").onclick = async () => { await chrome.runtime.sendMessage({ type: "now" }); show(); };
document.getElementById("report").onclick = async () => {
  const s = await chrome.storage.local.get(["log", "enabled", "paused", "address", "label", "status", "last"]);
  const { job } = await chrome.storage.session.get("job");
  const text = [`Vyral Companion ${chrome.runtime.getManifest().version}`, navigator.userAgent,
    `on: ${!!s.enabled}, paused: ${!!s.paused}, address: ${s.address || "default"}, profile: ${s.label || "-"}`,
    `signed in: ${JSON.stringify(s.status || {})}`, `posting now: ${job ? job.platform + " " + job.output_id : "nothing"}`,
    `last: ${s.last ? s.last.text : "-"}`, "", ...(s.log || [])].join("\n"); // never the token
  await navigator.clipboard.writeText(text);
  document.getElementById("report").textContent = "Copied: paste it to Claude";
};
document.getElementById("options").onclick = () => chrome.runtime.openOptionsPage();
show();
watchAccounts(document.getElementById("accounts"), true);

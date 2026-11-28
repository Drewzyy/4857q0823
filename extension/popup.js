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
document.getElementById("options").onclick = () => chrome.runtime.openOptionsPage();
show();
watchAccounts(document.getElementById("accounts"), true);

import { Link } from "react-router-dom";
import { useQuery, useQueryClient } from "@tanstack/react-query";
import { AlertTriangle, ArrowRight, Bell, Chrome, Eye, HardDrive } from "lucide-react";
import { api, type Dashboard as DashboardT } from "../lib/api";
import { bytes, ErrorNote, Loading, PlatformBadge, relTime, Toggle, useToast } from "../components/ui";

function Stat({ label, value, sub, to, accent }: { label: string; value: number; sub?: string; to?: string; accent?: boolean }) {
  const body = (
    <div className="card stat" style={{ height: "100%", borderColor: accent && value ? "rgba(139,92,246,.45)" : undefined }}>
      <div className="label">{label}</div>
      <div className="value" style={{ color: accent && value ? "var(--accent-hi)" : undefined }}>{value.toLocaleString()}</div>
      {sub && <div className="sub">{sub}</div>}
    </div>
  );
  return to ? <Link to={to} style={{ textDecoration: "none", color: "inherit" }}>{body}</Link> : body;
}

// What a watched account did with its last week of posts, in plain words: what was found and why nothing was made.
function found(r: DashboardT["sources"][number]): string {
  const c = r.counts, made = c.ready ?? 0, busy = (c.new ?? 0) + (c.processing ?? 0);
  if (!r.found) return "No new posts this week";
  return [`${r.found} new post${r.found === 1 ? "" : "s"}`, made && `${made} made into clips`, busy && `${busy} in progress`].filter(Boolean).join(", ");
}

function SourceRow({ r }: { r: DashboardT["sources"][number] }) {
  const paused = r.monitoring !== "active";
  return (
    <div className="list-row small" style={{ alignItems: "flex-start", flexWrap: "wrap" }}>
      <PlatformBadge platform={r.platform} />
      <div style={{ flex: 1, minWidth: 220 }}>
        <div className="row" style={{ gap: 8 }}><strong>@{r.username}</strong>
          {paused && <span className="pill nodot">Paused</span>}
          {!r.pages && <Link to="/destinations" className="pill warn nodot" title="No enabled page takes this account's clips">No page gets its clips</Link>}</div>
        <div className="muted">{found(r)}</div>
        {r.why.map((w) => <div key={w.reason} className="faint">{w.count > 1 ? `${w.count} x ` : ""}{w.reason}</div>)}
        {r.error && <div style={{ color: "#ff8a8d" }}>{r.error}</div>}
      </div>
      <div className="faint" style={{ textAlign: "right" }}>
        <div>Checked {relTime(r.last_checked)}</div>
        {!paused && r.next_check && <div>Next {relTime(r.next_check)}</div>}
      </div>
    </div>
  );
}

export default function Dashboard() {
  const qc = useQueryClient();
  const toast = useToast();
  const { data: d, error, isLoading } = useQuery({ queryKey: ["dashboard"], queryFn: api.dashboard, refetchInterval: 5_000 });
  const notif = useQuery({ queryKey: ["notifications"], queryFn: api.notifications });
  const needs = useQuery({ queryKey: ["needs-you"], queryFn: api.needsYou, refetchInterval: 10_000 });
  const ext = useQuery({ queryKey: ["companion"], queryFn: api.companion, refetchInterval: 10_000 });
  if (isLoading) return <div className="page"><Loading /></div>;
  if (!d) return <div className="page"><ErrorNote error={error} /></div>;
  const a = d.accounts, p = d.pipeline, m = d.monitoring, t = d.today;
  const usedPct = d.storage.disk_total_bytes ? (1 - d.storage.disk_free_bytes / d.storage.disk_total_bytes) * 100 : 0;
  const setupDone = a.sources_total > 0 && a.destinations_total > 0;
  const toggle = async (enabled: boolean) => {
    try { await api.saveSettings({ monitoring: { enabled } }); qc.invalidateQueries({ queryKey: ["dashboard"] }); }
    catch (e) { toast("err", e instanceof Error ? e.message : String(e)); }
  };

  return (
    <div className="page">
      <div className="page-head"><div><h1>Dashboard</h1><p>Vyral keeps watching your source accounts and making clips as long as it's running, even with this window closed.</p></div>
        <label className="row small" style={{ gap: 8 }}><span className={`pill ${m.enabled ? "ok" : "warn"}`}>{m.enabled ? "Monitoring on" : "Monitoring paused"}</span>
          <Toggle label="Monitoring" checked={m.enabled} onChange={toggle} /></label></div>

      {!m.enabled && <div className="banner warn" style={{ marginBottom: 14 }}><AlertTriangle size={16} /><span>Monitoring is paused, so no new clips are made. Turn it on at the top right.</span></div>}
      {d.offline && <div className="banner warn" style={{ marginBottom: 14 }}><AlertTriangle size={16} /><span>No internet connection. Checks and clips wait and carry on by themselves when it's back.</span></div>}

      {!setupDone && (
        <div className="card" style={{ marginBottom: 14 }}>
          <h2>Set up in 3 steps</h2>
          <div className="grid cols-3" style={{ marginTop: 12 }}>
            {[["1", "Add streamers", "Each streamer with their Twitch, YouTube or Kick channel, and any clipping accounts to watch.", "/sources", a.sources_total > 0],
              ["2", "Add your pages", "Each page picks whose clips it gets. That's all the wiring there is.", "/destinations", a.destinations_total > 0],
              ["3", "Discord pings", "Optional: get notified.", "/settings?tab=notifications", !!notif.data?.configured]].map(([n, title, s, to, done]) => (
              <Link key={String(n)} to={String(to)} className="card" style={{ background: "var(--card-2)", color: "inherit", textDecoration: "none" }}>
                <div className="row"><span className={`pill ${done ? "ok" : "accent"} nodot`}>{done ? "Done" : String(n)}</span><strong>{title}</strong><span className="spacer" /><ArrowRight size={14} /></div>
                <p className="muted small" style={{ marginTop: 6 }}>{s}</p>
              </Link>
            ))}
          </div>
        </div>
      )}

      {needs.data && needs.data.length > 0 && (
        <div className="card" style={{ marginBottom: 14 }}><h2 style={{ marginBottom: 6 }}>Needs your attention</h2>
          {needs.data.map((n) => (
            <Link key={n.kind} to={n.link} className="list-row small" style={{ color: "inherit" }}>
              <AlertTriangle size={14} color={n.kind === "upload" ? "var(--accent-hi)" : "var(--warn)"} />
              <span>{n.title}</span><span className="spacer" /><span className="btn sm ghost">Open</span>
            </Link>
          ))}</div>
      )}

      <div className="grid cols-4">
        <Stat label="Clips made today" value={t.clips_made} sub={`${p.in_progress} being made now`} to="/ready" />
        <Stat label="Ready to upload" value={p.ready_to_upload} sub={`${t.waiting_review} waiting for your review`} to="/ready" accent />
        <Stat label="Posted today" value={t.posted} sub={`${p.uploaded} posted in total`} to="/ready" />
        <Stat label="Need attention" value={p.needs_attention} sub="Posts that couldn't become clips (7 days)" to="/activity" />
      </div>

      <div className="card" style={{ marginTop: 14 }}>
        <div className="card-head"><div className="row"><Eye size={16} /><h2>Source accounts</h2></div>
          <span className="small faint">Checked every {m.interval_minutes} minutes. Last week's posts and what became of them.</span></div>
        {d.sources.length === 0 ? <p className="muted small">No watched accounts yet. <Link to="/sources">Add a streamer</Link>.</p> : d.sources.map((r) => <SourceRow key={r.id} r={r} />)}
      </div>

      <div className="grid cols-2" style={{ marginTop: 14 }}>
        <div className="stack">
          <div className="card">
            <div className="card-head"><div className="row"><Chrome size={16} /><h2>Browser extension</h2></div>
              <span className={`pill ${ext.data?.connected ? "ok" : "warn"}`}>{ext.data?.connected ? "Connected" : "Not connected"}</span></div>
            <p className="small muted" style={{ margin: 0 }}>{ext.data?.connected
              ? `Posting for you. Last seen ${relTime(ext.data.last_seen)}.`
              : "Open Chrome with the Vyral extension to post approved videos for you."} <Link to="/settings">Settings</Link></p>
            <h3 style={{ margin: "12px 0 4px" }}>Next posts</h3>
            {d.next_posts.length === 0 ? <p className="small faint" style={{ margin: 0 }}>Nothing approved is waiting to post.</p> : d.next_posts.map((n) => (
              <div key={n.output_id} className="list-row small"><PlatformBadge platform={n.platform} /><span className="ellipsis">{n.page}: {n.title}</span>
                <span className="spacer" /><span className="faint">{relTime(n.at)}</span></div>))}
          </div>

          <div className="card">
            <h2 style={{ marginBottom: 6 }}>Recent errors</h2>
            {d.errors.length === 0 ? <p className="small faint" style={{ margin: 0 }}>No errors in the last 7 days.</p> : d.errors.map((e) => (
              <Link key={e.id} to="/activity" className="list-row small" style={{ color: "inherit", alignItems: "flex-start" }}>
                <AlertTriangle size={14} color="var(--warn)" /><span style={{ flex: 1 }}>{e.source ? `@${e.source}: ` : ""}{e.detail}</span><span className="faint">{relTime(e.at)}</span></Link>))}
            {m.errors > 0 && <Link to="/sources" className="small" style={{ color: "#ff8a8d" }}>{m.errors} account{m.errors === 1 ? "" : "s"} couldn't be checked</Link>}
          </div>
        </div>

        <div className="stack">
          <div className="card">
            <div className="card-head"><div className="row"><Bell size={16} /><h2>Alerts</h2></div></div>
            <div className="list-row small"><span className="muted">Discord</span><span className="spacer" />
              {notif.data?.configured ? <span className="pill ok">Connected</span> : <Link to="/settings?tab=notifications">Set up</Link>}</div>
            <div className="list-row small"><span className="muted">Last check</span><span className="spacer" />{relTime(m.last_check)}</div>
          </div>
          <div className="card">
            <div className="card-head"><div className="row"><HardDrive size={16} /><h2>Storage</h2></div><span className="small faint">{bytes(d.storage.used_bytes)} used by Vyral</span></div>
            <div className="bar" aria-label="Disk usage"><div style={{ width: `${usedPct}%` }} /></div>
            <div className="row small muted" style={{ marginTop: 8 }}><span>{bytes(d.storage.disk_free_bytes)} free of {bytes(d.storage.disk_total_bytes)}</span><span className="spacer" />
              <span>Clips auto-delete after {m.retention_days} days</span></div>
          </div>
        </div>
      </div>
    </div>
  );
}

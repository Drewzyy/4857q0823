// Typed client for the local backend. Every request carries the per-launch app token.

export type Platform = "tiktok" | "youtube" | "instagram" | "facebook" | "twitch" | "kick";

export interface Creator { id: number; name: string; color: string; notes: string; vod_channels: string[]; clip_permission: boolean; sources?: number; destinations?: number }
export interface CaptionRules { hashtags: string[]; mention: string[]; extra: string; notes: string }
export interface StreamerT {
  kind: ClipKind; rules: CaptionRules;
  id: number; name: string; color: string; links: string[]; destination_ids: number[]; watching: boolean;
  channels: { id: number; platform: Platform; username: string; monitoring: "active" | "paused"; last_check: string | null; next_check: string | null; error: string | null }[];
  posts: number; clips: number;
}
export interface Folder { id: number; name: string; sources?: number }

export interface Source {
  id: number; platform: Platform; username: string; display_name: string; profile_url: string; avatar_url: string | null;
  monitoring: "active" | "paused"; notes: string; creator: Creator | null; creators: Creator[]; folder: Folder | null; clip_uploads?: boolean;
  last_synced_at: string | null; next_check_at: string | null;
  last_error: string | null; watching_supported: boolean; baseline_done: boolean; created_at: string;
  page_count: number; pages: { id: number; platform: string; handle: string; display_name: string }[]; videos_discovered: number | null; videos_analyzed: number | null;
}

export type FontKey = "montserrat" | "anton" | "bebas" | "poppins";
export interface TextStyle { enabled: boolean; font: FontKey; size: number; color: string; outline_color: string; outline: number; all_caps: boolean; y_percent: number }
export interface Overlay { title: TextStyle & { duration: number }; captions: TextStyle & { words_per_caption: number }; signature_emoji?: string }
export interface SoundT { name: string; label: string; use: string; seconds: number; mine: boolean }
export interface SoundEditT { name: string; at: number; volume: number }
export type ClipKind = "regular" | "gaming" | "podcast";
export interface DestinationSettings {
  content_kinds: ClipKind[]; auto_post: boolean; daily_cap: number; feeds_from?: number[]; top_percent?: number;
  overlay: Overlay;
  default_caption: string; hashtags: string[];
  format: { aspect: "9:16" | "16:9" | "1:1"; resolution: string; fps: number; codec: "h264" | "h265"; bitrate_mbps: number };
}
export interface Destination {
  id: number; platform: Platform; external_id: string | null; handle: string; display_name: string; avatar_url: string | null;
  creator: Creator | null; creator_ids: number[]; settings: DestinationSettings; enabled: boolean;
  status: "manual"; created_at: string;
}


export interface Dashboard {
  accounts: { sources_total: number; sources_monitoring: number; destinations_total: number; creators: number };
  pipeline: { posts_detected: number; in_progress: number; needs_attention: number; ready_to_upload: number; uploaded: number; clips_made: number };
  monitoring: { enabled: boolean; interval_minutes: number; watching: number; last_check: string | null; errors: number; retention_days: number };
  storage: { data_dir: string; used_bytes: number; disk_free_bytes: number; disk_total_bytes: number };
  secret_backend: string;
  today: { clips_made: number; waiting_review: number; posted: number };
  offline: boolean;
  sources: {
    id: number; platform: string; username: string; monitoring: "active" | "paused"; last_checked: string | null; next_check: string | null; error: string | null;
    pages: number; found: number; counts: Record<string, number>; why: { reason: string; count: number }[];
  }[];
  next_posts: { output_id: number; title: string; page: string; platform: string; at: string }[];
  errors: { id: number; at: string; status: string; detail: string; source: string | null }[];
}

export interface AppSettings {
  captions: { accuracy: "fast" | "accurate" | "best"; language: string; fixes: string[] };
  monitoring: { enabled: boolean; interval_minutes: number; streams_to_search: number; max_clip_seconds: number; twitch_min_views: number; twitch_clips_per_check: number };
  storage: { retention_days: number; save_folder: string; media_folder: string };
  processing: { max_concurrent_jobs: number; cut_dead_air: boolean; hardware_encoding: boolean; viral_preedit: boolean; sound_effects: "off" | "auto"; auto_sound: string; hook_first: boolean };
  intake: { clipboard: boolean };
  safety: { banned_words: string[]; banned_scenes: string[]; banned_games: string[] };
  dropbox: { auto_upload: boolean; folder: string; app_key: string };
  obsidian: { vault: string };
  posting: { auto_post_kill_switch: boolean; open_sites_on_start: boolean; chrome_profiles: string[]; mcp_enabled: boolean; mcp_host: string; mcp_port: number; min_virality: number; spacing_minutes: number; per_streamer_day: number; post_from: number; post_until: number };
}
export interface PhoneReview { link: string | null; on_tailscale: boolean; bridge_host: string; tailscale_ip: string | null; bridge_on: boolean }
export interface Bridge { mcp: { running: boolean; port: number | null; error: string | null; enabled: boolean; url: string; host: string; token: string } }
export interface RefPost {
  queue_position?: number | null;
  id: number; platform: string; url: string; title: string; thumbnail_url: string | null; posted_at: string | null;
  status: "new" | "processing" | "ready" | "no_match" | "needs_setup" | "failed" | "baseline" | "duplicate"; status_detail: string;
  source: { id: number; username: string } | null; creator: { id: number; name: string; color: string } | null;
  vod_url: string | null; vod_start: number | null; vod_end: number | null; match_confidence: number | null;
  views: number | null; likes: number | null; created_at: string; updated_at: string;
}
export interface ClipOutputT {
  id: number; platform: Platform; title: string; description: string; status: "ready" | "uploaded" | "expired";
  destination: { id: number; display_name: string; handle: string } | null;
  width: number | null; height: number | null; fps: number | null; size_bytes: number | null; available: boolean; has_thumbnail: boolean; uploaded_at: string | null;
  video_title: string; overlay: Overlay; post_url: string | null; render_state: "ready" | "rendering" | "failed"; render_error: string | null; version: string | null;
  review: "pending" | "approved" | "rejected"; review_note: string; reviewed_by: string;
  quality: { status: "pass" | "fail"; problems: string[] } | null;
  dropbox: DropboxUploadT | null;
}
export interface DropboxUploadT { id: number; status: "queued" | "uploading" | "uploaded" | "failed"; path: string | null; error: string | null; progress: number | null; next_try_at: string | null; uploaded_at: string | null }
export interface PostedRow {
  output_id: number; clip_id: number; clip_title: string; platform: string; page: string; post_url: string | null; url: string;
  status: "verified" | "unverified" | "failed"; reason?: string; by?: string; at: string; posted_by?: string | null;
}
export interface Tuned {
  best: Record<string, boolean | number>; posts?: number; updated: string | null; min_posts: number; names: Record<string, string>;
  results: Record<string, Record<string, { posts: number; lift: number | null }>>;
}
export interface StyleFeatures { length: number; hook: number; cuts_per_min: number; layout: string; captions: boolean; headline: number; sfx: number; sound?: string | null; zooms?: number }
export interface StyleView {
  needed: number;
  examples: { url: string; at: string; features: StyleFeatures | null; error: string | null; views?: number | null }[];
  profile: { examples: number; length: number; length_low: number; length_high: number; hook_rate: number; hook_seconds: number; cuts_per_min: number;
    layout: string; layouts: Record<string, number>; captions_rate: number; headline_rate: number; headline_seconds: number; sfx_rate: number; sound?: string | null; zoom_rate?: number;
    peak_share?: number | null; tail?: number | null; hashtags?: string[]; songs?: string[] } | null;
}
export interface CompanionAccount {
  id: number; platform: "tiktok" | "instagram" | "youtube"; site: string; handle: string; display_name: string; upload_page: string;
  light: "green" | "amber" | "grey"; text: string; seen: { at: string | null } | null; posts_from: string | null;
}
export interface CompanionProfile {
  id: string; label: string; version: string | null; enabled: boolean; last_seen: string;
  accounts: { id: number; light: "green" | "amber" | "grey"; text: string }[];
}
export interface CompanionStatus {
  connected: boolean; last_seen: string | null; version: string | null; enabled: boolean; bundled_version: string | null;
  folder: string | null; accounts: CompanionAccount[]; profiles: CompanionProfile[];
  chrome_profiles: { dir: string; name: string; open: boolean }[];
}

export interface Learned {
  min_seconds: number; max_seconds: number; min_words: number; setup_words: number; min_score: number;
  history: { at: string; note: string; clip_id: number | null; changed: Record<string, [number, number]> }[];
  your_reviews?: number; auto_after?: number;
}
export interface DropboxState {
  connected: boolean; needs_reconnect: boolean; account: string | null; error: string | null; connect_error: string | null; connecting: boolean; app_key_set: boolean; redirect_uri: string;
  counts: { queued: number; uploading: number; uploaded: number; failed: number };
}
export interface ObsidianState {
  connected: boolean; vault: string; name: string | null; notes: number; synced: string | null; error: string | null; warnings: string[];
  rules: Record<string, Record<string, boolean | number | string>>;
}
export interface LongformMoment { start: number; end: number; peak: number; score: number; why: string[]; text: string; clip_id?: number; tier?: string | null; clip_title?: string | null }
export interface LongformT {
  id: number; url: string | null; is_file: boolean; title: string; creator: { id: number; name: string } | null; clips_wanted: number;
  status: "new" | "processing" | "ready" | "failed"; status_detail: string; duration: number | null; created_at: string; moments: LongformMoment[];
}
export type CampaignPlatform = "tiktok" | "instagram" | "youtube" | "x";
export interface ClipRules { min_seconds: number; max_seconds: number; overlay_mentions: string[]; language: string; no_logos: boolean; focus_creator: boolean }
export interface CampaignFields {
  name: string; tag: string; creator_id: number | null; status: "live" | "ended"; pool: string; min_views: number; platforms: CampaignPlatform[];
  audience: string; footage_from: string | null; ends_at: string | null; required_hashtags: string[]; must_mention: string[]; keywords: string[];
  join_url: string; discord_url: string; guidelines_url: string; submit_within_minutes: number | null; destination_ids: number[]; rules: string; clip_rules: ClipRules;
}
export interface CampaignT extends Omit<CampaignFields, "creator_id"> { id: number; creator: { id: number; name: string } | null; views: number }
export interface CampaignPage { output_id: number; platform: Platform; page: string | null; post_url: string | null; qualifies: boolean; reasons: string[]; views: number | null }
export interface CampaignClips {
  clips: { clip_id: number; title: string; added_by: "auto" | "you"; outputs: CampaignPage[] }[];
  suggested: { clip_id: number; title: string; created_at: string }[];
}
export interface GradeT { score: number; tier: "S" | "A" | "B" | "C" | "D"; parts: { name: string; points: number; max: number; note: string }[]; tips: string[] }
export interface SafetyT {
  status: "pass" | "review" | "fail"; not_checked: string[];
  flags: { category: string; level: "fail" | "review"; reason: string; at: number | null; confidence: number }[];
}
export interface ClipT {
  id: number; title: string; status: string; created_at: string; expires_at: string;
  creator: { id: number; name: string; color: string } | null; vod_url: string | null; vod_start: number | null; vod_end: number | null;
  stream_date: string | null; captions_text: string; has_captions: boolean; captions_note: string; editable: boolean;
  reference: RefPost | null; outputs: ClipOutputT[]; grade: GradeT | null; safety: SafetyT | null;
  content: { kind: "gaming" | "podcast" | "irl" | "chatting"; confidence: number; why: string[] } | null;
}
export interface TextOverlayT { text: string; start: number; end: number; y_percent: number; size: number; color: string; font: FontKey; all_caps: boolean; outline: number; box?: boolean; headline?: boolean }
export interface LayerT { media_id: number; start: number; end: number; x: number; y: number; width: number }
export interface MediaItemT { id: number; name: string; kind: "video" | "image" | "audio"; width: number | null; height: number | null; duration: number | null; available: boolean }
export interface PresetData { texts: TextOverlayT[]; layers: LayerT[]; bottom_media: number | null }
export interface PresetT { id: number; name: string; data: PresetData }
export interface ClipEditT { start: number; end: number; video_height: number; zoom: number; pan_x: number; pan_y: number; speed: number; layout: "normal" | "stacked" | "split" | "face"; cam: number[] | null; bottom_media: number | null; cut_dead_air: boolean; gaps: number[][]; cuts: number[][]; thumb_at: number | null; layers: LayerT[]; texts: TextOverlayT[]; hide_title?: boolean; preedited?: boolean; sounds: SoundEditT[]; hook?: number[] | null; punch?: number[] | null }
export interface EditorData {
  id: number; title: string; section_duration: number; original_start: number; original_duration: number;
  edit: ClipEditT; default_video_height: number; creator: { id: number; name: string; facecam: number[] | null } | null; grade: GradeT | null; words: { start: number; end: number; text: string }[]; outputs: ClipOutputT[];
}
export interface DiscordInbox { configured: boolean; channel_id: string | null; channel_name: string | null; server: string | null; bot: string | null; last_error: string | null; last_checked: number | null; last_unrecognized: string | null }
export type Priority = "low" | "normal" | "high" | "urgent";
export interface NotifyCategory { key: string; label: string; enabled: boolean; own_webhook_hint: string | null }
export interface NotifyState {
  configured: boolean; webhook_hint: string | null; categories: NotifyCategory[];
  min_priority: Priority; quiet_start: string | null; quiet_end: string | null;
}
export interface VyralEvent { id: number; ts: string; category: string; priority: Priority; title: string; body: string; link: string | null; delivery: string; delivery_error: string | null }
export interface NeedsYou { kind: string; count: number; title: string; link: string }

export interface AppUpdate {
  available: boolean; state: "idle" | "checking" | "none" | "downloading" | "ready" | "installing" | "error";
  current: string; version: string | null; notes: string; error: string | null; progress: number | null; checked_at: string | null;
  check_requested: boolean; install_requested: boolean; busy: boolean;
}

export interface Totals { views: number | null; likes: number | null; comments: number | null; shares: number | null; engagement_rate: number | null; avg_views: number | null }
export interface GroupRow extends Totals { key: string | number | null; label: string; posts: number; tracked: number }
export interface Analytics {
  range_days: number; clips_made: number; uploaded: number; tracked: number; totals: Totals;
  untracked: { output_id: number; title: string; platform: Platform; has_link: boolean }[];
  by_platform: GroupRow[]; by_creator: GroupRow[]; by_destination: GroupRow[]; by_length: GroupRow[];
  top: { output_id: number; title: string; platform: Platform; post_url: string | null; destination: string | null; duration: number | null;
    uploaded_at: string; views: number | null; likes: number | null; comments: number | null; shares: number | null; updated: string }[];
  timeline: { day: string; posts: number; views: number }[];
}

export interface Health { ok: boolean; version: string; secret_backend: string; worker_running: boolean; desktop_mode: boolean; ffmpeg: boolean }
export interface AuditEntry { id: number; ts: string; action: string; entity: string; entity_id: string; details: Record<string, unknown> }

export class ApiError extends Error {
  constructor(public status: number, public code: string, message: string) { super(message); }
}

function token(): string {
  const meta = document.querySelector('meta[name="clippr-token"]') as HTMLMetaElement | null;
  return meta?.content || (import.meta.env.VITE_CLIPPR_TOKEN as string | undefined) || "";
}

async function request<T>(method: string, path: string, body?: unknown): Promise<T> {
  const headers: Record<string, string> = { "X-Clippr-Token": token() };
  let payload: BodyInit | undefined;
  if (body instanceof FormData) payload = body;
  else if (body !== undefined) { headers["Content-Type"] = "application/json"; payload = JSON.stringify(body); }
  let res: Response;
  try {
    res = await fetch(`/api${path}`, { method, headers, body: payload });
  } catch {
    throw new ApiError(0, "offline", "Can't reach the Vyral background service. It may be restarting.");
  }
  if (res.status === 204) return undefined as T;
  const data = await res.json().catch(() => null);
  if (!res.ok) throw new ApiError(res.status, data?.error?.code ?? "error", data?.error?.message ?? `Request failed (${res.status})`);
  return data as T;
}

const qs = (p: Record<string, string | number | undefined | null>) => {
  const e = Object.entries(p).filter(([, v]) => v !== undefined && v !== null && v !== "");
  return e.length ? "?" + new URLSearchParams(e.map(([k, v]) => [k, String(v)])).toString() : "";
};

export const api = {
  health: () => request<Health>("GET", "/health"),
  dashboard: () => request<Dashboard>("GET", "/dashboard"),
  streamers: () => request<StreamerT[]>("GET", "/streamers"),
  addStreamer: (b: { name: string; links: string[]; destination_ids: number[]; permission: boolean; kind: ClipKind; rules: CaptionRules }) => request<StreamerT>("POST", "/streamers", b),
  updateStreamer: (id: number, b: Partial<{ name: string; links: string[]; destination_ids: number[]; watching: boolean; kind: ClipKind; rules: CaptionRules }>) => request<StreamerT>("PATCH", `/streamers/${id}`, b),
  removeStreamer: (id: number) => request<void>("DELETE", `/streamers/${id}`),
  creators: () => request<Creator[]>("GET", "/creators"),
  setStreamer: (clipId: number, creatorId: number) => request<{ streamer: string; pages_added: number; pages_removed: number }>("POST", `/clips/${clipId}/streamer`, { creator_id: creatorId }),
  setCreatorFacecam: (id: number, cam: number[] | null) => request<Creator>("PUT", `/creators/${id}/facecam`, { cam }),
  createFolder: (name: string) => request<Folder>("POST", "/folders", { name }),
  deleteFolder: (id: number) => request<void>("DELETE", `/folders/${id}`),
  sources: (f: { q?: string; creator_id?: number | null; folder_id?: number | null; monitoring?: string; platform?: string } = {}) =>
    request<Source[]>("GET", "/sources" + qs(f)),
  updateSource: (id: number, b: Partial<{ creator_id: number | null; creator_ids: number[]; folder_id: number | null; monitoring: string; notes: string; clip_uploads: boolean }>) =>
    request<Source>("PATCH", `/sources/${id}`, b),
  deleteSource: (id: number) => request<void>("DELETE", `/sources/${id}`),
  destinations: () => request<Destination[]>("GET", "/destinations"),
  addDestination: (b: { platform: Platform; display_name: string; handle?: string; creator_ids?: number[] }) => request<Destination>("POST", "/destinations", b),
  updateDestination: (id: number, b: Partial<{ display_name: string; handle: string; creator_ids: number[]; enabled: boolean; settings: Partial<DestinationSettings> }>) =>
    request<Destination>("PATCH", `/destinations/${id}`, b),
  deleteDestination: (id: number) => request<void>("DELETE", `/destinations/${id}`),
  settings: () => request<AppSettings>("GET", "/settings"),
  bridge: () => request<Bridge>("GET", "/bridge"),
  storageLocation: () => request<{ data_dir: string; disk_free_bytes: number; pending: string | null; error: string | null; env_override: boolean }>("GET", "/storage/location"),
  moveData: (path: string) => request<{ ok: true; path: string }>("POST", "/storage/move", { path }),
  pickFolder: () => request<{ path: string | null }>("POST", "/pick-folder"),
  phone: () => request<PhoneReview>("GET", "/phone"),
  newPhoneLink: () => request<PhoneReview>("POST", "/phone/new"),
  revokePhoneLink: () => request<PhoneReview>("DELETE", "/phone"),
  sendPhoneLink: () => request<{ ok: true }>("POST", "/phone/discord"),
  restartBridge: () => request<Bridge["mcp"]>("POST", "/bridge/restart"),
  review: (oid: number, b: { decision: "approve" | "reject"; reason?: string; watched?: boolean; caption?: string }) =>
    request<{ review: string; message: string | null }>("POST", `/outputs/${oid}/review`, b),
  addPage: (clipId: number, destination_id: number) => request<{ output_id: number; added: boolean }>("POST", `/clips/${clipId}/pages`, { destination_id }),
  removePage: (clipId: number, destId: number) => request<{ removed: number }>("DELETE", `/clips/${clipId}/pages/${destId}`),
  saveSettings: (b: Partial<{ [K in keyof AppSettings]: Partial<AppSettings[K]> }>) => request<AppSettings>("PUT", "/settings", b),
  audit: () => request<AuditEntry[]>("GET", "/audit"),
  clips: (status: "ready" | "uploaded" | "expired" | "all") => request<ClipT[]>("GET", `/clips?status=${status}`),
  updateOutput: (id: number, b: Partial<{ title: string; description: string; status: "ready" | "uploaded" }>) => request<ClipOutputT>("PATCH", `/outputs/${id}`, b),
  saveOutput: (id: number) => request<{ path: string }>("POST", `/outputs/${id}/save`),
  deleteClip: (id: number) => request<void>("DELETE", `/clips/${id}`),
  thumbUrl: (id: number, download = false, version?: string | null) =>
    `/api/media/outputs/${id}/thumbnail?t=${encodeURIComponent(token())}${download ? "&download=true" : ""}${version ? `&v=${encodeURIComponent(version)}` : ""}`,
  mediaUrl: (id: number, download = false, version?: string | null) =>
    `/api/media/outputs/${id}?t=${encodeURIComponent(token())}${download ? "&download=true" : ""}${version ? `&v=${encodeURIComponent(version)}` : ""}`,
  editVideoText: (id: number, b: { video_title?: string; overlay?: Partial<Overlay>; apply_style_to_all?: boolean }) => request<ClipOutputT>("PATCH", `/outputs/${id}/video`, b),
  editCaptions: (clipId: number, text: string) => request<{ captions_text: string; rendering: number }>("PATCH", `/clips/${clipId}/captions`, { text }),
  editor: (clipId: number) => request<EditorData>("GET", `/clips/${clipId}/editor`),
  saveEdit: (clipId: number, e: ClipEditT) => request<{ rendering: number }>("PUT", `/clips/${clipId}/edit`, e),
  longform: () => request<LongformT[]>("GET", "/longform"),
  addLongform: (b: { url: string; creator_id: number | null; clips_wanted: number }) => request<LongformT>("POST", "/longform", b),
  uploadLongform: (file: File, creator_id: number | null, clips_wanted: number) => {
    const fd = new FormData(); fd.append("file", file); fd.append("clips_wanted", String(clips_wanted));
    if (creator_id) fd.append("creator_id", String(creator_id));
    return request<LongformT>("POST", "/longform/upload", fd);
  },
  retryLongform: (id: number) => request<LongformT>("POST", `/longform/${id}/retry`),
  removeLongform: (id: number) => request<void>("DELETE", `/longform/${id}`),
  campaigns: (q: string) => request<CampaignT[]>("GET", "/campaigns" + qs({ q })),
  parseCampaign: (text: string) => request<Partial<CampaignFields> & { creator: string; other_rules?: string[] }>("POST", "/campaigns/parse", { text }),
  addCampaign: (b: CampaignFields) => request<CampaignT>("POST", "/campaigns", b),
  updateCampaign: (id: number, b: CampaignFields) => request<CampaignT>("PATCH", `/campaigns/${id}`, b),
  removeCampaign: (id: number) => request<void>("DELETE", `/campaigns/${id}`),
  applyCampaignRules: (id: number) => request<CaptionRules>("POST", `/campaigns/${id}/apply-rules`),
  campaignClips: (id: number) => request<CampaignClips>("GET", `/campaigns/${id}/clips`),
  linkCampaignClip: (id: number, clip_id: number) => request<{ ok: boolean }>("POST", `/campaigns/${id}/clips`, { clip_id }),
  unlinkCampaignClip: (id: number, clip_id: number) => request<void>("DELETE", `/campaigns/${id}/clips/${clip_id}`),
  library: () => request<MediaItemT[]>("GET", "/library"),
  addToLibrary: (file: File) => { const fd = new FormData(); fd.append("file", file); return request<MediaItemT>("POST", "/library", fd); },
  removeFromLibrary: (id: number) => request<void>("DELETE", `/library/${id}`),
  sounds: () => request<SoundT[]>("GET", "/sounds"),
  soundUrl: (name: string) => name.startsWith("lib:") ? `/api/media/library/${name.slice(4)}?t=${encodeURIComponent(token())}`
    : `/api/media/sounds/${encodeURIComponent(name)}?t=${encodeURIComponent(token())}`,
  libraryUrl: (id: number) => `/api/media/library/${id}?t=${encodeURIComponent(token())}`,
  presets: () => request<PresetT[]>("GET", "/presets"),
  addPreset: (name: string, data: PresetData) => request<PresetT>("POST", "/presets", { name, data }),
  updatePreset: (id: number, name: string, data: PresetData) => request<PresetT>("PUT", `/presets/${id}`, { name, data }),
  removePreset: (id: number) => request<void>("DELETE", `/presets/${id}`),
  sourceUrl: (clipId: number) => `/api/media/clips/${clipId}/source?t=${encodeURIComponent(token())}`,
  references: () => request<RefPost[]>("GET", "/references"),
  intake: (text: string, creator_id: number | null = null) => request<{ queued: number; ignored: number }>("POST", "/intake", { text, creator_id }),
  addReference: (b: { url: string; creator_id?: number | null; source_id?: number | null }) => request<{ id: number }>("POST", "/references", b),
  retryAllReferences: () => request<{ retried: number }>("POST", "/references/retry-all"),
  clearReferences: () => request<{ removed: number }>("POST", "/references/clear"),
  removeReference: (id: number) => request<void>("DELETE", `/references/${id}`),
  stopReference: (id: number) => request<RefPost>("POST", `/references/${id}/stop`),
  retryReference: (id: number, vod_url?: string) => request<RefPost>("POST", `/references/${id}/retry`, { vod_url: vod_url || null }),
  analytics: (f: { days: number; platform?: string; creator_id?: number | null }) => request<Analytics>("GET", "/analytics" + qs(f)),
  setPostLink: (id: number, post_url: string) => request<{ post_url: string; auto: boolean }>("PUT", `/outputs/${id}/post`, { post_url }),
  addMetrics: (id: number, b: { views?: number | null; likes?: number | null; comments?: number | null; shares?: number | null }) =>
    request<{ ok: boolean }>("POST", `/outputs/${id}/metrics`, b),
  appUpdate: () => request<AppUpdate>("GET", "/app-update"),
  checkForUpdates: () => request<AppUpdate>("POST", "/app-update/check"),
  installUpdate: () => request<AppUpdate>("POST", "/app-update/install"),
  checkSource: (id: number) => request<{ queued: boolean }>("POST", `/sources/${id}/check`),
  notifications: () => request<NotifyState>("GET", "/notifications"),
  saveNotifications: (b: Partial<{ webhook_url: string; category_webhooks: Record<string, string>; categories: Record<string, boolean>;
    min_priority: Priority; quiet_start: string; quiet_end: string }>) => request<NotifyState>("PUT", "/notifications", b),
  events: (category?: string) => request<VyralEvent[]>("GET", "/events" + qs({ category, limit: 60 })),
  needsYou: () => request<NeedsYou[]>("GET", "/needs-you"),
  discordInbox: () => request<DiscordInbox>("GET", "/discord-inbox"),
  discordInboxChannels: () => request<{ id: string; name: string; server: string }[]>("GET", "/discord-inbox/channels"),
  setDiscordInbox: (b: { token?: string; channel_id?: string }) => request<DiscordInbox>("PUT", "/discord-inbox", b),
  removeDiscordInbox: () => request<void>("DELETE", "/discord-inbox"),
  clearAllClips: (confirm: string) => request<{ deleted: number }>("POST", "/clips/clear-all", { confirm }),
  clearShortClips: () => request<{ deleted: number; kept_posted: number; under: number }>("POST", "/clips/clear-short"),
  learned: () => request<Learned>("GET", "/learned"),
  style: () => request<StyleView>("GET", "/style"),
  tuned: () => request<Tuned>("GET", "/tuned"),
  companion: () => request<CompanionStatus>("GET", "/companion"),
  companionFolder: () => request<{ folder: string; copied: boolean }>("POST", "/companion/folder"),
  saveExtension: () => request<{ path: string }>("POST", "/companion/extension"),
  resetTuned: () => request<Tuned>("POST", "/tuned/reset"),
  learnStyle: (url: string) => request<{ queued: boolean }>("POST", "/style/learn", { url }),
  forgetStyle: (url?: string) => request<StyleView>("POST", "/style/forget", url ? { url } : undefined),
  applyStyle: () => request<{ queued: boolean }>("POST", "/style/apply"),
  postedHistory: () => request<PostedRow[]>("GET", "/posted"),
  detectPosts: () => request<{ queued: boolean }>("POST", "/posted/detect"),
  resetLearned: () => request<Learned>("POST", "/learned/reset"),
  dropbox: () => request<DropboxState>("GET", "/dropbox"),
  connectDropbox: () => request<{ url: string }>("POST", "/dropbox/connect"),
  disconnectDropbox: () => request<DropboxState>("POST", "/dropbox/disconnect"),
  syncAllToDropbox: () => request<{ queued: number }>("POST", "/dropbox/sync-all"),
  obsidian: () => request<ObsidianState>("GET", "/obsidian"),
  connectObsidian: (path: string) => request<ObsidianState>("POST", "/obsidian/connect", { path }),
  disconnectObsidian: () => request<ObsidianState>("POST", "/obsidian/disconnect"),
  syncObsidian: () => request<ObsidianState>("POST", "/obsidian/sync"),
  retryDropbox: (id: number) => request<{ ok: boolean }>("POST", `/dropbox/uploads/${id}/retry`),
  removeWebhook: () => request<void>("DELETE", "/notifications/webhook"),
  testNotification: (category?: string) => request<{ sent: boolean }>("POST", "/notifications/test", category ? { category } : {}),
};


export const PLATFORM_LABEL: Record<string, string> = {
  tiktok: "TikTok", youtube: "YouTube", instagram: "Instagram", facebook: "Facebook", x: "X", twitch: "Twitch", kick: "Kick",
};

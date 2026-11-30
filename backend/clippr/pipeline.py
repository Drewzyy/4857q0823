"""The automatic loop: watch source accounts -> new post -> find the original stream moment ->
cut it in full quality -> render per destination format -> captions -> Ready to Upload -> Discord.

Every step is a persistent job, so a crash or restart resumes where it left off.
"""
from __future__ import annotations

import json
import logging
import random
import re
import shutil
import time
from itertools import chain

import numpy as np
from datetime import datetime, timedelta, timezone
from pathlib import Path
from typing import Any, Callable

from sqlalchemy.orm import object_session
from sqlalchemy import delete, func, select

from . import campaigns, companion, content, describe, events, files, grade, identify, moments, notify, obsidian, posting, preedit, safety, screen, style, titles, tuner
from .api.system import load_settings
from .audit import audit
from .fetch import MONITORABLE, FetchError, find_long_links, RemotePost, RemoteVod
from .media import deadair, facecam, match, nsfw, onscreen, overlay, quality, sfx
from .media.ffmpeg import FFmpegError, probe, run, scene_cuts
from .media.overlay import Word
from .media.render import Layer, OutputFormat, render, thumbnail
from .media.transcribe import TranscribeError
from .models import AuditLog, Clip, ClipOutput, Creator, DestinationAccount, Job, LongformVideo, MediaItem, MetricSnapshot, ReferenceVideo, Setting, SourceAccount, VodAsset
from .routing import destination_creator_ids, for_kind, pages_for, source_creator_ids
from .schemas import VIDEO_HEIGHT, ClipEdit, OverlaySettings, lenient

log = logging.getLogger("clippr.pipeline")
POSTS_PER_CHECK = 12
LIVE_RETRY_SECONDS = 1800
STREAM_CLIP_PLATFORMS = ("twitch", "kick")  # sources whose posts are viewers' clips of a stream
MAX_STREAMS_SEARCHED = 20  # past this many streams, give up instead of searching on for hours
MAX_UPLOADS_SEARCHED = 30  # a YouTube creator's newest videos checked after their streams
UPLOAD_SEARCH_SECONDS = 900  # time budget for those videos
CHAT_BUDGET = 60.0  # seconds spent reading a stream's chat replay, at most
LIVE_WAITS = 24  # a still-live stream is looked at again every 30 minutes, for up to 12 hours


def now() -> datetime:
    return datetime.now(timezone.utc)


FLOOR = 20.0  # no clip is ever made from less footage than this


class TooShort(Exception):
    """The footage can't make a clip of at least FLOOR seconds."""


class Rejected(TooShort):
    """The finished clip failed the screener or the safety check: it's deleted, never shown."""


class Pipeline:
    def __init__(self, ctx: Any):
        self.ctx = ctx

    # ---------- paths ----------
    @property
    def media(self) -> Path:
        return self.ctx.config.media_dir

    def _dir(self, name: str) -> Path:
        d = self.media / name
        if name == "clips":  # new clips go where the user chose; older ones keep their stored paths
            with self.ctx.db.session() as s:
                if folder := load_settings(s).storage.media_folder:
                    d = Path(folder) / "Vyral clips"
        d.mkdir(parents=True, exist_ok=True)
        return d

    # ---------- monitoring ----------
    def tick(self) -> dict:
        """Runs every minute: queue a check for each account that's due."""
        with self.ctx.db.session() as s:
            st = load_settings(s).monitoring
            if not st.enabled:
                return {"monitoring": "off"}
            due = s.scalars(select(SourceAccount).where(
                SourceAccount.monitoring == "active", SourceAccount.platform.in_(MONITORABLE),
                (SourceAccount.next_check_at.is_(None)) | (SourceAccount.next_check_at <= now()))).unique().all()
            for i, src in enumerate(due):
                # Spread checks out so we never hit a platform with a burst of requests.
                src.next_check_at = now() + timedelta(minutes=st.interval_minutes, seconds=random.randint(0, 90))
                self.ctx.jobs.enqueue("source.check", {"source_id": src.id}, idempotency_key=f"check:{src.id}:{int(now().timestamp() // 60)}",
                                      max_attempts=1, delay=i * random.uniform(4, 10), session=s)
        return {"queued": len(due)}

    def check_source(self, source_id: int) -> dict:
        with self.ctx.db.session() as s:
            src = s.get(SourceAccount, source_id)
            if not src or src.monitoring != "active":
                return {"skipped": True}
            platform, username, profile = src.platform, src.username, src.profile_url
            mon = load_settings(s).monitoring
            interval = mon.interval_minutes
        try:
            uploads = self.check_uploads(source_id) if platform == "youtube" else 0
            try:
                posts = self.ctx.fetcher.recent_posts(platform, username, profile, POSTS_PER_CHECK)
            except FetchError as e:
                if uploads is not None and re.search(r"does not have a shorts tab|no shorts|does not have any videos", str(e), re.I):
                    posts = []  # a channel with full videos and no Shorts: nothing else to check
                else:
                    return self._source_failed(source_id, e, interval)
            return self._take_posts(source_id, platform, username, posts, mon, uploads)
        except Exception as e:  # not just a fetch problem: say so on the account, or the checks fail silently forever
            log.exception("checking source %s failed", source_id)
            return self._source_failed(source_id, e, interval)

    def _source_failed(self, source_id: int, e: Exception, interval: int) -> dict:
        with self.ctx.db.session() as s:
            src = s.get(SourceAccount, source_id)
            if not src:
                return {"error": str(e)}
            src.error_count += 1
            src.last_error = f"Couldn't check this account: {e}"
            # Back off: 2x, 4x, 8x... the normal interval, up to 6 hours.
            src.next_check_at = now() + timedelta(minutes=min(interval * 2 ** src.error_count, 360))
        return {"error": str(e)}

    def _take_posts(self, source_id: int, platform: str, username: str, posts: list, mon, uploads: int | None) -> dict:
        new_refs: list[int] = []
        with self.ctx.db.session() as s:
            src = s.get(SourceAccount, source_id)
            first = not src.baseline_done
            known = set(s.scalars(select(ReferenceVideo.external_id).where(ReferenceVideo.platform == platform,
                                                                            ReferenceVideo.external_id.in_([p.id for p in posts]))))
            fresh = [p for p in posts if p.id not in known]
            if platform in STREAM_CLIP_PLATFORMS:
                # Viewers clip the best moments; take the most-watched few. Clips below the bar aren't stored,
                # so they're looked at again on the next check once more people have seen them.
                fresh = [p for p in fresh if (p.views or 0) >= mon.twitch_min_views][:mon.twitch_clips_per_check]
            else:
                fresh.reverse()  # oldest first
            for p in fresh:  # Twitch: most-watched first, so the best clip of a moment is the one that's made
                # The first successful check only skips what was posted before the account was added,
                # so posts made while earlier checks were failing still get clipped.
                is_new = not first or bool(p.posted_at and p.posted_at > src.created_at)
                ref = self._new_ref(s, src, p, "new" if is_new else "baseline")
                if is_new:
                    new_refs.append(ref.id)
            src.baseline_done, src.last_synced_at, src.last_error, src.error_count = True, now(), None, 0
        for rid in new_refs:
            with self.ctx.db.session() as s:
                r = s.get(ReferenceVideo, rid)
                title, url, thumb = r.title, r.url, r.thumbnail_url
            self.ctx.jobs.enqueue("clip.build", {"reference_id": rid}, idempotency_key=f"build:{rid}", max_attempts=3)  # first: a failed ping must never cost the clip
            try:
                events.emit(self.ctx, "production", f"@{username} posted a new video", body=title[:500], priority="low", link=url,
                            dedupe_key=f"post:{rid}", discord=notify.new_post_message(username, platform, title, url, thumb))
            except Exception:
                log.exception("couldn't announce the new post %s", rid)
        return {"posts_seen": len(posts), "new": len(new_refs), "baseline": first, "uploads": uploads or 0}

    def check_uploads(self, source_id: int) -> int | None:
        """A YouTube channel's new full videos and finished livestreams, each made into clips like a long video you
        drop in (Long-form: the best moments found, cut and made into clips for the channel's streamer's pages).
        The first look only records what's there, so adding a channel doesn't clip its whole history. Videos under
        90 s are skipped (Shorts are checked as posts). None if this channel isn't set to do this."""
        with self.ctx.db.session() as s:
            src = s.get(SourceAccount, source_id)
            if not src or not src.clip_uploads:
                return None
            profile, added = src.profile_url, src.created_at
        try:
            ups = self.ctx.fetcher.recent_uploads(profile, 10)
        except FetchError as e:
            log.info("couldn't read %s's videos: %s", profile, e)
            return 0
        made = 0
        with self.ctx.db.session() as s:
            src = s.get(SourceAccount, source_id)
            first = src.seen_uploads is None
            seen = list(src.seen_uploads or [])
            only = source_creator_ids(src)
            for u in reversed(ups):  # oldest first
                if u.id in seen:
                    continue
                seen.append(u.id)
                if (first and not (u.posted_at and u.posted_at > added)) or (u.duration and u.duration < 90):
                    continue
                v = LongformVideo(url=u.url, title=u.title[:300], creator_id=only[0] if len(only) == 1 else None, clips_wanted=6,
                                  status="new", status_detail=f"New on @{src.username}: waiting for its turn")
                s.add(v)
                s.flush()
                self.ctx.jobs.enqueue("longform.make", {"longform_id": v.id}, max_attempts=2, session=s)
                made += 1
            src.seen_uploads = seen[-300:]
        if made:
            events.emit(self.ctx, "production", f"{made} new video{'s' if made > 1 else ''} from {profile.rstrip('/').rsplit('/', 1)[-1]}: making clips",
                        priority="low", dedupe_key=f"uploads:{source_id}:{seen[-1]}")
        return made

    def _new_ref(self, s, src: SourceAccount | None, p: RemotePost, status: str, platform: str | None = None) -> ReferenceVideo:
        # Single-streamer accounts are attributed now; multi-streamer accounts once the moment is found.
        only = source_creator_ids(src) if src else []
        ref = ReferenceVideo(source_id=src.id if src else None, creator_id=only[0] if len(only) == 1 else None,
                             platform=platform or (src.platform if src else "tiktok"), external_id=p.id, url=p.url, title=p.title,
                             thumbnail_url=p.thumbnail, posted_at=p.posted_at, duration=p.duration, views=p.views, likes=p.likes,
                             comments=p.comments, shares=p.shares, status=status,
                             status_detail="Already posted before Vyral started watching" if status == "baseline" else "Queued")
        s.add(ref)
        s.flush()
        return ref

    def intake_link(self, url: str, creator_id: int | None = None) -> dict:
        """A link the user copied or pasted in a batch: clip it unless Vyral already has (or is making) it."""
        placeholder = f"link:{url}"[:120]
        platform = _link_platform(url)
        try:
            post = self.ctx.fetcher.post_details(url)
        except FetchError as e:
            # Shown in Activity so a link that can't be opened doesn't just vanish; Retry tries it again.
            with self.ctx.db.session() as s:
                ref = s.scalar(select(ReferenceVideo).where(ReferenceVideo.platform == platform, ReferenceVideo.external_id == placeholder))
                if not ref:
                    ref = ReferenceVideo(platform=platform, external_id=placeholder, url=url, title=url, creator_id=creator_id)
                    s.add(ref)
                ref.status, ref.status_detail = "failed", f"Couldn't open this link: {e}"
            raise
        with self.ctx.db.session() as s:  # it opened this time: drop the earlier "couldn't open" row
            s.query(ReferenceVideo).filter(ReferenceVideo.platform == platform, ReferenceVideo.external_id == placeholder).delete()
        with self.ctx.db.session() as s:
            if own_post(s, url) or own_post(s, post.url or ""):
                return {"skipped": "one of your own posts"}  # e.g. copied to paste into Ready to Upload's post link
            have = s.scalar(select(ReferenceVideo.status).where(ReferenceVideo.platform == _link_platform(url),
                                                               ReferenceVideo.external_id == post.id))
        if have and have not in ("failed", "no_match", "needs_setup"):
            return {"skipped": f"already {have}"}
        return {"reference_id": self.add_manual(url, None, creator_id, post)}

    def add_manual(self, url: str, source_id: int | None, creator_id: int | None, post: RemotePost | None = None) -> int:
        """User pasted a post link: build a clip from it right away."""
        post = post or self.ctx.fetcher.post_details(url)
        platform = _link_platform(url)
        with self.ctx.db.session() as s:
            existing = s.scalar(select(ReferenceVideo).where(ReferenceVideo.platform == platform, ReferenceVideo.external_id == post.id))
            if existing:
                ref = existing
                if creator_id:
                    ref.creator_id = creator_id
                ref.status, ref.status_detail = "new", "Queued"
            else:
                src = s.get(SourceAccount, source_id) if source_id else None
                ref = self._new_ref(s, src, post, "new", platform)
                if creator_id:
                    ref.creator_id = creator_id
            rid = ref.id
        self.ctx.jobs.enqueue("clip.build", {"reference_id": rid}, max_attempts=3)
        return rid

    # ---------- clip building ----------
    def _set(self, rid: int, status: str, detail: str, **fields) -> None:
        self.ctx.jobs.beat()  # every step of a build is progress
        with self.ctx.db.session() as s:
            r = s.get(ReferenceVideo, rid)
            r.status, r.status_detail = status, detail
            for k, v in fields.items():
                setattr(r, k, v)

    def _stop(self, rid: int, status: str, detail: str, account: str | None, url: str) -> dict:
        self._set(rid, status, detail)
        # Once per post and outcome: a retry that hits the same problem doesn't ping again.
        events.emit(self.ctx, "production", f"Couldn't make a clip from {'@' + account + chr(39) + 's post' if account else 'a post'}",
                    body=detail, priority="high", link=url, dedupe_key=f"problem:{rid}:{status}:{detail[:60]}",
                    discord=notify.problem_message(account, detail, url))
        return {"status": status, "detail": detail}

    def _vod_features(self, url: str, title: str = "") -> Any:
        with self.ctx.db.session() as s:
            asset = s.scalar(select(VodAsset).where(VodAsset.url == url))
            if asset and asset.features_path and Path(asset.features_path).exists():
                asset.last_used_at = now()
                return match.load_features(Path(asset.features_path))
        tmp = self._dir("tmp") / f"vod-{random.randrange(1 << 30)}"
        try:
            audio = self.ctx.fetcher.download_audio(url, tmp)
            feats = match.extract_features(audio)
        finally:
            shutil.rmtree(tmp, ignore_errors=True)  # keep only the compact features, never the stream audio
        path = self._dir("vods") / f"{abs(hash(url)) % 10**12}-{int(now().timestamp())}.npy"
        match.save_features(feats, path)
        with self.ctx.db.session() as s:
            asset = s.scalar(select(VodAsset).where(VodAsset.url == url)) or VodAsset(url=url)
            asset.title, asset.duration, asset.features_path, asset.last_used_at = title, len(feats) / match.FPS, str(path), now()
            s.add(asset)
        return feats

    def _spoken(self, audio: Path, names: list[str]) -> str:
        """What's said in the clip, to hear which streamer it is. Empty if speech recognition isn't available."""
        try:
            return " ".join(w.text for w in self.ctx.transcriber.words(audio, names))
        except Exception:
            log.exception("listening for a name failed")
            return ""

    def _same_moment(self, feats, creator_id: int) -> str | None:
        """The title of a recent clip of this streamer with the same sound, if there is one."""
        with self.ctx.db.session() as s:
            recent = [(c.title, c.source_path, c.source_start or 0.0, c.source_duration or 0.0) for c in s.scalars(
                select(Clip).where(Clip.creator_id == creator_id, Clip.status == "ready", Clip.created_at > now() - timedelta(days=1)))]
        for title, path, start, dur in recent:
            if not path or not Path(path).exists():
                continue
            try:
                other = match.extract_features(Path(path))
            except Exception:
                continue
            short, long_ = (feats, other) if len(feats) <= len(other) else (other, feats)
            if match.find_in_stream(short, long_):
                return title
        return None

    def _stream_clip(self, url: str, ref_feats, candidates: list, account: str | None, platform: str,
                     title: str, posted_at: datetime | None) -> tuple:
        """A viewer's Twitch or Kick clip. Twitch says which saved stream it's from and where: when that stream has
        ended, the moment is cut from it (with a little lead-in, for editing). While the streamer is still live,
        or on Kick, the clip itself is used: it's already the moment in full quality, so it's made right away
        instead of waiting hours for the stream to end. Returns (vod, match, creator id, name, use clip itself)."""
        handle = (account or "").lower()
        cid, cname = next(((c, n) for c, n, chs in candidates if any(identify.channel_handle(ch).lower() == handle for ch in chs)),
                          (candidates[0][0], candidates[0][1]))
        length = len(ref_feats) / match.FPS
        origin = None
        if platform == "twitch":
            try:
                origin = self.ctx.fetcher.twitch_clip_origin(url)
            except Exception:
                log.exception("twitch clip lookup failed")
        if origin:
            vod_url, offset = origin
            try:
                vod = self.ctx.fetcher.vod_details(vod_url)
            except FetchError:
                vod = None
            if vod and not vod.is_live:
                return vod, match.MatchResult(offset, offset + length, 1.0), cid, cname, False
            # Live: remember where in the stream it is, so other clips of this moment are still spotted as repeats.
            return RemoteVod(vod_url.rsplit("/", 1)[-1], vod_url, title, None, posted_at, True), \
                match.MatchResult(offset, offset + length, 1.0), cid, cname, True
        return RemoteVod(url.rsplit("/", 1)[-1], url, title, None, posted_at, False), match.MatchResult(0.0, length, 1.0), cid, cname, True

    def _search_order(self, candidates: list, text: str, posted_at: datetime | None, per_channel: int) -> list:
        """Every candidate stream, most likely first: streams of the streamer the post names, then streams that
        started before the post was made, newest first (one that started after it can't contain the moment).
        One quick lookup per stream gives its start time and whether it's still live."""
        entries = []
        for rank, (cid, cname, channels) in enumerate(candidates):
            for ch in channels:
                score = identify.mention_score(cname, text) + identify.mention_score(identify.channel_handle(ch), text)
                for v in self.ctx.fetcher.recent_vods(ch, per_channel):
                    try:
                        v = self.ctx.fetcher.vod_details(v.url)
                    except FetchError:
                        pass  # search it anyway, just without its start time
                    entries.append((score, rank, v, cid, cname))

        def likelihood(e):
            score, rank, v, *_ = e
            after_post = bool(posted_at and v.published_at and v.published_at > posted_at)
            return (-score, after_post, -(v.published_at.timestamp() if v.published_at else 0), rank)

        return [(v, cid, cname) for _, _, v, cid, cname in sorted(entries, key=likelihood)]

    def build_clip(self, rid: int, vod_override: str | None = None, waits: int = 0,
                   stop_requested: Callable[[], bool] = lambda: False, allow_duplicate: bool = False) -> dict:
        with self.ctx.db.session() as s:
            ref = s.get(ReferenceVideo, rid)
            if not ref:
                return {"skipped": True}
            src = ref.source
            account = src.username if src else None
            cfg = load_settings(s)
            # A clipping account can cover several streamers: search each one's streams until the moment is found.
            # With no streamer known (a pasted link, or an account with none assigned), every streamer is a candidate.
            ids = [ref.creator_id] if ref.creator_id else (source_creator_ids(src) if src else [])
            creators = [c for c in (s.get(Creator, i) for i in ids) if c] if ids else list(s.scalars(select(Creator).order_by(Creator.id)))
            if not creators:
                return self._stop(rid, "needs_setup", "Add the streamer under Source Accounts > Creators, with their Twitch, YouTube "
                                  "or Kick channel, so Vyral knows whose streams to search.", account, ref.url)
            # Creators who never stream: their clips come from videos on their YouTube channel (or a watched YouTube account).
            yt = {c.id: [ch for ch in c.vod_channels or [] if "youtu" in ch] for c in creators}
            for a in s.scalars(select(SourceAccount).where(SourceAccount.platform == "youtube")):
                for i in source_creator_ids(a):
                    if i in yt:
                        yt[i].append(a.profile_url)
            usable = [c for c in creators if c.clip_permission and (vod_override or c.vod_channels or yt[c.id])]
            if not usable:
                c = creators[0]
                why = (f"Confirm you have permission to clip {c.name} (Creators > Edit)." if not c.clip_permission
                       else f"Add {c.name}'s Twitch, YouTube or Kick channel so Vyral can find the full stream.")
                return self._stop(rid, "needs_setup", why, account, ref.url)
            # Streamers named in the caption, hashtags or @mentions are searched first.
            candidates = identify.rank_candidates(
                [(c.id, c.name, [vod_override] if vod_override else list(c.vod_channels or [])) for c in usable],
                f"{ref.title or ''} {account or ''}")  # a Twitch clip's own channel, or a page named after a streamer, counts too
            # Streamers whose channels overlap are one family: a group (The Core) and its members. A page for any of
            # them takes the others' clips too.
            handles = {c.id: {identify.channel_handle(ch).lower() for ch in c.vod_channels or []} - {""} for c in s.scalars(select(Creator))}
            def family(ids: set[int]) -> set[int]:
                mine = set().union(*(handles.get(i, set()) for i in ids))
                return ids | {cid for cid, h in handles.items() if h & mine}
            # Every enabled page that takes one of these streamers.
            dests = pages_for(s, family({c.id for c in usable}))
            if not dests:
                return self._stop(rid, "needs_setup", f"No page takes {usable[0].name}'s clips yet. Under Source Accounts, pick pages "
                                  f"in {usable[0].name}'s Post to list.", account, ref.url)
            all_dests = [(d.id, d.platform, d.display_name, d.handle, dict(d.settings or {}), frozenset(destination_creator_ids(d))) for d in dests]
            from_stream_clip = ref.platform in STREAM_CLIP_PLATFORMS
            ref_platform = ref.platform
            ref_url, ref_title, posted_at = ref.url, ref.title, ref.posted_at
        self._set(rid, "processing", "Listening to the post")
        work = self._dir("tmp") / f"build-{rid}-{random.randrange(1 << 30)}"
        try:
            ref_audio = self.ctx.fetcher.download_audio(ref_url, work / "ref")
            ref_feats = match.extract_features(ref_audio)

            # Only the streamers the post points to are searched: a Lacy clip isn't in Speed's streams. Clues are the
            # caption, hashtags and posting account; if those name nobody, the names said out loud in the clip.
            clue = f"{ref_title or ''} {account or ''}"
            pointed = identify.named(candidates, clue)
            if not pointed and len(candidates) > 1:
                self._set(rid, "processing", "Listening for the streamer's name")
                spoken = self._spoken(ref_audio, [n for _, n, _ in candidates])
                pointed = identify.named(candidates, spoken)
                clue = f"{clue} {spoken}"
            if pointed:
                candidates = identify.rank_candidates(pointed, clue)

            found, searched, live, ups = None, 0, [], 0
            use_post = False
            if from_stream_clip and not vod_override:
                *found, use_post = self._stream_clip(ref_url, ref_feats, candidates, account, ref_platform,
                                                     ref_title, posted_at)
                found = tuple(found)
            # A YouTube video the post links to is tried first (the caption, the page's description and its links).
            linked: list[RemoteVod] = []
            if not found and not vod_override:
                text = ref_title or ""
                try:
                    text += " " + self.ctx.fetcher.post_details(ref_url).text
                except FetchError:
                    pass  # the caption alone
                for link in find_long_links(text):
                    if link == ref_url or "youtu" not in link:
                        continue
                    try:
                        linked.append(self.ctx.fetcher.vod_details(link))
                    except FetchError:
                        log.info("couldn't open the linked video %s", link)
            if not found and not live:
                self._set(rid, "processing", "Finding the most likely streams")
            upload_urls: set[str] = set()
            deadline = time.monotonic() + UPLOAD_SEARCH_SECONDS

            def uploads():  # after the streams: a YouTube creator's regular videos (listed only if reached)
                tried = set()
                for cid, cname, _ in candidates:
                    for ch in yt.get(cid, []):
                        try:
                            vids = self.ctx.fetcher.recent_uploads(ch, MAX_UPLOADS_SEARCHED)
                        except FetchError as e:
                            log.info("couldn't list %s's videos: %s", ch, e)
                            continue
                        for u in vids:
                            if u.url not in tried:
                                tried.add(u.url)
                                upload_urls.add(u.url)
                                yield RemoteVod(u.id, u.url, u.title, u.duration, u.posted_at), cid, cname

            order = [] if found else chain(((v, candidates[0][0], candidates[0][1]) for v in linked),
                                           self._search_order(candidates, clue, posted_at, cfg.monitoring.streams_to_search), uploads())
            seen_urls: set[str] = set()
            for v, cid, cname in order:
                if stop_requested():  # the user pressed Stop; the job is already marked cancelled
                    return {"status": "stopped"}
                if v.url in seen_urls:
                    continue
                seen_urls.add(v.url)
                if v.is_live:
                    live.append(cname)  # downloading a stream that's still going would never finish
                    continue
                if v.url in upload_urls:
                    if ups >= MAX_UPLOADS_SEARCHED or time.monotonic() > deadline:
                        break
                    ups += 1
                    self._set(rid, "processing", f"Searching {cname}'s video {ups}: {v.title or v.url}"[:300])
                else:
                    if searched >= MAX_STREAMS_SEARCHED:
                        continue  # well past where a recent clip's moment would be (videos after the streams are still searched)
                    searched += 1
                    self._set(rid, "processing", f"Searching {cname}'s stream {searched}: {v.title or v.url}"[:300])
                m = match.find_in_stream(ref_feats, self._vod_features(v.url, v.title))
                if m:
                    found = (v, m, cid, cname)
                    break
            names = " / ".join(n for _, n, _ in candidates)
            if not found and live and waits < LIVE_WAITS:
                who = " / ".join(dict.fromkeys(live))
                self._set(rid, "new", f"Not in {searched} finished stream(s), and {who} is still live. "
                          "Vyral looks again every 30 minutes until the stream ends.")
                self.ctx.jobs.enqueue("clip.build", {"reference_id": rid, "vod_url": vod_override, "waits": waits + 1},
                                      delay=LIVE_RETRY_SECONDS, max_attempts=3)
                return {"status": "waiting_for_live_stream"}
            if not found:
                seen = f"last {searched} stream(s)" + (f" or {ups} recent video(s)" if ups else "") + (" or the linked video" if linked else "")
                return self._stop(rid, "no_match", f"Couldn't find this moment in {names}'s {seen}. "
                                  "If it's from an older stream or video, paste its link with Retry.", account, ref_url)
            vod, m, matched_id, creator_name = found
            # Many viewers clip the same Twitch moment: make it once (unless the user pressed Retry to make it anyway).
            # A clip that has expired doesn't count: the moment can be made again.
            with self.ctx.db.session() as s:
                same = select(Clip).where(Clip.vod_url == vod.url, Clip.vod_start.is_not(None), Clip.status == "ready")
                for c in s.scalars(same) if from_stream_clip and not allow_duplicate else []:
                    overlap = min(c.vod_end, m.end) - max(c.vod_start, m.start)
                    if overlap > 0.5 * min(c.vod_end - c.vod_start, m.end - m.start):
                        self._set(rid, "duplicate", f"Another clip of this same moment was already made: \"{c.title}\" "
                                  f"(in Ready to Upload). Nothing was posted. Press Retry to make this one too.")
                        return {"status": "duplicate", "clip_id": c.id}
            # A viewer clip with no known stream position (Kick, or a stream that wasn't saved): compare its sound with
            # this streamer's clips from the last day, so two viewers' clips of one moment still make one video.
            if use_post and vod.url == ref_url and not allow_duplicate:
                same = self._same_moment(ref_feats, matched_id)
                if same:
                    self._set(rid, "duplicate", f"Another clip of this same moment was already made: \"{same}\" "
                              f"(in Ready to Upload). Nothing was posted. Press Retry to make this one too.")
                    return {"status": "duplicate"}
            # A page takes the clip if it lists this streamer, or this streamer's group or members.
            dest_info = [d[:5] for d in all_dests if d[5] & family({matched_id})]
            if not dest_info:
                return self._stop(rid, "needs_setup", f"This is a {creator_name} clip, but no page takes {creator_name}'s clips. "
                                  f"Under Source Accounts, pick pages in {creator_name}'s Post to list.", account, ref_url)
            with self.ctx.db.session() as s:
                s.get(ReferenceVideo, rid).creator_id = matched_id
            if m.end - m.start > cfg.monitoring.max_clip_seconds:
                m.end = m.start + cfg.monitoring.max_clip_seconds
            self._set(rid, "processing", "Using the clip itself (the stream is still live). Downloading full quality" if use_post else
                      f"Found it at {_hms(m.start)} in \"{vod.title or 'stream'}\". Downloading full quality",
                      vod_url=vod.url, vod_start=m.start, vod_end=m.end, match_confidence=m.confidence)

            if use_post:  # the viewer's clip is the moment itself
                section = self.ctx.fetcher.download_post(ref_url, work / "section")
                start, dur = 0.0, min(probe(section).duration or (m.end - m.start), cfg.monitoring.max_clip_seconds)
            else:
                with self.ctx.db.session() as s:
                    least = screen.learned(s)["min_seconds"]
                lead = max(8.0, least - (m.end - m.start) + 6.0)  # a short moment gets more of the stream before it: the setup
                section = self.ctx.fetcher.download_section(vod.url, max(0.0, m.start - lead), m.end + 8, work / "section")  # + the reaction
                # The download may start at a keyframe before the requested time; re-align on audio for a frame-exact cut.
                local = match.find_in_stream(ref_feats, match.extract_features(section), pad=0.4)
                start, dur = (local.start, local.end - local.start) if local else (min(lead, m.start), m.end - m.start)
                if dur < least:  # under the minimum: take the setup from before it (and a little after)
                    total = probe(section).duration or start + dur
                    pre = min(start, least - dur + 2.0)
                    post = min(max(0.0, total - start - dur), max(0.0, least - dur - pre + 1.0))
                    start, dur = start - pre, dur + pre + post

            channels = next((chs for cid, _, chs in candidates if cid == matched_id), [])
            # The streamer's name and channel handles (every member's, for a group) help the speech model hear names.
            hints = list(dict.fromkeys([creator_name, *filter(None, map(identify.channel_handle, channels))]))
            clip_id, clip_title, graded, captions_note = self._produce_clip(
                section, start, dur, work, title=describe.clean_title(ref_title, creator_name), post_title=ref_title,
                creator_id=matched_id, creator_name=creator_name, dest_info=dest_info, hints=hints,
                retention_days=cfg.storage.retention_days, progress=lambda d: self._set(rid, "processing", d),
                reference_id=rid, vod_url=vod.url, vod_start=m.start, vod_end=m.end, stream_date=self._stream_date(vod), game=vod.game)
            self._set(rid, "ready", f"Ready to upload to {len(dest_info)} destination(s)" + (f". {captions_note}" if captions_note else ""))
            tier = f" [{graded['tier']} tier, {graded['score']}/100]" if graded else ""
            events.emit(self.ctx, "approvals", f"Clip ready to upload: {clip_title}{tier}", body=f"{creator_name}, {len(dest_info)} page(s)",
                        dedupe_key=f"ready:{rid}:{clip_id}", data={"clip_id": clip_id},
                        discord=notify.ready_message(clip_title, creator_name, [(p, n, h) for _, p, n, h, _ in dest_info], graded,
                                                             companion.phone_link(self.ctx)))
            return {"status": "ready", "outputs": len(dest_info)}
        except FetchError as e:
            self._set(rid, "failed", f"Download problem: {e}")
            raise  # retried with backoff by the job queue
        except FFmpegError as e:
            return self._stop(rid, "failed", str(e), account, ref_url)
        except TooShort as e:  # not retried: the footage won't get longer
            self._set(rid, "no_match", str(e))
            return {"status": "too_short"}
        except Exception as e:  # never leave the post saying "processing" once the build has died (the job retries it)
            self._set(rid, "failed", f"Something went wrong: {type(e).__name__}: {e}"[:300])
            raise
        finally:
            shutil.rmtree(work, ignore_errors=True)

    def _dead_air(self, source: Path, start: float, dur: float, words: list[Word] = ()) -> dict:
        """Silent stretches, filler words and long quiet pauses to cut, if the user has dead-air cutting on (it is
        by default). The editor shows them and can put them back."""
        with self.ctx.db.session() as s:
            on = load_settings(s).processing.cut_dead_air
        if not on:
            return {}
        gaps = deadair.detect(source, start, dur)
        if words:
            try:
                db = grade.loudness(source, start, dur)
            except Exception:
                log.exception("couldn't measure loudness; long pauses are kept")
                db = None
            both = [list(g) for g in deadair.relative(gaps + deadair.speech_gaps(words, start, dur, db), 0, start + dur)]
            if sum(b - a for a, b in both) <= dur - deadair.MIN_LEFT:
                gaps = both
        return {"cut_dead_air": True, "gaps": gaps} if gaps else {}

    @staticmethod
    def _faces(source: Path, start: float, dur: float) -> tuple | None:
        """Faces in a dozen frames of the cut (facecam.sample), used for the layout and for the kind of clip."""
        try:
            return facecam.sample(source, start, dur)
        except Exception:
            log.exception("couldn't look for faces")
            return None

    @staticmethod
    def _caption_spot(source: Path, edit: dict, sampled: tuple | None) -> int | None:
        try:
            info = probe(source)
            stream = info.width / info.height if info.width and info.height else 16 / 9
            frames = sampled or facecam.sample(source, edit["start"], edit["end"] - edit["start"])
            return facecam.caption_spot(*frames, edit, stream)
        except Exception:
            log.exception("couldn't check where the captions go")
            return None

    def _auto_layout(self, source: Path, start: float, dur: float, creator_id: int | None = None, sampled: tuple | None = None) -> dict:
        """Stacked layout when the streamer's facecam sits in a corner over other content (a game, a video): where
        the user marked it for this streamer, else where it's found."""
        with self.ctx.db.session() as s:
            c = s.get(Creator, creator_id) if creator_id else None
            saved = list(c.facecam) if c and c.facecam else None
        with self.ctx.db.session() as s:
            mine = style.current(s)
        usual = mine["layout"] if mine and mine["layouts"][mine["layout"]] >= 0.6 * mine["examples"] else None  # most of yours look like this
        if saved:
            return {"layout": "face" if usual == "face" else "stacked", "cam": saved}
        try:
            info = probe(source)
            stream = info.width / info.height if info.width and info.height else 16 / 9
            fmt = OutputFormat()
            sampled = sampled or facecam.sample(source, start, dur)
            cam = facecam.detect(source, start, dur, stream, fmt.width / (fmt.height * facecam.CAM_SHARE), sampled)
            if cam and usual != "full":
                return {"layout": "face" if usual == "face" else "stacked", "cam": cam}
            # Two people talking side by side: one on top, the other underneath, so both reactions are on screen.
            pair = facecam.two_people(*sampled, stream, fmt.width / (fmt.height * facecam.CAM_SHARE),
                                      min(1.0, fmt.width / (fmt.height * (1 - facecam.CAM_SHARE)) / stream))
            if pair and usual != "full":
                return {"layout": "stacked", "cam": pair[0], "pan_x": pair[1]}
            # Zoomed in to fill the frame, only a slice of a wide stream fits: keep the person in that slice.
            crop_share = min(1.0, (fmt.width / (fmt.height * VIDEO_HEIGHT)) / stream)
            pan = facecam.subject_pan(*sampled, crop_share)
            return {"pan_x": pan} if pan is not None else {}
        except Exception:
            log.exception("framing check failed")
            return {}

    # ---------- long-form ----------
    def _lf(self, lid: int, status: str, detail: str, **fields) -> None:
        self.ctx.jobs.beat()
        with self.ctx.db.session() as s:
            v = s.get(LongformVideo, lid)
            if v:
                v.status, v.status_detail = status, detail
                for k, val in fields.items():
                    setattr(v, k, val)

    def make_longform(self, lid: int, stop_requested: Callable[[], bool] = lambda: False) -> dict:
        """Find the best moments in a long video and make each one a clip for the pages that take its streamer."""
        with self.ctx.db.session() as s:
            v = s.get(LongformVideo, lid)
            if not v:
                return {"skipped": True}
            url, file_path, title, creator_id, wanted = v.url, v.file_path, v.title, v.creator_id, v.clips_wanted
            creator = s.get(Creator, creator_id) if creator_id else None
            creator_name = creator.name if creator else ""
            hints = [creator.name, *filter(None, map(identify.channel_handle, creator.vod_channels or []))] if creator else []
            # With no streamer picked, the clips go to every enabled page.
            dests = pages_for(s, {creator_id}) if creator_id else \
                list(s.scalars(select(DestinationAccount).where(DestinationAccount.enabled.is_(True))).unique())
            dest_info = [(d.id, d.platform, d.display_name, d.handle, dict(d.settings or {})) for d in dests]
            cfg = load_settings(s)
        if not dest_info:
            where = f"pick pages in {creator_name}'s Post to list under Source Accounts" if creator_name else "add a page under Destinations"
            self._lf(lid, "failed", f"No page to post these to yet: {where}, then press Retry.")
            return {"status": "needs_setup"}
        work = self._dir("tmp") / f"longform-{lid}-{random.randrange(1 << 30)}"
        work.mkdir(parents=True, exist_ok=True)
        try:
            heat = None
            if url:
                self._lf(lid, "processing", "Reading the video")
                vtitle, _, heatmap = self.ctx.fetcher.longform_details(url)
                title = title or vtitle
                self._lf(lid, "processing", "Downloading its sound", title=title)
                audio = self.ctx.fetcher.download_audio(url, work / "audio")
            else:
                audio, heatmap = Path(file_path), None
            length = probe(audio).duration or 0.0
            self._lf(lid, "processing", "Listening for the best moments", duration=length)
            db = grade.loudness(audio, 0, length)
            heat = moments.heat_curve(heatmap, len(db))
            limit = min(40, max(wanted * 3, wanted + 6))  # extra to judge on speech, and spares for repeats
            cands = moments.candidates(db, heat, limit=limit)
            chat = None
            if url and cands:
                self._lf(lid, "processing", "Reading the stream's chat")
                chat = self._chat(url, cands, len(db))
            if chat is not None:
                cands = moments.candidates(db, heat, limit=limit, chat=chat) or cands
            if not cands:
                self._lf(lid, "failed", "No moment stood out enough to clip. Very quiet or very short videos don't have peaks to find.")
                return {"status": "no_moments"}
            for n, m in enumerate(cands, 1):  # pass 2: what's said in each candidate
                if stop_requested():
                    return {"status": "stopped"}
                self._lf(lid, "processing", f"Listening to candidate {n} of {len(cands)}")
                piece, offset = work / f"cand{n}.wav", max(0.0, m.start - 6)  # a little extra, to find where sentences start and end
                run(["-ss", f"{offset:.3f}", "-i", str(audio), "-t", f"{m.end + 6 - offset:.3f}", "-vn", "-ac", "1", "-ar", "16000", str(piece)])
                try:
                    words = [(w.start, w.end, w.text) for w in self.ctx.transcriber.words(piece, hints)]
                except Exception:
                    log.exception("couldn't transcribe a candidate; judged on sound alone")
                    words = []
                moments.snap(m, words, offset)
                lift = grade.voice_lift(piece, m.start - offset, m.end - m.start)
                moments.speech_bonus(m, [(a + offset - m.start, b + offset - m.start, t) for a, b, t in words
                                         if m.start <= a + offset < m.end], lift)
            chosen = moments.pick(cands, wanted)
            self._lf(lid, "processing", f"Found {len(chosen)} moments. Making the clips",
                     moments=[m.to_dict() for m in chosen])
            made = []
            for n, m in enumerate(chosen, 1):
                if stop_requested():
                    return {"status": "stopped"}
                prefix = f"Clip {n} of {len(chosen)}: "
                # A short moment gets the video around it, mostly before it (the setup), up to the shortest allowed.
                with self.ctx.db.session() as s:
                    least = screen.learned(s)["min_seconds"]
                extra = max(0.0, least + 2 - (m.end - m.start))
                a = max(0.0, m.start - extra * 0.75)
                b = min(length or m.end + extra, m.end + extra - (m.start - a))
                lead, dur = 3.0, b - a
                self._lf(lid, "processing", prefix + "cutting it in full quality")
                if url:
                    section = self.ctx.fetcher.download_section(url, max(0.0, a - lead), b + 2, work / f"sec{n}")
                    # The download starts on a keyframe near the asked-for time: line it up on the sound.
                    ref = work / f"ref{n}.wav"
                    run(["-ss", f"{a:.3f}", "-i", str(audio), "-t", f"{dur:.3f}", "-vn", "-ac", "1", "-ar", "16000", str(ref)])
                    local = match.find_in_stream(match.extract_features(ref), match.extract_features(section), pad=0.0)
                    start = local.start if local else min(lead, a)
                else:
                    section = work / f"sec{n}.mp4"
                    run(["-ss", f"{max(0.0, a - lead):.3f}", "-i", str(file_path), "-t", f"{dur + lead + 2:.3f}",
                         "-c:v", "libx264", "-preset", "veryfast", "-crf", "14", "-c:a", "aac", "-b:a", "256k", str(section)])
                    start = min(lead, a)
                try:
                    clip_id, clip_title, graded, _ = self._produce_clip(
                        section, start, dur, work / f"w{n}", title=moments.title_for(m, title), post_title=title,
                        creator_id=creator_id, creator_name=creator_name, dest_info=dest_info, hints=hints,
                        retention_days=cfg.storage.retention_days, progress=lambda d, p=prefix: self._lf(lid, "processing", p + d.lower()),
                        longform_id=lid)
                except TooShort:
                    continue  # the video ends too soon around this moment: no clip
                made.append({**m.to_dict(), "clip_id": clip_id, "tier": graded["tier"] if graded else None})
                self._lf(lid, "processing", f"{prefix}ready", moments=made + [x.to_dict() for x in chosen[n:]])
            self._lf(lid, "ready", f"{len(made)} clips ready to upload", moments=made)
            events.emit(self.ctx, "approvals", f"{len(made)} clips ready from \"{title[:80]}\"", body="Long-form", link=None,
                        dedupe_key=f"longform:{lid}:{len(made)}", data={"longform_id": lid})
            return {"status": "ready", "clips": len(made)}
        except FetchError as e:
            self._lf(lid, "failed", f"Download problem: {e}")
            raise
        except FFmpegError as e:
            self._lf(lid, "failed", str(e))
            return {"status": "failed"}
        finally:
            shutil.rmtree(work, ignore_errors=True)

    def _chat(self, url: str, cands: list, length: int):
        """The stream's chat replay around each candidate (and before it, for chat's usual pace) as moments.chat_curve,
        or None: no chat, a site without one, or it couldn't be read in time. Moments are then found on sound alone."""
        windows: list[tuple[float, float]] = []
        for a, b in sorted((max(0.0, m.start - 60), min(length * moments.STEP, m.end + 15)) for m in cands):
            if windows and a <= windows[-1][1]:
                windows[-1] = (windows[-1][0], max(windows[-1][1], b))
            else:
                windows.append((a, b))
        try:
            msgs, covered = self.ctx.fetcher.chat_replay(url, windows, CHAT_BUDGET)
            return moments.chat_curve(msgs, covered, length)
        except Exception:
            log.warning("couldn't read the stream's chat; moments are found on sound alone", exc_info=True)
            return None

    def _produce_clip(self, section: Path, start: float, dur: float, work: Path, *, title: str, post_title: str,
                      creator_id: int | None, creator_name: str, dest_info: list, hints: list[str], retention_days: int,
                      progress: Callable[[str], None], reference_id: int | None = None, longform_id: int | None = None,
                      vod_url: str | None = None, vod_start: float | None = None, vod_end: float | None = None,
                      stream_date: datetime | None = None, game: str = "") -> tuple[int, str, dict | None, str]:
        """Turn a downloaded section into a finished clip: captions, framing, one render per distinct page format,
        a Clip with an output per page, and its grade. `start`/`dur` locate the moment inside `section`.
        Returns (clip id, title, grade, captions note)."""
        # Keep the full-quality cut until the clip expires so text edits can be re-rendered later.
        clip_dir = self._dir("clips") / f"{'ref' if reference_id else 'long'}{reference_id or longform_id}-{int(now().timestamp() * 1000)}"
        clip_dir.mkdir(parents=True, exist_ok=True)
        if dur < FLOOR:  # a 5-second clip has no setup and no payoff: never made, whatever the source
            raise TooShort(f"Too short to make a clip: only {dur:.0f} s of footage (at least {FLOOR:.0f} s)")
        work.mkdir(parents=True, exist_ok=True)  # scratch files (the speech audio) go here
        source = clip_dir / f"source{section.suffix or '.mp4'}"
        shutil.move(str(section), source)

        progress("Writing captions")
        words, captions_note = self._transcribe(source, start, dur, work, hints)

        progress("Rendering")
        # Framing (and later edits) are saved with the clip, so a re-render never changes how it looks.
        burned = onscreen.has_captions(source, start, dur)  # captions already in the picture: two sets would clash
        # What kind of clip it is decides its pages (the gaming page, the podcast page) and how it's graded.
        sampled = self._faces(source, start, dur)
        kind = content.classify(game=game, faces=sampled, motion=grade.picture(source, start, dur)[0], words=len(words), dur=dur)
        with self.ctx.db.session() as s:
            own = (s.get(Creator, creator_id).content_kind if creator_id and s.get(Creator, creator_id) else "") or "regular"
        dest_info = for_kind(dest_info, kind["page_kind"] if kind["confidence"] >= 0.6 else own, own)
        framing = ClipEdit(start=start, end=start + dur, **self._auto_layout(source, start, dur, creator_id, sampled),
                           **self._dead_air(source, start, dur, words), captions=not burned, source_has_captions=burned).model_dump()
        words = [w for w in words if not deadair.FILLER.match(w.text.strip())]  # "um" never shows in captions
        with self.ctx.db.session() as s:
            proc = load_settings(s).processing
            # What the live campaigns this clip will be tagged to ask of the video, before it is cut and titled.
            rules = campaigns.coming_rules(s, creator_id, stream_date, " ".join([post_title if reference_id else "", *(w.text for w in words), game]))
        title = describe.clean_title(title, creator_name)
        if proc.viral_preedit:
            # Our own title from what's said and what happens, never the Twitch clip's or the source post's words.
            db = self._loudness(source, start, dur)
            title, quote = titles.make_title(words, creator_name, preedit.peak_moment(db, 0, dur), rules["overlay_mentions"])
            with self.ctx.db.session() as s:
                min_s, max_s, mine = lengths(s, rules)
                force = {**tuner.pick(s, skip=('headline',)), **obsidian.force(s)}  # your Obsidian rules win; the best choices so far, or one being tried (self-improving: tuner.py)
            framing = preedit.apply(framing, words, db, title, quote, proc.sound_effects == "auto", proc.auto_sound, proc.hook_first,
                                    min_s, max_s, named=bool(rules["overlay_mentions"]), style=mine, force=force,
                                    talk=deadair.speech(source, start, dur), scenes=self._scenes(source, start))
            captions_note = " ".join(filter(None, [captions_note, campaigns.too_short(rules, framing["end"] - framing["start"])]))
        title = titles.unprefix(title, creator_name)  # never "lacy: ..."
        framing["caption_y"] = self._caption_spot(source, framing, sampled)  # captions never over a face
        renders: dict[str, Path] = {}
        qcs: dict[str, dict] = {}
        planned = []
        for did, platform, name, handle, st in dest_info:
            fmt_raw = dict(st.get("format") or {})
            ov = lenient(OverlaySettings, st.get("overlay")).model_dump()
            key = json.dumps([fmt_raw, ov], sort_keys=True)
            if key not in renders:
                renders[key], qcs[key] = self._render(source, clip_dir / f"render-{len(renders)}.mp4", fmt_raw, start, dur, ov, title,
                                                      words, work / f"ov{len(renders)}", framing)
            planned.append((did, platform, st, fmt_raw, ov, renders[key], qcs[key]))

        infos = {p: probe(p) for p in {x[5] for x in planned}}  # read before the write starts: FFmpeg is slow, the lock is shared
        with self.ctx.db.session() as s:
            clip = Clip(reference_id=reference_id, longform_id=longform_id, creator_id=creator_id, title=title, edit=framing, safety={"game": game}, content=kind,
                        vod_url=vod_url, vod_start=vod_start, vod_end=vod_end, stream_date=stream_date, status="ready",
                        files_dir=str(clip_dir), source_path=str(source), source_start=start, source_duration=dur,
                        words=[w.to_dict() for w in words], captions_note=captions_note,
                        expires_at=now() + timedelta(days=retention_days))
            s.add(clip)
            s.flush()
            rules = campaigns.caption_rules(s, clip)  # the streamer's caption rules
            for did, platform, st, fmt_raw, ov, path, qc in planned:
                info = infos[path]
                ptitle, desc = describe.build(platform, title, post_title, with_tags(s, st), game, rules, streamer_handle(clip.creator))
                s.add(ClipOutput(clip_id=clip.id, destination_id=did, platform=platform, title=ptitle, description=desc,
                                 video_title=title, overlay=ov, format=fmt_raw,
                                 file_path=str(path), width=info.width, height=info.height, fps=info.fps, size_bytes=path.stat().st_size,
                                 quality=qc))
            audit(s, "clip.ready", "clip", clip.id, {"reference": reference_id, "longform": longform_id, "destinations": len(dest_info)})
            campaigns.auto_tag(s, clip)
            clip_title, clip_id = clip.title, clip.id
        graded = self.grade_clip(clip_id)
        why = self.fails_rules(clip_id)
        if why:  # never shown as a clip: deleted with its videos
            self._delete_unposted([clip_id], "clip.screened_out")
            raise Rejected(why)
        return clip_id, clip_title, graded, captions_note

    def fails_rules(self, clip_id: int) -> str | None:
        """Why this clip can't be one: the screener or the platforms' rules (safety check) failed it."""
        with self.ctx.db.session() as s:
            clip = s.get(Clip, clip_id)
            if not clip:
                return None
            scr = (clip.grade or {}).get("screen") or {"pass": True}
            if (clip.safety or {}).get("status") == "fail":
                return "Against the platforms' rules: " + "; ".join(f["reason"] for f in clip.safety.get("flags", []) if f.get("level") == "fail")
            if not scr.get("pass", True):
                return "Didn't pass the screener: " + "; ".join(scr.get("reasons", []))
        return None

    def purge_failing(self) -> dict:
        """Deletes every clip not yet posted that the screener or the safety check failed, and takes "name:" off
        the front of any headline. Runs at startup and hourly."""
        with self.ctx.db.session() as s:
            ids = [c.id for c in s.scalars(select(Clip)).unique()]
        bad = [cid for cid in ids if self.fails_rules(cid)]
        n = self._delete_unposted(bad, "clips.screened_out")
        fixed = []
        with self.ctx.db.session() as s:
            for clip in s.scalars(select(Clip)).unique():
                name = clip.creator.name if clip.creator else ""
                new = titles.unprefix(clip.title, name)
                if new == clip.title:
                    continue
                clip.title = new
                clip.edit = {**(clip.edit or {}), "texts": [{**x, "text": titles.unprefix(x.get("text", ""), name)} for x in (clip.edit or {}).get("texts", [])]}
                outs = [o for o in s.scalars(select(ClipOutput).where(ClipOutput.clip_id == clip.id)) if o.status == "ready"]
                for o in outs:
                    o.video_title, o.title = new, titles.unprefix(o.title, name)
                    o.render_state, o.render_error = "rendering", None
                s.flush()
                fixed += [o.id for o in outs]
            if fixed:
                self.ctx.jobs.enqueue("clip.rerender", {"output_ids": fixed}, max_attempts=1, session=s)
        return {"deleted": n, "retitled": len(fixed), "retagged": self._drop_other_streamer_tags(), "unboxed": self._unbox_headlines()}

    def _unbox_headlines(self) -> int:
        """Clips not posted yet lose the white-box headline: gone unless the clip is bizarre (a shock moment), then
        white text with an outline instead. Re-rendered."""
        redo = []
        with self.ctx.db.session() as s:
            for clip in s.scalars(select(Clip).where(Clip.status == "ready")).unique():
                texts = (clip.edit or {}).get("texts") or []
                if not any(x.get("box") for x in texts):
                    continue
                outs = [o for o in s.scalars(select(ClipOutput).where(ClipOutput.clip_id == clip.id)) if o.status == "ready" and not o.post_url]
                if not outs:
                    continue
                keep = titles._mood(" ".join(w.get("text", "") for w in clip.words or [])) == "shock"
                new = [{**x, "box": False, "color": "#FFFFFF", "outline": 6} if x.get("box") else x for x in texts if keep or not x.get("box")]
                clip.edit = {**clip.edit, "texts": new}
                for o in outs:
                    o.render_state, o.render_error = "rendering", None
                redo += [o.id for o in outs]
            s.flush()
            if redo:
                self.ctx.jobs.enqueue("clip.rerender", {"output_ids": redo}, max_attempts=1, session=s)
        return len(redo)

    def _drop_other_streamer_tags(self) -> int:
        """Takes another streamer's hashtag (#lacy learned from an example) out of the captions of videos not posted yet."""
        n = 0
        with self.ctx.db.session() as s:
            for o in s.scalars(select(ClipOutput).where(ClipOutput.status == "ready", ClipOutput.post_url.is_(None))).unique():
                clip = s.get(Clip, o.clip_id)
                own = {re.sub(r"[^a-z0-9]", "", x.lower()) for x in ([clip.creator.name, streamer_handle(clip.creator)] if clip and clip.creator else []) if x}
                new = re.sub(r"[ \t]*#(\w+)", lambda m: m.group(0) if re.sub(r"[^a-z0-9]", "", m.group(1).lower()) in own
                             or not is_streamer_tag(s, m.group(1)) else "", o.description or "")
                if new != o.description:
                    o.description, n = new, n + 1
        return n

    def _transcribe(self, source: Path, start: float, dur: float, work: Path, hints: list[str]) -> tuple[list[Word], str]:
        """Words spoken in the clip, timed from the clip's start. Captions are skipped (with a note) if this fails.
        A little extra audio is included on both sides so words at the edges aren't cut in half."""
        audio = work / "speech.wav"
        pad_before = min(0.8, start)
        try:
            run(["-ss", f"{start - pad_before:.3f}", "-i", str(source), "-t", f"{dur + pad_before + 0.8:.3f}",
                 "-vn", "-ac", "1", "-ar", "16000", str(audio)])
            with self.ctx.db.session() as s:
                fixes = load_settings(s).captions.fixes
                names = list(dict.fromkeys([*hints, *known_names(s, fixes)]))
            raw = self.ctx.transcriber.words(audio, names)
            shifted = [Word(w.start - pad_before, w.end - pad_before, w.text) for w in raw]
            return overlay.fix_names(overlay.fix_words(overlay.clean_words(shifted, dur), fixes), names), ""
        except (TranscribeError, FFmpegError) as e:
            return [], f"Captions skipped: {e}"
        except Exception as e:
            log.exception("transcription failed")
            return [], f"Captions skipped: speech recognition failed ({type(e).__name__})"

    def _stream_date(self, vod) -> datetime | None:
        if vod.published_at:
            return vod.published_at
        with self.ctx.db.session() as s:
            asset = s.scalar(select(VodAsset).where(VodAsset.url == vod.url))
            if asset and asset.published_at:
                return asset.published_at
        try:
            when = self.ctx.fetcher.vod_details(vod.url).published_at
        except FetchError:
            return None  # the date line is simply left out
        if when:
            with self.ctx.db.session() as s:
                asset = s.scalar(select(VodAsset).where(VodAsset.url == vod.url))
                if asset:
                    asset.published_at = when
        return when

    def _render(self, source: Path, out: Path, fmt_raw: dict, start: float, dur: float, ov: dict, title_text: str,
                words: list[Word], ov_dir: Path, edit: dict | None = None) -> tuple[Path, dict]:
        """`words` are timed from `start`; an editor `edit` may move the cut, zoom/pan, change speed, cut dead air,
        lay the clip out over a facecam or gameplay, and add texts and library layers."""
        fmt = OutputFormat.from_settings(fmt_raw)
        cam = bottom = face = None
        rel: list[tuple[float, float]] = []
        layers: list[Layer] = []
        sounds: list = []
        punch: list = []
        hook, lead = None, 0.0
        captions_on = True
        zoom, pan, speed, texts, video_height = 1.0, (0.5, 0.5), 1.0, [], 0.0  # no edit: a clip from before framing was saved
        if edit:
            video_height = edit.get("video_height", 0)  # edits saved before framing existed were fit to frame
            shift = start - edit["start"]  # words were timed from the original cut
            start, dur = edit["start"], edit["end"] - edit["start"]
            zoom, pan, speed, texts = edit["zoom"], (edit["pan_x"], edit["pan_y"]), edit["speed"], edit["texts"]
            if edit.get("hide_title"):
                title_text = ""  # the clip's own headline replaces the page title
            captions_on = edit.get("captions", True)  # off: the footage already has its own (swearing is still bleeped)
            files = self._library_files([edit.get("bottom_media")] + [ly["media_id"] for ly in edit.get("layers") or []])
            if edit.get("layout") == "face" and edit.get("cam"):
                face = edit["cam"]
            elif edit.get("layout") == "stacked" and edit.get("cam"):
                cam = edit["cam"]
            elif edit.get("layout") == "split" and edit.get("bottom_media") in files:
                bottom = files[edit["bottom_media"]][0]
            layers = [Layer(files[ly["media_id"]][0], ly["start"], ly["end"], ly["x"], ly["y"], ly["width"], files[ly["media_id"]][1])
                      for ly in edit.get("layers") or [] if ly["media_id"] in files]  # a file removed from the library is skipped
            removed = (edit.get("gaps") or [] if edit.get("cut_dead_air") else []) + (edit.get("cuts") or [])
            rel = deadair.relative(removed, start, dur)

            hook = hook_span(edit, start, dur)
            lead = (hook[1] - hook[0]) / speed if hook else 0.0  # the hook plays first, so the rest starts this much later

            def at(t: float) -> float:  # source time from the cut's start to finished-clip time
                return lead + (t - deadair.removed_before(t, rel)) / speed
            in_hook = (lambda t: hook[0] <= t < hook[1]) if hook else (lambda t: False)
            hook_words = [Word((w.start + shift - hook[0]) / speed, (w.end + shift - hook[0]) / speed, w.text)
                          for w in words if in_hook(w.start + shift)] if hook else []
            words = hook_words + [Word(at(w.start + shift), at(w.end + shift), w.text) for w in words if not deadair.inside(w.start + shift, rel)]
            mine = self._library_files([sfx.library_id(x["name"]) for x in edit.get("sounds") or []])
            for x in edit.get("sounds") or []:
                if not (start <= x["at"] < start + dur):
                    continue
                lid = sfx.library_id(x["name"])
                f = sfx.path(x["name"], self._dir("sfx")) if lid is None else mine[lid][0] if lid in mine else None
                if f is None:
                    continue  # a sound removed from the library is skipped
                if in_hook(x["at"] - start):  # it plays in the hook too
                    sounds.append((f, (x["at"] - start - hook[0]) / speed, x["volume"]))
                if not deadair.inside(x["at"] - start, rel):
                    sounds.append((f, at(x["at"] - start), x["volume"]))
            if edit.get("punch"):
                p0, p1 = edit["punch"][0] - start, edit["punch"][1] - start
                if 0 <= p0 < dur and not deadair.inside(p0, rel):
                    punch.append((at(p0), at(min(p1, dur))))
                    if in_hook(p0):
                        punch.append(((p0 - hook[0]) / speed, (min(p1, hook[1]) - hook[0]) / speed))
        out_dur = (dur - sum(b - a for a, b in rel)) / speed + lead
        # Swearing: bleeped in the sound and starred out in the captions ("f***"), never cut (your rule).
        bleeps = [(w.start, w.end) for w in words if titles.PROFANE.search(w.text)]
        words = [Word(w.start, w.end, titles.censor(w.text)) for w in words] if captions_on else []
        use_text = bool((ov["title"]["enabled"] and title_text.strip()) or (ov["captions"]["enabled"] and words) or texts)
        placed: list = []
        if use_text:
            if edit and edit.get("caption_y"):  # moved off the faces in this clip (facecam.caption_spot)
                ov = {**ov, "captions": {**ov["captions"], "y_percent": edit["caption_y"]}}
            overlay.prepare(ov_dir, overlay.build_ass(fmt.width, fmt.height, ov, title_text, words, out_dur, texts,
                                                      emoji_cache=self._dir("emoji"), emoji_out=placed))
        # Emoji pictures go under the text, each in the gap the text left for it.
        layers += [Layer(pic, a, b, pl.x / fmt.width, pl.y / fmt.height, pl.size / fmt.width, False) for a, b, pl, pic in placed]
        with self.ctx.db.session() as s:
            use_hardware = load_settings(s).processing.hardware_encoding
        render(source, out, fmt, start=start, duration=dur, overlay_dir=ov_dir if use_text else None, zoom=zoom, pan=pan,
               speed=speed, video_height=video_height, cam=cam, bottom=bottom, gaps=rel, layers=layers, use_hardware=use_hardware,
               sounds=sounds, hook=hook, punch=punch, bleeps=bleeps, face=face)
        cover = 1.0
        if edit and edit.get("thumb_at") is not None:
            t = min(max(edit["thumb_at"] - start, 0.0), dur)
            cover = lead + (t - deadair.removed_before(t, rel)) / speed
        try:
            thumbnail(out, min(cover, max(out_dur - 0.1, 0)))
        except FFmpegError:
            log.exception("thumbnail failed")  # the video itself is fine
        qc = quality.check(out, fmt.width, fmt.height, out_dur)  # is the file itself good enough to post?
        if qc["status"] == "fail":
            log.warning("quality check failed for %s: %s", out.name, "; ".join(qc["problems"]))
        return out, qc

    def grade_clip(self, clip_id: int) -> dict | None:
        """Grade the clip as it now renders (after trims, cuts and speed) and store it with the clip."""
        with self.ctx.db.session() as s:
            clip = s.get(Clip, clip_id)
            if not clip or not clip.source_path or not Path(clip.source_path).exists():
                return None
            e = dict(clip.edit or {})
            start = e.get("start", clip.source_start or 0.0)
            dur = e.get("end", start + (clip.source_duration or 0.0)) - start
            speed = e.get("speed", 1.0)
            removed = (e.get("gaps") or [] if e.get("cut_dead_air") else []) + (e.get("cuts") or [])
            rel = deadair.relative(removed, start, dur)
            shift = (clip.source_start or 0.0) - start  # words are timed from Vyral's original cut
            ref = clip.reference
            outs = s.scalars(select(ClipOutput).where(ClipOutput.clip_id == clip_id)).all()
            ov = lenient(OverlaySettings, outs[0].overlay if outs else None).model_dump()
            boxed = [t["text"] for t in e.get("texts") or [] if t.get("box") or t.get("headline")]
            has_title = bool(boxed) or bool(outs and ov["title"]["enabled"] and (outs[0].video_title or "").strip() and not e.get("hide_title"))
            title_text = boxed[0] if boxed else outs[0].video_title if has_title else ""
            facts = dict(source=Path(clip.source_path), start=start, dur=dur, rel=rel, speed=speed,
                         words=[(w["start"] + shift, w["end"] + shift, w["text"]) for w in clip.words or []],
                         captions=bool(ov["captions"]["enabled"] and clip.words and e.get("captions", True)) or bool(e.get("source_has_captions")),
                         title=has_title, title_text=title_text,
                         views=ref.views if ref else None, likes=ref.likes if ref else None, shares=ref.shares if ref else None,
                         posted_at=ref.posted_at if ref else None, stream_clip=bool(ref and ref.platform in STREAM_CLIP_PLATFORMS),
                         hook=hook_span(e, start, dur) if e else None, content=clip.content)
        hook = facts["hook"]
        try:
            db = grade.loudness(facts["source"], facts["start"], facts["dur"], facts["rel"])
            if hook:  # graded as it plays: the hook first
                db = np.concatenate([grade.loudness(facts["source"], facts["start"] + hook[0], hook[1] - hook[0]), db])
        except FFmpegError as e:  # most often a video with no sound track: held back with that reason, still safety-checked
            log.warning("grading failed for clip %s: %s", clip_id, e)
            result = {"score": 0, "tier": "D", "parts": [], "tips": ["Vyral couldn't read this clip's sound. Check the footage has audio."],
                      "screen": {"pass": False, "reasons": ["Vyral couldn't read this clip's sound (it may have none)"]}}
            with self.ctx.db.session() as s:
                clip = s.get(Clip, clip_id)
                if clip:
                    clip.grade = result
            self.check_safety(clip_id)
            return result
        lead = (hook[1] - hook[0]) / facts["speed"] if hook else 0.0

        def at(t: float) -> float:
            return lead + (t - deadair.removed_before(t, facts["rel"])) / facts["speed"]
        words = ([((a - hook[0]) / facts["speed"], (b - hook[0]) / facts["speed"], w) for a, b, w in facts["words"] if hook[0] <= a < hook[1]]
                 if hook else [])
        words += [(at(a), at(b), w) for a, b, w in facts["words"] if 0 <= a < facts["dur"] and not deadair.inside(a, facts["rel"])]
        length = (facts["dur"] - sum(b - a for a, b in facts["rel"])) / facts["speed"] + lead
        if abs(facts["speed"] - 1) > 1e-3:  # speed changes the clip's timing, not its loudness
            db = db[np.round(np.arange(0, len(db), facts["speed"])).astype(int).clip(0, len(db) - 1)] if len(db) else db
        mo, loop = grade.picture(facts["source"], facts["start"], facts["dur"])
        lift = grade.voice_lift(facts["source"], facts["start"], facts["dur"])
        result = grade.grade(db=db, words=words, length=length, has_captions=facts["captions"], has_title=facts["title"], motion=mo, lift=lift, loop=loop, title=facts["title_text"], content=facts["content"],
                             views=facts["views"], likes=facts["likes"], shares=facts["shares"], posted_at=facts["posted_at"],
                             stream_clip=facts["stream_clip"]).to_dict()
        with self.ctx.db.session() as s:
            limits = screen.learned(s)
            if style.current(s):  # your own clips' usual length sets the shortest allowed, if it's shorter
                limits = {**limits, "min_seconds": min(limits["min_seconds"], style.current(s)["length_low"])}
            result["screen"] = screen.check(words, length, limits, result.get("parts") or [])  # watchable on its own? (held back if not)
            clip = s.get(Clip, clip_id)
            if clip:
                clip.grade = result
        self.check_safety(clip_id)
        return result

    def check_safety(self, clip_id: int, game: str | None = None) -> dict | None:
        """Run the pre-post safety check (safety.py) on the clip as it now stands and store it. A failed clip is
        quarantined: it stays failed through later edits and re-renders, and is logged with why."""
        with self.ctx.db.session() as s:  # the picture first (nudity, media/nsfw.py), outside the database: it takes a few seconds
            clip = s.get(Clip, clip_id)
            if not clip:
                return None
            e = clip.edit or {}
            base = clip.source_start or 0.0
            a, b = e.get("start", base), e.get("end", base + (clip.source_duration or 0.0))
            src, seen = clip.source_path, (clip.safety or {}).get("picture") or {}
            cam = e.get("cam") or (list(clip.creator.facecam) if clip.creator and clip.creator.facecam else None)
            face_only = e.get("layout") == "face" and bool(e.get("cam"))
        key = f"{src}|{a:.2f}|{b:.2f}|{'face:' + str(e.get('cam')) if face_only else 'all'}"
        ok = bool(src and Path(src).exists())
        picture = seen if seen.get("key") == key else \
            {**nsfw.scan(Path(src), a, max(b - a, 0.5), e["cam"] if face_only else None), "key": key} if ok else None
        if picture and picture.get("level") == "fail" and not face_only and cam and ok:
            # Nudity in the gameplay: show only the streamer's face (their reaction is what matters) if that's clean.
            alone = nsfw.scan(Path(src), a, max(b - a, 0.5), cam)
            if alone.get("level") == "pass":
                with self.ctx.db.session() as s:
                    clip = s.get(Clip, clip_id)
                    clip.edit = {**(clip.edit or {}), "layout": "face", "cam": cam}
                    outs = [o for o in s.scalars(select(ClipOutput).where(ClipOutput.clip_id == clip_id)) if o.status == "ready"]
                    for o in outs:
                        o.render_state, o.render_error = "rendering", None
                    s.flush()
                    if outs:
                        self.ctx.jobs.enqueue("clip.rerender", {"output_ids": [o.id for o in outs]}, max_attempts=1, session=s)
                    audit(s, "clip.face_only", "clip", clip_id, {"gameplay_score": picture.get("max")})
                picture = {**alone, "key": f"{src}|{a:.2f}|{b:.2f}|face:{cam}",
                           "note": f"The gameplay showed nudity ({picture['max']:.0%} likely), so only the streamer's face is shown"}
        with self.ctx.db.session() as s:
            clip = s.get(Clip, clip_id)
            if not clip:
                return None
            prev = clip.safety or {}
            if picture and picture.get("note"):  # the picture that failed is no longer shown: that quarantine is lifted
                prev = {**prev, "flags": [f for f in prev.get("flags", []) if not f["reason"].startswith("Nudity or sexual content in the picture")]}
            game = game if game is not None else prev.get("game", "")
            outs = s.scalars(select(ClipOutput).where(ClipOutput.clip_id == clip_id)).all()
            e = clip.edit or {}
            texts = [clip.title, *(t["text"] for t in e.get("texts") or []), *(o.video_title for o in outs), *(o.title for o in outs),
                     *(o.description for o in outs), clip.reference.title if clip.reference else ""]
            transformed = bool(clip.words) or any(t.get("headline") or t.get("box") for t in e.get("texts") or [])
            result = safety.check(permission=clip.creator.clip_permission if clip.creator else None, words=clip.words or [],
                                  texts=texts, game=game, reupload_untransformed=bool(clip.reference) and not transformed,
                                  blocklist=load_settings(s).safety.model_dump(), previous=prev, picture=picture)
            result["game"], result["picture"] = game, picture
            clip.safety = result
            if result["status"] == "fail" and prev.get("status") != "fail":
                audit(s, "clip.quarantined", "clip", clip_id, {"reasons": [f"{f['category']}: {f['reason']}" for f in result["flags"] if f["level"] == "fail"]})
        return result

    def _library_files(self, ids: list[int | None]) -> dict[int, tuple[Path, bool]]:
        """Library items that still exist on disk: id -> (file, is a video)."""
        wanted = {i for i in ids if i}
        if not wanted:
            return {}
        with self.ctx.db.session() as s:
            items = s.scalars(select(MediaItem).where(MediaItem.id.in_(wanted))).all()
            return {m.id: (Path(m.path), m.kind == "video") for m in items if Path(m.path).exists()}

    @staticmethod
    def _render_inputs(o: ClipOutput, clip: Clip) -> str:
        """Everything a re-render depends on, to tell whether a finished render is still the latest wanted."""
        return json.dumps([o.format, o.overlay, o.video_title, clip.words, clip.edit], sort_keys=True, default=str)

    @staticmethod
    def _scenes(source: Path, base: float) -> Callable[[float, float], list[float]]:
        """Hard cuts in the picture between x and y seconds from `base` (for preedit.snap_to_cuts)."""
        return lambda x, y: [round(x + t, 3) for t in scene_cuts(source, base + x, y - x)]

    def _loudness(self, source: Path, start: float, dur: float):
        try:
            return grade.loudness(source, start, dur)
        except Exception:
            log.exception("couldn't measure loudness; the pre-edit keeps the clip's length")
            return None

    def preedit_ready(self) -> dict:
        """Give the viral pre-edit to clips already waiting in Ready to Upload. Skips clips that already have it
        and clips the user changed in the editor (their edit wins). Pages already uploaded keep their video."""
        with self.ctx.db.session() as s:
            proc = load_settings(s).processing
            if not proc.viral_preedit:
                return {"skipped": "off"}
            edited = {int(x) for x in s.scalars(select(AuditLog.entity_id).where(AuditLog.action == "clip.edited")) if x.isdigit()}
            old = [c for c in s.scalars(select(Clip).where(Clip.status == "ready"))
                   if (c.edit or {}).get("preedit_version", 1 if (c.edit or {}).get("preedited") else 0) < preedit.VERSION]
            # You asked for every clip to be redone to your answers (version 10), the ones you edited too; after that,
            # your edits win again and edited clips are only screened.
            redo_all = [c.id for c in old if (c.edit or {}).get("preedit_version", 0) < preedit.REDO_EDITED_BELOW]
            ids = [c.id for c in old if c.id not in edited or c.id in redo_all]
            mine = [c.id for c in old if c.id in edited and c.id not in redo_all]
        done, failing = 0, []
        for cid in ids:  # cut again from all the footage kept with it, to the current rules (length, setup, headline)
            try:
                self.widen_clip(cid)
                done += self.preedit_clip(cid, proc.sound_effects == "auto", proc.auto_sound, proc.hook_first, redo=True)
                g = self.grade_clip(cid) or {}
                if not (g.get("screen") or {"pass": True}).get("pass", True):
                    failing.append(cid)
            except Exception:
                log.exception("pre-edit failed for clip %s; it keeps its current edit", cid)
        deleted = self._delete_unposted(failing, "clips.screened_out")
        for cid in mine:  # your edit stays; it's only screened again
            try:
                self.grade_clip(cid)
            except Exception:
                log.exception("re-grading clip %s failed", cid)
        return {"preedited": done, "screened": len(mine), "deleted": deleted}

    def _delete_unposted(self, ids: list[int], why: str) -> int:
        """Deletes these clips and their videos, except any with a page video already posted (kept for its history)."""
        from .api.clips import _delete_files, _remove_clip
        gone, n = [], 0
        with self.ctx.db.session() as s:
            for cid in ids:
                clip = s.get(Clip, cid)
                outs = s.scalars(select(ClipOutput).where(ClipOutput.clip_id == cid)).all() if clip else []
                if not clip or any(o.status == "uploaded" or o.post_url for o in outs):
                    continue
                gone += _remove_clip(s, clip)
                n += 1
            if n:
                audit(s, why, "clip", "", {"deleted": n})
        _delete_files(gone)
        return n

    def widen_clip(self, cid: int) -> bool:
        """A clip shorter than the minimum gets more of the stream around it, from the footage kept with it (stream
        clips keep 8 s before the moment and 3 s after), mostly before it: that's the setup. Its words are heard
        again so the captions cover the new part."""
        with self.ctx.db.session() as s:
            clip = s.get(Clip, cid)
            if not clip or not clip.source_path or not Path(clip.source_path).exists():
                return False
            source, base, dur = Path(clip.source_path), clip.source_start or 0.0, clip.source_duration or 0.0
            least = screen.learned(s)["min_seconds"]
            hints = [clip.creator.name] if clip.creator else []
        if dur >= least:
            return False
        total = probe(source).duration or base + dur
        pre = min(base, least - dur + 2.0)
        post = min(max(0.0, total - base - dur), max(0.0, least - dur - pre + 1.0))
        if pre + post < 1.0:
            return False
        work = self._dir("tmp") / f"widen-{cid}-{random.randrange(1 << 30)}"
        work.mkdir(parents=True, exist_ok=True)
        try:
            words, _ = self._transcribe(source, base - pre, dur + pre + post, work, hints)
        finally:
            shutil.rmtree(work, ignore_errors=True)
        if not words:
            return False  # without the words, captions would stop short: leave it
        with self.ctx.db.session() as s:
            clip = s.get(Clip, cid)
            clip.source_start, clip.source_duration, clip.words = round(base - pre, 3), round(dur + pre + post, 3), [w.to_dict() for w in words]
        return True

    def preedit_clip(self, cid: int, sound: bool = True, choice: str = "", hook: bool = True, redo: bool = False) -> int:
        """redo: cut and title it again from the whole footage (a campaign's rules changed what it should be)."""
        with self.ctx.db.session() as s:
            clip = s.get(Clip, cid)
            if not clip or not clip.source_path or not Path(clip.source_path).exists():
                return 0
            base = clip.source_start or 0.0
            e = dict(clip.edit or ClipEdit(start=base, end=base + (clip.source_duration or 0.0)).model_dump())
            if redo:
                e.update(start=base, end=base + (clip.source_duration or 0.0), preedited=False, preedit_version=0, sounds=[], hook=None, punch=None)
            if redo:  # look again for captions already in the picture (the window may have moved; the check got better)
                burned = onscreen.has_captions(Path(clip.source_path), base, clip.source_duration or 0.0)
                e.update(captions=not burned, source_has_captions=burned)
            fixes = load_settings(s).captions.fixes
            if clip.words:  # names the speech model got wrong, fixed in clips made before (your fixes, then near misses)
                clip.words = [w.to_dict() for w in overlay.fix_names(overlay.fix_words([Word.from_dict(w) for w in clip.words], fixes),
                                                                       known_names(s, fixes))]
            rules = campaigns.clip_rules_of(s, clip)
            min_s, max_s, mine = lengths(s, rules)
            force = {**tuner.pick(s, skip=('headline',)), **obsidian.force(s)}
            words = [Word(w["start"] - (e["start"] - base), w["end"] - (e["start"] - base), w["text"]) for w in clip.words or []]
            source = Path(clip.source_path)
            ref = clip.reference
            tags_from = ref.title if ref else ""  # its hashtags carry over
            creator = clip.creator.name if clip.creator else ""
        db = self._loudness(source, e["start"], e["end"] - e["start"])
        title, quote = titles.make_title(words, creator, preedit.peak_moment(db, 0, e["end"] - e["start"]), rules["overlay_mentions"])
        new = ClipEdit(**preedit.apply(e, words, db, title, quote, sound, choice, hook, min_s, max_s, named=bool(rules["overlay_mentions"]), style=mine, force=force,
                                       talk=deadair.speech(source, e["start"], e["end"] - e["start"]), scenes=self._scenes(source, e["start"]))).model_dump()
        if redo:
            new["caption_y"] = self._caption_spot(source, new, None)  # captions never over a face
        with self.ctx.db.session() as s:
            clip = s.get(Clip, cid)
            clip.edit, clip.title = new, title
            note = campaigns.too_short(rules, new["end"] - new["start"])
            if note and note not in clip.captions_note:
                clip.captions_note = f"{clip.captions_note} {note}".strip()
            outs = [o for o in s.scalars(select(ClipOutput).where(ClipOutput.clip_id == cid)) if o.status == "ready"]
            for o in outs:
                o.title, o.description = describe.build(o.platform, title, tags_from, with_tags(s, dict(o.destination.settings or {}) if o.destination else {}),
                                                       game=(clip.safety or {}).get("game", ""), rules=campaigns.caption_rules(s, clip),
                                                       streamer=streamer_handle(clip.creator))
                o.video_title = title
                o.render_state, o.render_error = "rendering", None
                if redo and o.review == "approved":  # a new cut needs a new look before it's posted
                    o.review, o.review_note, o.reviewed_by = "pending", "Re-cut to the new rules: watch it again", ""
            s.flush()
            if outs:
                self.ctx.jobs.enqueue("clip.rerender", {"output_ids": [o.id for o in outs]}, max_attempts=1, session=s)
            audit(s, "clip.preedited", "clip", cid)
        return 1

    def recut_clip(self, cid: int) -> dict:
        """A clip was tagged to a campaign whose video rules it doesn't follow: cut and title it again to follow them.
        A clip you edited yourself is left as it is (your edit wins), with a note."""
        with self.ctx.db.session() as s:
            proc = load_settings(s).processing
            clip = s.get(Clip, cid)
            if not clip or clip.status != "ready" or campaigns.complies(clip, campaigns.clip_rules_of(s, clip)):
                return {"skipped": "nothing to change"}
            if s.scalar(select(AuditLog.id).where(AuditLog.action == "clip.edited", AuditLog.entity_id == str(cid)).limit(1)) or not proc.viral_preedit:
                note = "Doesn't follow the length or on-screen name a campaign asks for. Fix it in the editor."
                clip.captions_note = clip.captions_note if note in clip.captions_note else f"{clip.captions_note} {note}".strip()
                return {"skipped": "edited by you"}
        return {"recut": self.preedit_clip(cid, proc.sound_effects == "auto", proc.auto_sound, proc.hook_first, redo=True)}

    def restore_lost_outputs(self) -> dict:
        """Give back clips their pages' videos if they have none: an earlier update's database change deleted them
        (the clips and their full-quality footage were kept). Each page that takes the clip's streamer gets its
        output again, re-rendered from the kept footage with the clip's saved edits. Clips whose footage has
        expired can't be restored. Runs at startup; does nothing once every clip has its outputs."""
        restored = []
        with self.ctx.db.session() as s:
            has = select(ClipOutput.id).where(ClipOutput.clip_id == Clip.id).exists()
            for clip in s.scalars(select(Clip).where(Clip.status == "ready", ~has, Clip.expires_at > now())):
                if not clip.source_path or not Path(clip.source_path).exists():
                    continue
                for d in self._pages_of(s, clip):
                    restored.append(self._add_output(s, clip, d).id)
            if restored:
                self.ctx.jobs.enqueue("clip.rerender", {"output_ids": restored}, max_attempts=1, session=s)
                log.warning("restoring %d page videos lost in an earlier update", len(restored))
        return {"restored": len(restored), **self.backfill_general_pages()}

    BACKFILL_KEY = "routing.general_pages_backfilled"

    def backfill_general_pages(self) -> dict:
        """Once: waiting clips (none of their videos posted) get the pages today's routing gives them but they lack,
        like gaming clips that only went to the gaming page and not the general clips page."""
        added = []
        with self.ctx.db.session() as s:
            if s.get(Setting, self.BACKFILL_KEY):
                return {"backfilled": 0}
            posted = select(ClipOutput.id).where(ClipOutput.clip_id == Clip.id, ClipOutput.status == "uploaded").exists()
            for clip in s.scalars(select(Clip).where(Clip.status == "ready", ~posted, Clip.expires_at > now())):
                if not clip.source_path or not Path(clip.source_path).exists():
                    continue
                has = {o.destination_id for o in s.scalars(select(ClipOutput).where(ClipOutput.clip_id == clip.id))}  # a withdrawn page stays off
                added += [self._add_output(s, clip, d).id for d in self._pages_of(s, clip) if d.id not in has]
            if added:
                self.ctx.jobs.enqueue("clip.rerender", {"output_ids": added}, max_attempts=1, session=s)
            s.add(Setting(key=self.BACKFILL_KEY, value={"added": len(added), "at": now().isoformat()}))
        return {"backfilled": len(added)}

    @staticmethod
    def _pages_of(s, clip: Clip) -> list[DestinationAccount]:
        """The pages a clip goes to: its streamer's pages, picked by the clip's kind (else the streamer's)."""
        dests = pages_for(s, {clip.creator_id}) if clip.creator_id else \
            [d for d in s.scalars(select(DestinationAccount).where(DestinationAccount.enabled.is_(True))).unique()]
        own = (clip.creator.content_kind if clip.creator else "") or "regular"
        found = clip.content or {}
        return for_kind(dests, found["page_kind"] if found.get("confidence", 0) >= 0.6 else own, own)

    @staticmethod
    def _add_output(s, clip: Clip, d: DestinationAccount, **fields) -> ClipOutput:
        """A new page video for a clip, to be rendered (clip.rerender) with the page's format and the clip's edit."""
        st = dict(d.settings or {})
        ref = clip.reference
        title, desc = describe.build(d.platform, clip.title, ref.title if ref else "", with_tags(s, st), game=(clip.safety or {}).get("game", ""),
                                     rules=campaigns.caption_rules(s, clip), streamer=streamer_handle(clip.creator))
        o = ClipOutput(clip_id=clip.id, destination_id=d.id, platform=d.platform, title=title, description=desc,
                       video_title=clip.title, overlay=lenient(OverlaySettings, st.get("overlay")).model_dump(),
                       format=dict(st.get("format") or {}), render_state="rendering", **fields)
        s.add(o)
        s.flush()
        return o

    def tune(self) -> dict:
        with self.ctx.db.session() as s:
            out = tuner.learn(s)
        return {"posts": out["posts"], "best": out["best"]}

    def restyle_waiting(self) -> dict:
        """Cut every waiting clip you didn't edit again to your learned style (Settings > Your style > Apply)."""
        with self.ctx.db.session() as s:
            proc = load_settings(s).processing
            edited = {int(x) for x in s.scalars(select(AuditLog.entity_id).where(AuditLog.action == "clip.edited")) if x.isdigit()}
            ids = [c.id for c in s.scalars(select(Clip).where(Clip.status == "ready")) if c.id not in edited]
        done = 0
        for cid in ids:
            try:
                done += self.preedit_clip(cid, proc.sound_effects == "auto", proc.auto_sound, proc.hook_first, redo=True)
            except Exception:
                log.exception("restyling clip %s failed; it keeps its current edit", cid)
        return {"restyled": done}

    def reassign(self, cid: int, creator_id: int) -> dict:
        """The clip is of another streamer than Vyral thought: it's moved to them. Pages that don't take that streamer
        lose their not-yet-posted video (withdrawn, never deleted); pages that do get one; then it's cut and titled
        again for them (their @ and hashtags, their name), and checked again (their clip permission)."""
        with self.ctx.db.session() as s:
            clip, cr = s.get(Clip, cid), s.get(Creator, creator_id)
            if not clip or not cr:
                raise ValueError("No such clip or streamer")
            clip.creator_id = creator_id
            if clip.reference:
                clip.reference.creator_id = creator_id
            s.flush()
            s.expire(clip, ["creator"])
            own = cr.content_kind or "regular"
            found = clip.content or {}
            pages = for_kind(pages_for(s, {creator_id}), found["page_kind"] if found.get("confidence", 0) >= 0.6 else own, own)
            want = {d.id for d in pages}
            withdrawn = 0
            for o in s.scalars(select(ClipOutput).where(ClipOutput.clip_id == cid)).unique():
                if o.status == "ready" and o.destination_id not in want:
                    o.status, o.review_note = "withdrawn", f"Moved to {cr.name}, whose clips don't go to this page"
                    withdrawn += 1
            has = {o.destination_id for o in s.scalars(select(ClipOutput).where(ClipOutput.clip_id == cid, ClipOutput.status != "withdrawn"))}
            added = [self._add_output(s, clip, d) for d in pages if d.id not in has]
            audit(s, "clip.reassigned", "clip", cid, {"to": cr.name, "withdrawn": withdrawn, "added": len(added)})
            proc = load_settings(s).processing
        self.preedit_clip(cid, proc.sound_effects == "auto", proc.auto_sound, proc.hook_first, redo=True)
        self.check_safety(cid)
        return {"streamer": cr.name, "pages_added": len(added), "pages_removed": withdrawn}

    def promote_best(self) -> dict:
        """Pages fed by other pages get the clips that did best there. For each fed page, the posts on its source
        pages from the last 14 days that have been up at least 6 hours are ranked by views an hour; the top share
        (the page's top_percent) that this page doesn't have yet get a video for it, already approved (they were
        approved and posted once, and did well). Needs at least 3 such posts on a source page to judge. Instagram
        numbers come from Muse (report_metrics) or typed in on Analytics; TikTok and YouTube are read by themselves."""
        import math
        made = []
        with self.ctx.db.session() as s:
            fed = [d for d in s.scalars(select(DestinationAccount).where(DestinationAccount.enabled.is_(True))).unique()
                   if (d.settings or {}).get("feeds_from")]
            for d in fed:
                st = dict(d.settings or {})
                has = {o.clip_id for o in s.scalars(select(ClipOutput).where(ClipOutput.destination_id == d.id))}
                for src in st["feeds_from"]:
                    posts = []
                    for o in s.scalars(select(ClipOutput).where(ClipOutput.destination_id == src, ClipOutput.status == "uploaded",
                                                                ClipOutput.uploaded_at >= now() - timedelta(days=14))).unique():
                        hours = (now() - o.uploaded_at).total_seconds() / 3600
                        snap = s.scalar(select(MetricSnapshot).where(MetricSnapshot.output_id == o.id, MetricSnapshot.views.is_not(None))
                                        .order_by(MetricSnapshot.ts.desc()).limit(1))
                        if hours >= 6 and snap:
                            posts.append((snap.views / hours, o.clip_id))
                    if len(posts) < 3:
                        continue
                    posts.sort(reverse=True)
                    for _, cid in posts[:max(1, math.ceil(len(posts) * st.get("top_percent", 25) / 100))]:
                        clip = s.get(Clip, cid)
                        if cid in has or not clip or clip.status != "ready" or not clip.source_path or not Path(clip.source_path).exists():
                            continue
                        o = self._add_output(s, clip, d, review="approved", reviewed_by="promoted",
                                             review_note="Did well on another of your pages")
                        made.append(o.id)
                        has.add(cid)
                        audit(s, "clip.promoted", "clip", cid, {"from": src, "to": d.id})
            if made:
                self.ctx.jobs.enqueue("clip.rerender", {"output_ids": made}, max_attempts=1, session=s)
        return {"promoted": len(made)}

    def _render_stuck(self, output_ids: list[int]) -> None:
        with self.ctx.db.session() as s:
            for oid in output_ids:
                o = s.get(ClipOutput, oid)
                if o and o.render_state == "rendering":
                    o.render_state, o.render_error = "failed", "The re-render got stuck. Save your edit again to retry."

    def rerender(self, output_ids: list[int]) -> dict:
        """Re-render outputs after an edit. Pages with the same format, text style and title share one render, so
        three pages with the same settings cost one encode, not three."""
        done = 0
        groups: dict[str, list[int]] = {}
        with self.ctx.db.session() as s:
            for oid in output_ids:
                o = s.get(ClipOutput, oid)
                if o:
                    key = json.dumps([o.clip_id, o.format, lenient(OverlaySettings, o.overlay).model_dump(), o.video_title], sort_keys=True, default=str)
                    groups.setdefault(key, []).append(oid)
        for ids in groups.values():
            with self.ctx.db.session() as s:
                o = s.get(ClipOutput, ids[0])
                clip = s.get(Clip, o.clip_id)
                if clip.status != "ready" or not clip.source_path or not Path(clip.source_path).exists():
                    for oid in ids:
                        x = s.get(ClipOutput, oid)
                        x.render_state, x.render_error = "failed", "The original footage for this clip has expired."
                    continue
                source, cdir, fmt_raw, ov, vtitle = Path(clip.source_path), Path(clip.files_dir), dict(o.format or {}), dict(o.overlay or {}), o.video_title
                words, start, dur = [Word.from_dict(w) for w in clip.words or []], clip.source_start or 0.0, clip.source_duration or 0.0
                edit = dict(clip.edit) if clip.edit else None
                inputs = {oid: self._render_inputs(s.get(ClipOutput, oid), clip) for oid in ids}
            out = cdir / f"output-{ids[0]}-{int(now().timestamp() * 1000)}.mp4"
            work = self._dir("tmp") / f"rerender-{ids[0]}-{random.randrange(1 << 30)}"
            try:
                _, qc = self._render(source, out, fmt_raw, start, dur, lenient(OverlaySettings, ov).model_dump(), vtitle, words, work, edit)
                info = probe(out)
                olds, kept = [], 0
                with self.ctx.db.session() as s:
                    for oid in ids:
                        o = s.get(ClipOutput, oid)
                        if self._render_inputs(o, s.get(Clip, o.clip_id)) != inputs[oid]:
                            continue  # edited again while this rendered: the newer job renders the latest
                        olds.append(o.file_path)
                        o.file_path, o.width, o.height, o.fps, o.size_bytes = str(out), info.width, info.height, info.fps, out.stat().st_size
                        o.render_state, o.render_error, o.quality = "ready", None, qc
                        kept += 1
                    s.flush()
                    unused = [p for p in set(olds) if p and not s.scalar(select(func.count()).select_from(ClipOutput).where(ClipOutput.file_path == p))]
                if not kept:
                    files.remove_video(out)
                for p in unused:
                    files.remove_video(p)
                done += kept
            except Exception as e:  # never left on "rendering": it fails with the reason, and the other pages carry on
                log.exception("re-render failed for outputs %s", ids)
                msg = str(e)[:300] if isinstance(e, FFmpegError) else f"The re-render failed ({type(e).__name__}: {str(e)[:200]}). Save your edit again to retry."
                with self.ctx.db.session() as s:
                    for oid in ids:
                        x = s.get(ClipOutput, oid)
                        if x:
                            x.render_state, x.render_error = "failed", msg
            finally:
                shutil.rmtree(work, ignore_errors=True)
        for clip_id in {json.loads(k)[0] for k in groups}:
            self.grade_clip(clip_id)  # the edit changed what the clip is: grade it again
        return {"rendered": done}

    # ---------- analytics ----------
    def fetch_metrics(self, output_id: int) -> dict:
        """Read an uploaded post's public numbers (TikTok, YouTube) and store a snapshot."""
        with self.ctx.db.session() as s:
            o = s.get(ClipOutput, output_id)
            if not o or not o.post_url:
                return {"skipped": True}
            url = o.post_url
        post = self.ctx.fetcher.post_details(url)
        with self.ctx.db.session() as s:
            s.add(MetricSnapshot(output_id=output_id, views=post.views, likes=post.likes, comments=post.comments, shares=post.shares))
        return {"views": post.views}

    def detect_posts(self) -> dict:
        """Find what was posted on your TikTok and YouTube pages and link each post to its clip: the clip is marked
        uploaded and its link fills in, so Analytics tracks its views with nothing pasted by hand.
        A post is matched to a video on that same page with no link yet, made before the post went up, of the same
        length (to within a second: captions are now just the @ and hashtags, so most clips of one streamer read
        the same). If several fit, an approved one wins, then the one whose caption matches, then the latest made.
        Instagram, Facebook and X can't be read without logging in: Muse's mark_posted links those."""
        from difflib import SequenceMatcher

        from .api.analytics import link_post

        def norm(text: str) -> str:
            return " ".join(re.sub(r"[^\w\s#@']", " ", (text or "").lower()).split())[:200]

        with self.ctx.db.session() as s:
            pages = [(d.id, d.platform, d.handle.lstrip("@")) for d in s.scalars(select(DestinationAccount).where(
                DestinationAccount.enabled.is_(True), DestinationAccount.platform.in_(("tiktok", "youtube")))).unique() if d.handle]
        lengths: dict[str, float | None] = {}

        def length(path: str | None) -> float | None:
            if path and path not in lengths:
                try:
                    lengths[path] = probe(Path(path)).duration if Path(path).exists() else None
                except FFmpegError:
                    lengths[path] = None
            return lengths.get(path) if path else None

        linked = 0
        for did, platform, handle in pages:
            try:
                posts = self.ctx.fetcher.recent_posts(platform, handle, f"https://www.youtube.com/@{handle}", 30)
            except FetchError as e:
                log.info("couldn't read @%s's posts on %s: %s", handle, platform, e)
                continue
            with self.ctx.db.session() as s:
                known = {(o.post_url or "").split("?")[0].rstrip("/") for o in s.scalars(select(ClipOutput).where(ClipOutput.post_url.is_not(None)))}
            fresh = []
            for p in posts:  # a page's list may leave out each post's length and time: those are read from the post itself
                if p.url.split("?")[0].rstrip("/") in known:
                    continue
                if not p.duration or not p.posted_at:
                    try:
                        p = self.ctx.fetcher.post_details(p.url)
                    except FetchError:
                        continue
                fresh.append(p)
            posts = fresh
            with self.ctx.db.session() as s:
                # Not yet linked: waiting to be posted, or posted by the companion extension without its link.
                waiting = [o for o in s.scalars(select(ClipOutput).where(ClipOutput.destination_id == did, ClipOutput.post_url.is_(None),
                                                                         ClipOutput.status.in_(("ready", "uploaded")), ClipOutput.render_state == "ready")).unique()]
                for p in sorted(posts, key=lambda x: x.posted_at or now()):  # oldest first: each post takes the clip made just before it
                    if not waiting:
                        break
                    fits = [o for o in waiting if (p.posted_at is None or o.created_at <= p.posted_at)
                            and p.duration and (n := length(o.file_path)) and abs(n - p.duration) <= 1.0]
                    if not fits:
                        continue
                    o = max(fits, key=lambda x: (x.review == "approved", SequenceMatcher(None, norm(p.title), norm(x.description)).ratio() > 0.8,
                                                 x.created_at))
                    try:
                        link_post(s, self.ctx.jobs, o, p.url, "auto-detected")
                    except Exception as e:  # a link on the wrong platform: skip it, never stop the rest
                        log.info("auto-detected post %s not linked: %s", p.url, e)
                        continue
                    o.post_check = {"status": "verified", "url": p.url, "at": now().isoformat(), "by": "auto-detected",
                                    "posted_by": handle, "post_caption": (p.title or "")[:200]}  # found on the page itself
                    waiting.remove(o)
                    linked += 1
        return {"linked": linked}

    def verify_posts(self) -> dict:
        """Links that couldn't be opened when they were recorded (TikTok, YouTube) are checked again. One that turns
        out not to be a live post on that page is taken back: the video goes back to waiting, and you're told."""
        from .posting import CHECKABLE, check_post

        with self.ctx.db.session() as s:
            ids = [o.id for o in s.scalars(select(ClipOutput).where(ClipOutput.post_url.is_not(None), ClipOutput.platform.in_(CHECKABLE))).unique()
                   if (o.post_check or {}).get("status") == "unverified"]
        refused = 0
        for oid in ids:
            with self.ctx.db.session() as s:
                o = s.get(ClipOutput, oid)
                chk = {**check_post(s, self.ctx.fetcher, o, o.post_url), "by": (o.post_check or {}).get("by", "")}
                o.post_check = chk
                if chk["status"] == "failed":
                    title = s.get(Clip, o.clip_id).title
                    o.post_url, o.status, o.uploaded_at = None, "ready", None
                    audit(s, "post.claim_refused", "output", oid, {"by": chk["by"], "url": chk["url"], "reason": chk["reason"]})
                    refused += 1
            if chk["status"] == "failed":
                events.emit(self.ctx, "approvals", f"Not actually posted: {title}", body=f"{chk['by'] or 'Someone'} recorded {chk['url']}, but {chk['reason']}. "
                            "It's back in Ready to Upload.", dedupe_key=f"claim:{oid}:{chk['url']}", data={"output_id": oid})
        return {"checked": len(ids), "refused": refused}

    def refresh_metrics(self) -> dict:
        """Every few hours: refresh numbers for posts uploaded in the last 60 days."""
        since = now() - timedelta(days=60)
        with self.ctx.db.session() as s:
            ids = [o.id for o in s.scalars(select(ClipOutput).where(ClipOutput.post_url.is_not(None), ClipOutput.platform.in_(("tiktok", "youtube")),
                                                                        ClipOutput.uploaded_at >= since)).unique()]
        for i, oid in enumerate(ids):
            self.ctx.jobs.enqueue("metrics.fetch", {"output_id": oid}, max_attempts=2, delay=i * random.uniform(3, 8))
        return {"queued": len(ids)}

    # ---------- storage ----------
    def cleanup(self) -> dict:
        """Delete clips and cached media older than the retention period; clear day-old dead ends from Activity."""
        with self.ctx.db.session() as s:
            # Hidden, not deleted: a deleted post would look new on the next check and be tried all over again.
            for r in s.scalars(select(ReferenceVideo).where(ReferenceVideo.status.in_(("no_match", "failed")),
                                                            ReferenceVideo.updated_at < now() - timedelta(days=1))):
                r.status = "removed"
        with self.ctx.db.session() as s:
            days = load_settings(s).storage.retention_days
            cutoff = now() - timedelta(days=days)
            expired, gone = 0, []  # files are deleted after the database is saved: a slow or locked delete holds nothing up
            for clip in s.scalars(select(Clip).where(Clip.status == "ready", Clip.expires_at <= now())).unique():
                for o in s.scalars(select(ClipOutput).where(ClipOutput.clip_id == clip.id)).unique():
                    if o.file_path:
                        gone += [o.file_path, str(Path(o.file_path).with_suffix(".jpg"))]
                    o.file_path, o.status = None, "expired"
                if clip.files_dir:
                    gone.append(clip.files_dir)  # renders + the kept source cut
                clip.status, clip.source_path = "expired", None
                expired += 1
            vods = 0
            for v in s.scalars(select(VodAsset).where(VodAsset.last_used_at <= cutoff)):
                if v.features_path:
                    gone.append(v.features_path)
                s.delete(v)
                vods += 1
            # Finished background jobs are only useful for a few days of history.
            s.execute(delete(Job).where(Job.status.in_(("succeeded", "cancelled", "failed")), Job.finished_at <= now() - timedelta(days=7)))
        for p in gone:
            files.remove(p)
        tmp = self.media / "tmp"
        if tmp.exists():
            for p in tmp.iterdir():
                if datetime.fromtimestamp(p.stat().st_mtime, timezone.utc) < now() - timedelta(hours=12):
                    files.remove(p)
        return {"clips_expired": expired, "streams_forgotten": vods, "events_forgotten": events.cleanup(self.ctx)}


def known_names(s, fixes: list[str] = ()) -> list[str]:
    """Every name Vyral knows, for the speech model and for fixing near misses: your streamers, their channels and
    the right-hand side of your name fixes ("asian jeff => Jason Levine")."""
    out = [f.partition("=>")[2].strip() for f in fixes if "=>" in f]
    for c in s.scalars(select(Creator)):
        out.append(c.name)
        out += [h for h in map(identify.channel_handle, c.vod_channels or []) if h]
    out += [a.username for a in s.scalars(select(SourceAccount).where(SourceAccount.platform.in_(("twitch", "kick", "youtube"))))]
    return [n for n in dict.fromkeys(x.strip() for x in out if x and x.strip())]


def with_tags(s, page_settings: dict) -> dict:
    """A page's settings plus the hashtags your own clips use most (style.py), for its captions. A streamer's name
    learned from your examples (#lacy from a Lacy clip) is left out: each clip gets its own streamer's tag."""
    mine = style.current(s)
    if not mine:
        return page_settings
    return {**page_settings, "learned_tags": [t for t in mine.get("hashtags") or [] if not is_streamer_tag(s, t)]}


def is_streamer_tag(s, tag: str) -> bool:
    """True if this hashtag is one of your streamers' names or channels (#lacy, #jasontheween)."""
    key = re.sub(r"[^a-z0-9]", "", tag.lower())
    return bool(key) and any(re.sub(r"[^a-z0-9]", "", n.lower()) == key for n in known_names(s))


def lengths(s, rules: dict) -> tuple[float, float, dict | None]:
    """(shortest, longest, your style): a campaign's length rules first; inside them, your style's usual range once
    enough of your clips are measured (style.py), else what your reviews taught (screen.py)."""
    lim, mine = screen.learned(s), style.current(s)
    low = min(lim["min_seconds"], mine["length_low"]) if mine else lim["min_seconds"]
    high = max(lim["max_seconds"], mine["length_high"]) if mine else lim["max_seconds"]
    return max(rules["min_seconds"] or 0, low), min(rules["max_seconds"] or high, high), mine


def streamer_handle(creator) -> str:
    """The streamer's channel name for @ and # in captions (Jason -> jasontheween, never "jasonlevine"): from their
    stream link, else their own Twitch or Kick source account, else (only if neither is known) their name."""
    if not creator:
        return ""
    found = next((h for h in map(identify.channel_handle, creator.vod_channels or []) if h), "")
    s = object_session(creator)
    if not found and s is not None:
        own = [a for a in s.scalars(select(SourceAccount).where(SourceAccount.platform.in_(("twitch", "kick")))).unique()
               if (a.creator_ids or [a.creator_id]) == [creator.id]]  # their own channel, not a page that clips several
        found = own[0].username if own else ""
    return found or creator.name


def _hms(sec: float) -> str:
    sec = int(sec)
    return f"{sec // 3600}:{sec % 3600 // 60:02d}:{sec % 60:02d}"


def own_post(s, url: str) -> bool:
    """A link to something you posted: on one of your pages (by @handle), or saved as a clip's post link."""
    import re as _re
    if not url:
        return False
    m = _re.search(r"tiktok\.com/@([\w.-]+)", url, _re.I)
    handles = {(d.handle or "").lstrip("@").lower() for d in s.scalars(select(DestinationAccount)).unique()} - {""}
    if m and m.group(1).lower() in handles:
        return True
    base = url.split("?")[0].rstrip("/")
    return bool(s.scalar(select(ClipOutput.id).where(ClipOutput.post_url.is_not(None), ClipOutput.post_url.like(f"{base}%")).limit(1)))


def _link_platform(url: str) -> str:
    return "youtube" if "youtu" in url else "instagram" if "instagram.com" in url else "tiktok"


def hook_span(edit: dict, start: float, dur: float) -> tuple[float, float] | None:
    """The edit's hook as seconds from `start`, if it's inside the clip and long enough to mean something."""
    h = edit.get("hook")
    if not h:
        return None
    a, b = max(0.0, h[0] - start), min(dur, h[1] - start)
    return (a, b) if b - a >= 1.0 else None


def _obsidian_sync(ctx: Any) -> dict:
    with ctx.db.session() as s:
        return obsidian.sync(s)


def register(ctx: Any) -> Pipeline:
    p = Pipeline(ctx)
    ctx.pipeline = p
    q = ctx.jobs
    q.register("monitor.tick", lambda jc, pl: p.tick())
    q.register("source.check", lambda jc, pl: p.check_source(pl["source_id"]))
    q.register("clip.recut", lambda jc, pl: p.recut_clip(pl["clip_id"]))
    q.register("clip.build", lambda jc, pl: p.build_clip(pl["reference_id"], pl.get("vod_url"), pl.get("waits", 0), jc.cancelled,
                                                         pl.get("allow_duplicate", False)))
    q.register("intake.link", lambda jc, pl: p.intake_link(pl["url"], pl.get("creator_id")))
    # Jobs queued by versions before the events log carry a raw message; they're dropped rather than resent.
    q.register("notify.discord", lambda jc, pl: events.deliver(ctx, pl["event_id"]) if "event_id" in pl else {"skipped": "old format"})
    q.register("storage.cleanup", lambda jc, pl: p.cleanup())
    q.register("longform.make", lambda jc, pl: p.make_longform(pl["longform_id"], jc.cancelled))
    q.register("clips.restore", lambda jc, pl: p.restore_lost_outputs())
    q.register("clips.preedit", lambda jc, pl: p.preedit_ready())
    q.register("clip.rerender", lambda jc, pl: p.rerender(pl["output_ids"]))
    q.register("metrics.fetch", lambda jc, pl: p.fetch_metrics(pl["output_id"]))
    q.register("metrics.refresh", lambda jc, pl: p.refresh_metrics())
    q.register("posts.detect", lambda jc, pl: p.detect_posts())
    q.every("posts.detect", 30 * 60)
    q.register("style.learn", lambda jc, pl: style.learn(ctx, pl["url"]))
    q.register("style.refresh", lambda jc, pl: style.refresh(ctx))
    q.register("obsidian.sync", lambda jc, pl: _obsidian_sync(ctx))
    q.every("obsidian.sync", 600)  # your Obsidian notes and rules, read and written again
    q.register("tuner.learn", lambda jc, pl: p.tune())
    q.every("tuner.learn", 6 * 3600)  # which choices get more views on your pages: the winners become the default
    q.every("style.refresh", 12 * 3600)  # your clips' views keep growing: re-read them so the hits keep counting more
    q.register("style.apply", lambda jc, pl: p.restyle_waiting())
    q.register("clips.purge", lambda jc, pl: p.purge_failing())
    q.every("clips.purge", 60 * 60)
    q.register("review.auto", lambda jc, pl: posting.auto_review(ctx))
    q.every("review.auto", 15 * 60)  # after your first 100 reviews, Vyral approves what you would have
    q.register("pages.promote", lambda jc, pl: p.promote_best())
    q.every("pages.promote", 2 * 3600)
    q.register("posts.verify", lambda jc, pl: p.verify_posts())
    q.every("posts.verify", 60 * 60)
    q.every("metrics.refresh", 3 * 3600)
    q.every("monitor.tick", 60)
    q.every("storage.cleanup", 6 * 3600)
    q.heavy = {"clip.build", "clip.rerender", "longform.make"}
    q.needs_network = {"clip.build", "longform.make", "intake.link", "source.check", "monitor.tick", "metrics.fetch", "metrics.refresh", "notify.discord", "posts.detect", "posts.verify", "style.learn", "style.refresh"}
    # How long a job may go without any progress (a step finished, data downloaded) before it's given up on.
    # Long searches are fine as long as they keep moving.
    q.time_limits = {"longform.make": 20 * 60, "clip.build": 20 * 60, "clip.rerender": 20 * 60, "intake.link": 10 * 60, "source.check": 10 * 60}
    q.on_timeout = {
        "source.check": lambda pl: p._source_failed(pl["source_id"], TimeoutError("it stopped responding"), 10),
        "longform.make": lambda pl: p._lf(pl["longform_id"], "failed", "This stopped making progress for 20 minutes (most likely a download froze). Press Retry."),
        "clip.build": lambda pl: p._set(pl["reference_id"], "failed", "This stopped making progress for 20 minutes (most likely a download froze). Press Retry to try again."),
        "clip.rerender": lambda pl: p._render_stuck(pl.get("output_ids") or []),
    }
    return p

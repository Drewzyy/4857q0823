"""The MCP server Muse connects to: Model Context Protocol over Streamable HTTP, on 127.0.0.1 (this computer only,
the default) or this computer's Tailscale address (Settings), never on every network.

POST http://<address>:<port>/mcp with `Authorization: Bearer <token>`. The token is made on first run and kept in
a file in the data folder only your user can read; Settings shows it. The port is fixed (Settings, default 47821): if it's taken the
server doesn't start and says so in the log, rather than moving somewhere Muse won't look.

Every tool is a thin layer over the app's own code: reads come from the same database the app shows, writes go
through the same rules (posting.py) and the same edit and job flow as the app's buttons (apply_edit, the jobs
queue), each with an audit entry saying Muse did it. No tool deletes anything, and none returns a credential.
"""
from __future__ import annotations

import hmac
import html
import re
import json
import os
import logging
import secrets as pysecrets
import socket
import threading
from datetime import datetime
from pathlib import Path
from typing import Any, Callable

from fastapi import FastAPI, Request
from fastapi.responses import JSONResponse, Response
from sqlalchemy import select
from sqlalchemy.orm import object_session

from . import companion, dropbox, posting, preedit, screen
from .audit import audit
from .api.analytics import HOSTS, link_post
from .api.clips import _live_outputs, apply_edit
from .api.deps import ApiError
from .api.system import load_settings
from .models import Campaign, CampaignClip, Clip, ClipOutput, Creator, DestinationAccount, MetricSnapshot, SourceAccount
from .routing import destination_creator_ids, page_kinds, source_creator_ids
from .schemas import ClipEdit

log = logging.getLogger("clippr.mcp")
TOKEN_FILE = "mcp-token"  # in the data folder, readable by your user only
PROTOCOL = "2025-06-18"
ACTOR = "muse"


def token(ctx) -> str:
    """The bridge's token: made once, kept in a file only your user can read. Not the OS keychain: every update is a
    newly signed app to macOS, so reading a keychain item an older version saved asks for permission and waits for
    an answer. At startup that hung the app after updates."""
    path = ctx.config.data_dir / TOKEN_FILE
    try:
        t = path.read_text().strip()
    except OSError:
        t = ""
    if not t:
        t = pysecrets.token_urlsafe(32)
        path.parent.mkdir(parents=True, exist_ok=True)
        fd = os.open(path, os.O_WRONLY | os.O_CREAT | os.O_TRUNC, 0o600)
        with os.fdopen(fd, "w") as f:
            f.write(t)
    return t


class ToolError(Exception):
    pass


# ---- what tools return -------------------------------------------------------------------------------------

def _out(o: ClipOutput) -> dict:
    d = o.destination
    return {"output_id": o.id, "platform": o.platform, "destination": {"id": d.id, "handle": d.handle, "name": d.display_name} if d else None,
            "file_path": str(Path(o.file_path).resolve()) if o.file_path else None,
            "file_exists": bool(o.file_path and Path(o.file_path).exists()), "render_state": o.render_state,
            "caption": o.description, "title": o.title, "review": o.review, "review_note": o.review_note,
            "post_url": o.post_url, "status": o.status, "quality": o.quality, **_dropbox(o)}


def _dropbox(o: ClipOutput) -> dict:
    """Where the video is in Dropbox, for Muse to fetch it there: status queued | uploading | uploaded | failed, or None."""
    d = dropbox.status_for(object_session(o), o.file_path)
    return {"dropbox_status": d["status"] if d else None, "dropbox_path": d["path"] if d and d["status"] == "uploaded" else None}


def _clip(c: Clip, outs: list[ClipOutput]) -> dict:
    e = c.edit or {}
    ref = c.reference
    return {"clip_id": c.id, "title": c.title, "created_at": c.created_at.isoformat() if c.created_at else None,
            "creator": {"id": c.creator.id, "name": c.creator.name, "kind": c.creator.content_kind} if c.creator else None,
            "kind": (c.content or {}).get("kind"),
            "source": {"platform": ref.platform, "channel": ref.source.username if ref and ref.source else None, "url": ref.url} if ref
            else {"platform": "stream", "channel": None, "url": c.vod_url},
            "duration": round(float(e.get("end", 0)) - float(e.get("start", 0)), 2) if e else c.source_duration,
            "virality_score": (c.grade or {}).get("score"), "virality_tier": (c.grade or {}).get("tier"),
            "safety": (c.safety or {}).get("status"), "outputs": [_out(o) for o in outs]}


def _clips(s, wanted: Callable[[ClipOutput], bool]) -> list[dict]:
    cfg = load_settings(s).posting
    res = []
    for c in s.scalars(select(Clip).where(Clip.status == "ready").order_by(Clip.created_at.desc()).limit(200)).unique():
        live = _live_outputs(s, c.id)
        if posting.held_back(c, cfg.min_virality, you=any(o.review == "approved" and o.reviewed_by == "you" for o in live)):
            continue  # quarantined, no permission, or under the score (unless you approved it): never offered
        outs = [o for o in live if wanted(o) and (o.quality or {}).get("status") != "fail"]  # broken files never offered
        if outs:
            res.append(_clip(c, outs))
    return res


def _get(s, cid: int) -> Clip:
    c = s.get(Clip, cid)
    if not c or not c.edit:
        raise ToolError(f"No clip {cid}")
    return c


def _pick_output(s, c: Clip, destination_id: int | None) -> ClipOutput:
    outs = _live_outputs(s, c.id)
    if destination_id is not None:
        outs = [o for o in outs if o.destination_id == destination_id]
    if len(outs) != 1:
        pages = ", ".join(f"{o.destination_id} ({o.destination.handle if o.destination else o.platform})" for o in _live_outputs(s, c.id))
        raise ToolError(f"Say which page (destination_id): {pages or 'this clip has no pages'}")
    return outs[0]


# ---- tools ---------------------------------------------------------------------------------------------------

def list_ready_clips(ctx, a):
    with ctx.db.session() as s:
        return _clips(s, lambda o: o.status == "ready" and o.render_state == "ready")


def list_clips_for_review(ctx, a):
    with ctx.db.session() as s:
        return _clips(s, lambda o: o.status == "ready" and o.review == "pending" and o.render_state == "ready")


def get_clip(ctx, a):
    with ctx.db.session() as s:
        c = _get(s, a["clip_id"])
        return {**_clip(c, _live_outputs(s, c.id)), "held_back": posting.held_back(c, load_settings(s).posting.min_virality)}


def review_clip(ctx, a):
    with ctx.db.session() as s:
        c = _get(s, a["clip_id"])
        e = ClipEdit.model_validate({"video_height": 0, **(c.edit or {})}).model_dump()
        headline = next((t["text"] for t in e["texts"] if t.get("headline") or t.get("box")), None)
        return {**_clip(c, _live_outputs(s, c.id)), "held_back": posting.held_back(c, load_settings(s).posting.min_virality),
                "transcript": " ".join(w["text"] for w in c.words or []),
                "words": [{"start": round(w["start"], 2), "end": round(w["end"], 2), "text": w["text"]} for w in c.words or []],
                "hook_text": headline, "hook": e.get("hook"), "trim": {"start": e["start"], "end": e["end"]},
                "footage_seconds": round((c.source_start or 0) + (c.source_duration or 0) + 3, 1),
                "grade": c.grade, "safety": c.safety}


def get_safety_check(ctx, a):
    with ctx.db.session() as s:
        c = _get(s, a["clip_id"])
    return ctx.pipeline.check_safety(c.id) or {}


def list_quarantined_clips(ctx, a):
    with ctx.db.session() as s:
        return [{"clip_id": c.id, "title": c.title, "flags": [f for f in (c.safety or {}).get("flags", []) if f["level"] == "fail"]}
                for c in s.scalars(select(Clip).where(Clip.status == "ready")).unique() if (c.safety or {}).get("status") == "fail"]


def list_sources(ctx, a):
    with ctx.db.session() as s:
        names = {c.id: c.name for c in s.scalars(select(Creator))}
        return [{"id": x.id, "platform": x.platform, "handle": x.username, "creators": [names.get(i) for i in source_creator_ids(x)],
                 "monitoring": x.monitoring == "active"} for x in s.scalars(select(SourceAccount)).unique()]


def list_destinations(ctx, a):
    from datetime import timedelta
    from sqlalchemy import func
    since = datetime.now().astimezone() - timedelta(days=1)
    with ctx.db.session() as s:
        names = {c.id: c.name for c in s.scalars(select(Creator))}
        today = dict(s.execute(select(ClipOutput.destination_id, func.count()).where(ClipOutput.uploaded_at >= since)
                               .group_by(ClipOutput.destination_id)).all())
        return [{"id": d.id, "platform": d.platform, "handle": d.handle, "name": d.display_name, "enabled": d.enabled,
                 "creators": [names.get(i) for i in destination_creator_ids(d)], "kinds": page_kinds(d),
                 "auto_post": bool((d.settings or {}).get("auto_post")), "daily_cap": int((d.settings or {}).get("daily_cap", 3)),
                 "posted_last_24h": today.get(d.id, 0)} for d in s.scalars(select(DestinationAccount)).unique()]


def list_campaigns(ctx, a):
    with ctx.db.session() as s:
        tagged: dict[int, list[int]] = {}
        for l in s.scalars(select(CampaignClip)):
            tagged.setdefault(l.campaign_id, []).append(l.clip_id)
        return [{"id": c.id, "name": c.name, "tag": c.tag, "creator": c.creator.name if c.creator else None, "live": c.status == "live",
                 "min_views": c.min_views, "required_hashtags": c.required_hashtags, "must_mention": c.must_mention, "clip_rules": c.clip_rules, "join_url": c.join_url,
                 "tagged_clip_ids": tagged.get(c.id, [])} for c in s.scalars(select(Campaign)).unique()]


def list_funnel_routes(ctx, a):
    """Routes are worked out from each page's streamers and kinds (routing.py): one row per streamer and page."""
    with ctx.db.session() as s:
        pages = list(s.scalars(select(DestinationAccount)).unique())
        return [{"creator": c.name, "kind": c.content_kind, "destination_id": d.id, "destination": d.handle or d.display_name,
                 "on": d.enabled and c.content_kind in page_kinds(d)}
                for c in s.scalars(select(Creator)) for d in pages if c.id in destination_creator_ids(d)]


def update_clip(ctx, a):
    with ctx.db.session() as s:
        c = _get(s, a["clip_id"])
        if (c.safety or {}).get("status") == "fail":
            raise ToolError("Quarantined clips can't be edited back into review")
        changed = []
        if "caption" in a:
            for o in [_pick_output(s, c, a.get("destination_id"))] if a.get("destination_id") is not None else _live_outputs(s, c.id):
                o.description = a["caption"].strip()[:2200]
                if o.review == "approved" and not o.post_url:
                    o.review = "pending"  # approval was for the exact caption
            changed.append("caption")
        e = ClipEdit.model_validate({"video_height": 0, **(c.edit or {})}).model_dump()
        video = False
        if "trim_start" in a or "trim_end" in a:
            e["start"], e["end"] = float(a.get("trim_start", e["start"])), float(a.get("trim_end", e["end"]))
            video = True
        if "hook" in a:
            e["hook"] = a["hook"]
            video = True
        if "hook_text" in a:
            heads = [t for t in e["texts"] if t.get("headline") or t.get("box")]
            text = a["hook_text"].strip()[:200]
            if not text:  # empty: take the headline off the video
                e["texts"] = [t for t in e["texts"] if not (t.get("headline") or t.get("box"))]
            elif heads:
                heads[0]["text"] = text
            else:  # the clip had none (not every clip gets one): add it at the top for the opening seconds
                e["texts"].insert(0, {"text": text, "start": 0, "end": preedit.TITLE_SECONDS + ((e["hook"][1] - e["hook"][0]) if e.get("hook") else 0),
                                      "y_percent": preedit.HEADLINE_Y, "size": preedit.HEADLINE_SIZE, "color": "#141414", "font": "poppins",
                                      "all_caps": False, "outline": 0, "box": True, "headline": True})
            video = True
        if "destination_ids" in a:  # pages left out are taken off this clip (rejected, not deleted)
            keep = set(a["destination_ids"])
            for o in _live_outputs(s, c.id):
                if o.destination_id not in keep and o.review != "rejected":
                    posting.reject(s, o.id, ACTOR, "Not for this page (Muse)")
            changed.append("destinations")
        if video:
            try:
                apply_edit(s, ctx.jobs, c, ClipEdit.model_validate(e), by=ACTOR)
            except Exception as err:  # ApiError and validation alike: say why, change nothing
                raise ToolError(getattr(err, "message", str(err)))
            changed.append("video (re-rendering; the transcript is reused)")
        audit(s, "clip.updated", "clip", c.id, {"by": ACTOR, "changed": changed})
        return {"clip_id": c.id, "changed": changed}


def approve_clip(ctx, a):
    with ctx.db.session() as s:
        c = _get(s, a["clip_id"])
        o = _pick_output(s, c, a.get("destination_id"))
        when = datetime.fromisoformat(a["scheduled_at"]) if a.get("scheduled_at") else None
        o = posting.approve(s, o.id, ACTOR, watched=bool(a.get("watched")), caption=a.get("caption"), scheduled_at=when)
        return _out(o)


def reject_clip(ctx, a):
    with ctx.db.session() as s:
        c = _get(s, a["clip_id"])
        outs = [_pick_output(s, c, a["destination_id"])] if a.get("destination_id") is not None else _live_outputs(s, c.id)
        return [_out(posting.reject(s, o.id, ACTOR, a["reason"], teach=i == 0)) for i, o in enumerate(outs)]  # one note teaches once


def give_feedback(ctx, a):
    """What you think of a clip, approved or not ("good but too long"): the next clips are cut to it."""
    with ctx.db.session() as s:
        c = _get(s, a["clip_id"])
        changed = screen.learn(s, a["note"], c.id)
        audit(s, "clip.feedback", "clip", c.id, {"by": ACTOR, "note": a["note"][:200], "learned": changed})
        from . import obsidian
        obsidian.feedback(s, title=c.title, page="", decision="feedback from Muse", note=a["note"][:500], changed=changed)
        return {"learned": changed, "now": {k: v for k, v in screen.learned(s).items() if k != "history"}}


def get_posting_package(ctx, a):
    with ctx.db.session() as s:
        return posting.package(s, _pick_output(s, _get(s, a["clip_id"]), a.get("destination_id")).id)


def mark_posted(ctx, a):
    """Muse posted an approved video itself: record the link, which counts it as uploaded (analytics, campaigns)."""
    with ctx.db.session() as s:
        o = _pick_output(s, _get(s, a["clip_id"]), a.get("destination_id"))
        if o.review != "approved":
            raise ToolError("Approve it first")
        if not re.match(rf"^https://([\w-]+\.)?{HOSTS.get(o.platform, '')}/", a["post_url"].strip()):
            raise ToolError(f"That isn't a {o.platform.title()} link. Send the link to the post itself.")
        chk = {**posting.check_post(s, ctx.fetcher, o, a["post_url"]), "by": ACTOR}
        if chk["status"] == "failed":  # kept in the posted history as a claim that didn't hold up
            o.post_check = chk
            audit(s, "post.claim_refused", "output", o.id, {"by": ACTOR, "url": chk["url"], "reason": chk["reason"]})
        else:
            try:
                link_post(s, ctx.jobs, o, a["post_url"], ACTOR)
            except ApiError as e:
                raise ToolError(e.message)
            o.post_check = chk
            return {**_out(o), "post_check": chk}
    raise ToolError(f"Not recorded as posted: {chk['reason']}. Post the video, then send the link to the live post.")


def report_metrics(ctx, a):
    """Numbers for a post Vyral can't read itself (Instagram, Facebook, X): views, likes, comments, shares as the post
    shows them now. They feed Analytics and which clips go on to your other pages (promote_best)."""
    with ctx.db.session() as s:
        o = _pick_output(s, _get(s, a["clip_id"]), a.get("destination_id"))
        if not o.post_url:
            raise ToolError("Record the post first with mark_posted")
        nums = {k: int(a[k]) for k in ("views", "likes", "comments", "shares") if a.get(k) is not None}
        if not nums:
            raise ToolError("Send at least views")
        s.add(MetricSnapshot(output_id=o.id, source="muse", **nums))
        audit(s, "metrics.reported", "output", o.id, {"by": ACTOR, **nums})
        return {"output_id": o.id, "recorded": nums}


def set_streamer(ctx, a):
    """The clip is of another streamer than Vyral thought (the "wrong person"): move it to the right one."""
    with ctx.db.session() as s:
        c = _get(s, a["clip_id"])
        cr = s.get(Creator, a["creator_id"])
        if not cr:
            raise ToolError("No such streamer: list_sources shows them")
        cid = c.id
    return ctx.pipeline.reassign(cid, cr.id)


ID = {"clip_id": {"type": "integer"}}
DEST = {"destination_id": {"type": "integer", "description": "Which page; needed when the clip goes to more than one"}}
RO = {"readOnlyHint": True}
TOOLS: dict[str, tuple[Callable, str, dict, list[str], dict]] = {
    "list_ready_clips": (list_ready_clips, "Clips with finished videos, each page's file path, caption, review state and scores. "
                         "Quarantined clips, streamers without clip permission and low scorers are left out.", {}, [], RO),
    "list_clips_for_review": (list_clips_for_review, "Clips waiting for review (same fields as list_ready_clips).", {}, [], RO),
    "get_clip": (get_clip, "Everything about one clip: every page's video, render state, review and post URL.", ID, ["clip_id"], RO),
    "review_clip": (review_clip, "What to review: the videos, transcript with word times, caption, hook (headline and teaser), trim, "
                    "virality grade and safety check.", ID, ["clip_id"], RO),
    "get_safety_check": (get_safety_check, "Runs the safety check now: flagged categories, confidence, the moment (seconds) and "
                         "what can't be machine-checked.", ID, ["clip_id"], RO),
    "list_quarantined_clips": (list_quarantined_clips, "Clips the safety check failed, with why.", {}, [], RO),
    "list_sources": (list_sources, "Watched accounts: platform, handle, streamers, monitoring on or off.", {}, [], RO),
    "list_destinations": (list_destinations, "Pages clips post to: platform, handle, streamers, kinds, enabled, Auto-post (Muse may post approved clips without asking you first), its daily_cap and posted_last_24h: never go over the cap.", {}, [], RO),
    "list_campaigns": (list_campaigns, "Clipping campaigns: tag, streamer, live or ended, minimum views, the hashtags and names a caption "
                       "must have, where to submit, and the clips tagged to each.", {}, [], RO),
    "list_funnel_routes": (list_funnel_routes, "Which streamer's clips go to which page.", {}, [], RO),
    "update_clip": (update_clip, "Change a clip: caption (one page or all), hook_text (the headline, use only words said in the clip), "
                    "hook ([start, end] footage seconds shown first, or null), trim_start/trim_end (footage seconds), destination_ids "
                    "(pages to keep). Video changes re-render without re-transcribing; a changed video needs approving again.",
                    {**ID, **DEST, "caption": {"type": "string", "maxLength": 2200}, "hook_text": {"type": "string", "maxLength": 200, "description": "The headline on the video (top, opening seconds). Adds one if the clip has none; empty takes it off."},
                     "hook": {"type": ["array", "null"], "items": {"type": "number"}, "minItems": 2, "maxItems": 2},
                     "trim_start": {"type": "number"}, "trim_end": {"type": "number"},
                     "destination_ids": {"type": "array", "items": {"type": "integer"}}}, ["clip_id"], {}),
    "approve_clip": (approve_clip, "Approve one page's video for posting. Doesn't post it: post it yourself with get_posting_package, then call mark_posted. "
                     "watched must be true: the picture isn't machine-checked. Optional final caption and scheduled_at (ISO 8601).",
                     {**ID, **DEST, "watched": {"type": "boolean"}, "caption": {"type": "string", "maxLength": 2200},
                      "scheduled_at": {"type": "string"}}, ["clip_id", "watched"], {}),
    "reject_clip": (reject_clip, "Reject a clip (one page, or all of them) with a reason. Say it plainly (too short, too long, boring, "
                    "no context, just screaming): Vyral learns from it and cuts and screens the next clips to match.",
                    {**ID, **DEST, "reason": {"type": "string", "minLength": 1, "maxLength": 500}}, ["clip_id", "reason"], {}),
    "report_metrics": (report_metrics, "For a post Vyral can't read itself (Instagram, Facebook, X): its views, likes, comments and shares "
                       "as the post shows them now. Report them a few times over the first days: the best performers go on to your other pages.",
                       {**ID, **DEST, **{k: {"type": "integer", "minimum": 0} for k in ("views", "likes", "comments", "shares")}},
                       ["clip_id", "views"], {}),
    "set_streamer": (set_streamer, "The clip is of a different streamer than Vyral picked (wrong person): move it to the right one by their "
                     "id (list_sources). Its pages, @, hashtags and title are redone for them.",
                     {**ID, "creator_id": {"type": "integer"}}, ["clip_id", "creator_id"], {}),
    "give_feedback": (give_feedback, "Tell Vyral what you think of a clip without rejecting it (\"good but too long\", \"needs more setup\"). "
                      "It adjusts how the next clips are cut and screened; returns what changed.",
                      {**ID, "note": {"type": "string", "minLength": 1, "maxLength": 500}}, ["clip_id", "note"], {}),
    "get_posting_package": (get_posting_package, "For an approved video: post_after (don't post it before this: posts on one page are spaced out and go out in the daytime posting hours), suggested_sound (TikTok: the song your own clips use most; add it from TikTok's sound picker when posting), file path (and dropbox_path once it's in Dropbox), final caption, page, aspect ratio, duration, schedule. Post it yourself, then call mark_posted.",
                            {**ID, **DEST}, ["clip_id"], RO),
    "mark_posted": (mark_posted, "After you posted an approved video yourself: record its link. Vyral opens the link and only records it if "
                    "it's a live post on that page (TikTok, YouTube; Instagram, Facebook and X are kept as unverified). (https, on that page's platform: TikTok, "
                    "Instagram, YouTube, Facebook or X). Marks it uploaded so analytics and campaigns pick it up.",
                    {**ID, **DEST, "post_url": {"type": "string", "minLength": 8, "maxLength": 500}}, ["clip_id", "post_url"], {}),
}


def _tool_list() -> list[dict]:
    return [{"name": n, "description": d, "inputSchema": {"type": "object", "properties": p, "required": r, "additionalProperties": False},
             "annotations": {**ann, "destructiveHint": False}} for n, (_, d, p, r, ann) in TOOLS.items()]


def handle(ctx, msg: dict) -> dict | None:
    """One JSON-RPC message in, its response out (None for notifications)."""
    mid, method, params = msg.get("id"), msg.get("method", ""), msg.get("params") or {}

    def ok(result):
        return {"jsonrpc": "2.0", "id": mid, "result": result}
    if mid is None:
        return None  # notifications (initialized, cancelled) need no answer
    if method == "initialize":
        return ok({"protocolVersion": params.get("protocolVersion") or PROTOCOL, "capabilities": {"tools": {"listChanged": False}},
                   "serverInfo": {"name": "vyral", "version": "1"},
                   "instructions": "Vyral's clips. Review with review_clip, fix with update_clip, then approve_clip (only after watching) "
                                   "and get_posting_package to post it yourself, then mark_posted with the post's link. Quarantined clips are never offered."})
    if method == "ping":
        return ok({})
    if method == "tools/list":
        return ok({"tools": _tool_list()})
    if method == "tools/call":
        name, args = params.get("name"), params.get("arguments") or {}
        if name not in TOOLS:
            return {"jsonrpc": "2.0", "id": mid, "error": {"code": -32602, "message": f"Unknown tool {name}"}}
        try:
            data = TOOLS[name][0](ctx, args)
            return ok({"content": [{"type": "text", "text": json.dumps(data, default=str)}], "structuredContent": {"result": data}, "isError": False})
        except (ToolError, posting.PostingError, KeyError, ValueError) as e:
            return ok({"content": [{"type": "text", "text": str(e) if not isinstance(e, KeyError) else f"Missing {e}"}], "isError": True})
        except Exception:
            log.exception("MCP tool %s failed", name)
            return ok({"content": [{"type": "text", "text": "Something went wrong in Vyral. Details are in the app log."}], "isError": True})
    return {"jsonrpc": "2.0", "id": mid, "error": {"code": -32601, "message": f"Unknown method {method}"}}


# ---- the phone review page (/m/<key>): the same queue as the app's Ready page, reviewed from your phone ----

PHONE_PAGE = 20  # clips per /list request


def _waiting(s, *where) -> dict[int, list[ClipOutput]]:
    """The app's 'Waiting for review': page videos that are ready, pending, rendered, with a file and not failing the quality
    check, by clip. No cap. Quarantined clips are not waiting (the app hides their review bar), see _phone_clips."""
    res: dict[int, list[ClipOutput]] = {}
    q = select(ClipOutput).where(ClipOutput.status == "ready", ClipOutput.review == "pending", ClipOutput.render_state == "ready", *where)
    for o in s.scalars(q.order_by(ClipOutput.id)).unique():
        if o.file_path and Path(o.file_path).exists() and (o.quality or {}).get("status") != "fail":
            res.setdefault(o.clip_id, []).append(o)
    return res


def _phone_clips(s) -> list[tuple[Clip, list[ClipOutput]]]:
    by = _waiting(s)
    clips = [c for c in s.scalars(select(Clip).where(Clip.id.in_(list(by)))).unique() if (c.safety or {}).get("status") != "fail"]
    clips.sort(key=lambda c: c.created_at.isoformat() if c.created_at else "", reverse=True)
    clips.sort(key=lambda c: (c.grade or {}).get("score") or 0, reverse=True)  # best grade first, then newest
    return [(c, by[c.id]) for c in clips]


def _card(c: Clip, outs: list[ClipOutput], min_virality: int) -> dict:
    e = c.edit or {}
    first = outs[0]
    why = posting.held_back(c, min_virality)
    p = Path(first.file_path)
    return {"oid": first.id, "clip_id": c.id, "title": c.title or "", "caption": first.description or "", "score": (c.grade or {}).get("score"),
            "tier": (c.grade or {}).get("tier"), "length": float(e.get("end", 0)) - float(e.get("start", 0)), "v": int(p.stat().st_mtime),
            "held_back": why, "can_approve": not why or posting.held_back(c, min_virality, you=True) is None,  # posting.approve's own rule
            "pages": [{"oid": o.id, "page": (o.destination.display_name or o.destination.handle) if o.destination else o.platform,
                       "platform": o.platform, "caption": o.description or ""} for o in outs]}


def phone_counts(ctx) -> dict:
    with ctx.db.session() as s:
        got = _phone_clips(s)
    return {"total": len(got), "pages": sum(len(o) for _, o in got)}


def phone_clips(ctx, offset: int = 0, limit: int | None = None) -> dict:
    """One card per clip (a clip going to three pages is one video to watch), a page of them, with the totals."""
    with ctx.db.session() as s:
        got = _phone_clips(s)
        cfg = load_settings(s).posting.min_virality
        return {"total": len(got), "pages": sum(len(o) for _, o in got),
                "clips": [_card(c, o, cfg) for c, o in got[offset:offset + (limit or PHONE_PAGE)]]}


def phone_clip_of(ctx, oid: int) -> dict | None:
    """The card of the clip this page video is waiting in, or None when it isn't waiting (looks up one clip, not the queue)."""
    with ctx.db.session() as s:
        o = s.get(ClipOutput, oid)
        c = s.get(Clip, o.clip_id) if o else None
        outs = _waiting(s, ClipOutput.clip_id == c.id).get(c.id, []) if c and (c.safety or {}).get("status") != "fail" else []
        return _card(c, outs, load_settings(s).posting.min_virality) if any(x.id == oid for x in outs) else None


def phone_file(ctx, oid: int, thumb: bool = False) -> Path | None:
    """The video (or its small poster) of a page video waiting for review, else None. One lookup by id, no queue."""
    with ctx.db.session() as s:
        o = s.get(ClipOutput, oid)
        c = s.get(Clip, o.clip_id) if o else None
        if not c or (c.safety or {}).get("status") == "fail" or not _waiting(s, ClipOutput.id == oid):
            return None
        video = Path(o.file_path)
    if not thumb:
        return video
    cover = video.with_suffix(".jpg")  # the cover picked in the editor, if any
    if cover.exists():
        return cover
    small = video.with_suffix(".phone.jpg")
    if not small.exists() or small.stat().st_mtime < video.stat().st_mtime:  # made once, again after a re-render
        from .media.ffmpeg import run
        try:
            run(["-ss", "0.3", "-i", str(video), "-map", "0:v:0", "-frames:v", "1", "-vf", "scale=360:-2", "-q:v", "5", str(small)], timeout=30)
        except Exception:
            return None
    return small if small.exists() else None


def phone_trim(ctx, oid: int, cut_start: float, cut_end: float) -> None:
    """Shortens the clip from either end (the editor's own save: validated there) and re-renders every page of it."""
    with ctx.db.session() as s:
        o = s.get(ClipOutput, oid)
        c = s.get(Clip, o.clip_id) if o else None
        if not c or not c.edit:
            raise ToolError("That video is gone")
        if (c.safety or {}).get("status") == "fail":
            raise ToolError("Quarantined clips can't be edited back into review")
        if cut_start < 0 or cut_end < 0:
            raise ToolError("Cuts can't be negative")
        e = ClipEdit.model_validate({"video_height": 0, **c.edit}).model_dump()
        e["start"], e["end"] = e["start"] + cut_start, e["end"] - cut_end
        try:
            apply_edit(s, ctx.jobs, c, ClipEdit.model_validate(e), by="you")
        except Exception as err:
            raise ToolError(getattr(err, "message", str(err)))


PHONE_JS = r"""
var B='/m/'+encodeURIComponent(KEY),$=function(i){return document.getElementById(i)},items=[],cur=0,total=0,pages=0,loading=false,muted=true,feed=$('feed'),tick=0;
var IC={heart:'<svg viewBox="0 0 24 24"><path d="M12 20C5 15 3 11.5 3 8.5A4.5 4.5 0 0 1 12 6.6 4.5 4.5 0 0 1 21 8.5C21 11.5 19 15 12 20z"/></svg>',
 bubble:'<svg viewBox="0 0 24 24"><path d="M4 5h16a1 1 0 0 1 1 1v10a1 1 0 0 1-1 1h-8l-5 4v-4H4a1 1 0 0 1-1-1V6a1 1 0 0 1 1-1z"/></svg>',
 share:'<svg viewBox="0 0 24 24"><path d="M13 4l8 7-8 7v-4.2c-5 0-8.2 1.4-10 4.7C3 13 6.500 8.800 13 8V4z"/></svg>',
 x:'<svg viewBox="0 0 24 24"><path d="M6 6l12 12M18 6L6 18" fill="none" stroke="currentColor" stroke-width="2.600" stroke-linecap="round"/></svg>'};
['heart','bubble','share','x'].forEach(function(k){$('i_'+k).innerHTML=IC[k]});
function el(t,c,x){var e=document.createElement(t);if(c)e.className=c;if(x!=null)e.textContent=x;return e}
function say(m,bad){var e=$('toast');e.textContent=m||'';e.className=bad?'bad':'';e.style.opacity=m?1:0;clearTimeout(tick);if(m)tick=setTimeout(function(){e.style.opacity=0},3500)}
function live(){return items.filter(function(c){return !c.done}).length}
function add(c){c.sel={};c.pages.forEach(function(p){c.sel[p.oid]=true});c.cap=c.caption;c.watched=false;c.done=null;c.el=el('div','slide');items.push(c);feed.appendChild(c.el)}
function more(){var have=live();if(loading||(total&&have>=total))return Promise.resolve();loading=true;
  return fetch(B+'/list?offset='+have+'&limit=20',{headers:{Accept:'application/json'}}).then(function(r){return r.json()}).then(function(d){
    total=d.total;pages=d.pages;d.clips.forEach(function(c){if(!items.some(function(x){return x.clip_id==c.clip_id}))add(c)})}).catch(function(){say('Can’t reach Vyral',1)}).then(function(){loading=false})}
function play(v){v.muted=muted;var p=v.play();if(p&&p.catch)p.catch(function(){muted=true;v.muted=true;snd();v.play().catch(function(){})})}
function snd(){$('snd').style.display=muted?'block':'none'}
function seen(c){if(!c.watched){c.watched=true;sync()}}
function mount(){items.forEach(function(c,j){var d=j-cur,s=c.el,img=s.querySelector('img'),v=s.querySelector('video'),u=B+'/thumb/'+c.oid+'?v='+c.v;
  if(Math.abs(d)<=2&&!img){img=el('img');img.alt='';img.src=u;s.insertBefore(img,s.firstChild)}else if(Math.abs(d)>2&&img)img.remove();
  if((d==0||d==1)&&!c.done){if(!v){v=el('video');v.loop=true;v.setAttribute('playsinline','');v.poster=u;v.muted=muted;v.preload='metadata';v.src=B+'/video/'+c.oid+'?v='+c.v;
      v.addEventListener('timeupdate',function(){if(v.duration&&v.currentTime/v.duration>0.8)seen(c)});s.appendChild(v)}
    v.preload=d?'metadata':'auto'}
  else if(v){v.pause();v.removeAttribute('src');v.load();v.remove();v=null}
  if(v){if(d==0)play(v);else v.pause()}})}
function sync(){var c=items[cur],r=$('rail'),n=items.slice(0,cur).filter(function(x){return !x.done}).length+1;
  $('count').textContent=c?Math.min(n,total||n)+' of '+total:'';$('sub').textContent=pages!=total?pages+' page videos':'';
  $('empty').style.display=items.length||loading?'none':'block';r.style.display=$('info').style.display=c?'flex':'none';if(!c)return;
  var h=$('bheart');h.className=c.done=='approved'?'on':(c.watched&&c.can_approve&&!c.done)?'':'off';
  var ns=c.pages.filter(function(p){return c.sel[p.oid]}).map(function(p){return p.page});
  $('name').textContent=ns.length?ns[0]+(ns.length>1?' +'+(ns.length-1):''):'No page picked';
  $('cap').textContent=c.cap||c.title;var g=$('grade');g.textContent=c.score!=null?c.tier+' '+c.score:'';g.style.display=c.score!=null?'inline-block':'none';
  var hb=$('held');hb.textContent=c.held_back?'Held back: '+c.held_back+(c.can_approve?'. You can still approve it.':''):'';hb.style.display=c.held_back?'block':'none'}
function goto(n){feed.scrollTo({top:n*feed.clientHeight,behavior:'smooth'})}
function advance(){var n=cur+1;if(n<items.length)return goto(n);more().then(function(){if(n<items.length)goto(n);else{mount();sync()}})}
var st=0;feed.addEventListener('scroll',function(){clearTimeout(st);st=setTimeout(function(){var n=Math.round(feed.scrollTop/feed.clientHeight);if(n!=cur&&n>=0&&n<items.length){cur=n;mount();sync();if(cur>=items.length-4)more().then(function(){mount();sync()})}},90)});
feed.addEventListener('click',function(e){var v=e.target.closest&&e.target.closest('video');if(!v)return;if(muted){muted=false;items.forEach(function(c){var x=c.el.querySelector('video');if(x)x.muted=false});snd()}else if(v.paused)v.play();else v.pause()});
function post(path,data){return fetch(B+path,{method:'POST',body:new URLSearchParams(data),headers:{Accept:'application/json','Content-Type':'application/x-www-form-urlencoded'}}).then(function(r){return r.json()})}
function res(c,r,kind,label){say(r.msg,!r.ok);if(r.total!=null){total=r.total;pages=r.pages}
  if(!r.ok)return sync();c.done=kind;c.el.appendChild(el('div','done',label));close();mount();sync();setTimeout(advance,kind=='approved'?700:300)}
function act(path,data,kind,label){var c=items[cur];if(!c||c.done)return;post(path+c.oid,data).then(function(r){res(c,r,kind,label)},function(){say('Can’t reach Vyral',1)})}
$('bheart').onclick=function(){var c=items[cur];if(!c||c.done)return;
  if(!c.can_approve)return say(c.held_back?'Held back: '+c.held_back:'This one can’t be approved',1);if(!c.watched)return say('Watch it first (most of it)',1);
  var ps=Object.keys(c.sel).filter(function(k){return c.sel[k]});if(!ps.length)return say('Pick at least one page',1);
  act('/approve/',{watched:'1',pages:ps.join(','),caption:c.cap,original:c.caption},'approved','Approved')};
var sheet=$('sheet');function close(){sheet.className='';$('scrim').style.display='none'}
function open(name){var c=items[cur];if(!c||c.done)return;['sh_edit','sh_pages','sh_no'].forEach(function(n){$(n).style.display=n==name?'block':'none'});
  if(name=='sh_edit'){$('capbox').value=c.cap;var cut=Math.max(0,Math.round((c.length-1)*10)/10);['cut_start','cut_end'].forEach(function(n){var r=$(n);r.max=cut;r.value=0;$('o_'+n).textContent='0.0 s'})}
  if(name=='sh_pages'){var l=$('pglist');l.textContent='';c.pages.forEach(function(p){var row=el('label','prow'),k=document.createElement('input');k.type='checkbox';k.checked=!!c.sel[p.oid];
    k.onchange=function(){c.sel[p.oid]=k.checked;sync()};row.appendChild(el('span','logo',(p.page||'?').charAt(0).toUpperCase()));var t=el('span','pn');t.appendChild(el('b',null,p.page));t.appendChild(el('span','muted',p.platform));row.appendChild(t);row.appendChild(k);l.appendChild(row)})}
  if(name=='sh_no')$('note').value='';sheet.className='open';$('scrim').style.display='block'}
$('bbubble').onclick=function(){open('sh_edit')};$('bshare').onclick=function(){open('sh_pages')};$('bx').onclick=function(){open('sh_no')};$('scrim').onclick=close;
$('capbox').oninput=function(){var c=items[cur];if(c){c.cap=this.value;sync()}};$('save').onclick=close;$('pdone').onclick=close;
['cut_start','cut_end'].forEach(function(n){$(n).oninput=function(){$('o_'+n).textContent=(+this.value).toFixed(1)+' s'}});
$('trim').onclick=function(){act('/trim/',{cut_start:$('cut_start').value,cut_end:$('cut_end').value},'trimmed','Trimmed: re-rendering')};
$('reject').onclick=function(){act('/reject/',{note:$('note').value},'rejected','Rejected')};
$('cap').onclick=function(){this.classList.toggle('open')};
document.addEventListener('keydown',function(e){if(/INPUT|TEXTAREA/.test(e.target.tagName))return;if(e.key=='ArrowDown')goto(cur+1);if(e.key=='ArrowUp')goto(Math.max(0,cur-1))});
setInterval(function(){fetch(B+'/list?offset=0&limit=1',{headers:{Accept:'application/json'}}).then(function(r){return r.json()}).then(function(d){total=d.total;pages=d.pages;
  if(live()<total&&cur>=items.length-4)more().then(function(){mount();sync()});sync()}).catch(function(){})},30000);
snd();more().then(function(){mount();sync()});
"""


def create_app(ctx) -> FastAPI:
    app = FastAPI(docs_url=None, redoc_url=None, openapi_url=None)

    @app.post("/mcp")
    async def mcp(request: Request):
        if request.headers.get("host", "").split(":")[0] not in ("127.0.0.1", "localhost", getattr(ctx.mcp, "host", "")):
            return JSONResponse({"error": "Forbidden host"}, status_code=421)  # only the address it listens on: no DNS rebinding
        given = request.headers.get("authorization", "").removeprefix("Bearer ").strip()
        if not hmac.compare_digest(given.encode(), token(ctx).encode()):
            return JSONResponse({"error": "Missing or invalid token"}, status_code=401)
        try:
            body = await request.json()
        except ValueError:
            return JSONResponse({"jsonrpc": "2.0", "id": None, "error": {"code": -32700, "message": "Parse error"}}, status_code=400)
        from starlette.concurrency import run_in_threadpool  # tools touch the database and files: off the event loop
        if isinstance(body, list):
            out = [r for r in [await run_in_threadpool(handle, ctx, m) for m in body] if r]
        else:
            out = await run_in_threadpool(handle, ctx, body)
        return JSONResponse(out) if out else Response(status_code=202)

    @app.get("/mcp")
    async def no_stream():
        return Response(status_code=405)  # no server-initiated messages: plain request and response

    # ---- the Vyral Companion browser extension (companion.py): the same address and token as Muse ----
    def allowed(request: Request) -> JSONResponse | None:
        if request.headers.get("host", "").split(":")[0] not in ("127.0.0.1", "localhost", getattr(ctx.mcp, "host", "")):
            return JSONResponse({"error": "Forbidden host"}, status_code=421)
        given = request.headers.get("authorization", "").removeprefix("Bearer ").strip()
        if not hmac.compare_digest(given.encode(), token(ctx).encode()):
            return JSONResponse({"error": "Missing or invalid token"}, status_code=401)
        return None

    from starlette.concurrency import run_in_threadpool

    @app.get("/companion/ping")
    async def companion_ping(request: Request):
        """No token and no data: lets the extension tell "can't reach Vyral" apart from a wrong token or address."""
        if request.headers.get("host", "").split(":")[0] not in ("127.0.0.1", "localhost", getattr(ctx.mcp, "host", "")):
            return JSONResponse({"error": "Forbidden host"}, status_code=421)
        return JSONResponse({"ok": True, "app": "vyral"})

    @app.get("/companion/next")
    async def companion_next(request: Request):
        if (bad := allowed(request)):
            return bad
        why: list[str] = []
        def find():
            with ctx.db.session() as s:
                return companion.next_job(s, why, companion._instance(request.query_params.get("instance")))
        job = await run_in_threadpool(find)
        return JSONResponse({"job": job, "why": None if job else (why[0] if why else "no approved videos waiting to post")})

    @app.get("/companion/wait")
    async def companion_wait(request: Request, timeout: float = 25):
        """Long poll: answers as soon as a video is due (checked every second), else after `timeout` seconds, so your
        Approve starts posting within seconds."""
        if (bad := allowed(request)):
            return bad
        import asyncio
        import time
        why: list[str] = []
        def find():
            why.clear()
            with ctx.db.session() as s:
                return companion.next_job(s, why, companion._instance(request.query_params.get("instance")))
        until = time.monotonic() + min(max(timeout, 0.0), 25.0)
        while not (job := await run_in_threadpool(find)) and time.monotonic() < until:
            await asyncio.sleep(1)
        return JSONResponse({"job": job, "why": None if job else (why[0] if why else "no approved videos waiting to post")})

    @app.get("/companion/accounts")
    async def companion_accounts(request: Request):
        if (bad := allowed(request)):
            return bad
        def find():
            with ctx.db.session() as s:
                return companion.accounts(s)
        return JSONResponse({"accounts": await run_in_threadpool(find)})

    @app.post("/companion/status")
    async def companion_status(request: Request):
        if (bad := allowed(request)):
            return bad
        try:
            body = await request.json()
        except ValueError:
            return JSONResponse({"error": "Not JSON"}, status_code=422)
        if not isinstance(body, dict):
            return JSONResponse({"error": "Expected an object"}, status_code=422)
        return JSONResponse(companion.heartbeat(body))

    @app.get("/companion/video/{oid}")
    async def companion_video(oid: int, request: Request):
        if (bad := allowed(request)):
            return bad
        def path():
            with ctx.db.session() as s:
                o = s.get(ClipOutput, oid)
                return o.file_path if o and o.review == "approved" and o.file_path and Path(o.file_path).exists() else None
        p = await run_in_threadpool(path)
        if not p:
            return JSONResponse({"error": "No such approved video"}, status_code=404)
        from fastapi.responses import FileResponse
        return FileResponse(p, media_type="video/mp4", filename=f"vyral-{oid}.mp4")  # to the extension's background page only

    @app.get("/companion/pressed/{oid}")
    async def companion_pressed(oid: int, request: Request):
        if (bad := allowed(request)):
            return bad
        return JSONResponse({"pressed": companion.go_pressed(oid)})

    # ---- posting from your phone: the one-time link in the Discord ping (no token: the link itself is the key) ----
    def phone_page(title: str, body: str) -> Response:
        from fastapi.responses import HTMLResponse
        return HTMLResponse(
            "<!doctype html><html><head><meta charset=utf-8><meta name=viewport content='width=device-width,initial-scale=1,viewport-fit=cover'>"
            f"<title>{html.escape(title)}</title><style>body{{font:16px system-ui;margin:0;padding:20px;background:#0e0e12;color:#eee}}"
            "img{width:100%;max-width:360px;border-radius:12px;display:block;margin:12px auto}pre{white-space:pre-wrap;background:#1b1b22;"
            "padding:12px;border-radius:10px;font:14px system-ui}button{width:100%;padding:18px;font:700 18px system-ui;border:0;"
            "border-radius:12px;background:#fe2c55;color:#fff;margin-top:12px}.muted{color:#999;font-size:13px}"
            "button:disabled{opacity:.4}button.no{background:#333}button.alt{background:#3a3a4a}video{width:100%;max-height:70vh;"
            "border-radius:12px;background:#000}textarea{width:100%;box-sizing:border-box;background:#1b1b22;color:#eee;border:1px solid #333;"
            "border-radius:10px;padding:10px;font:15px system-ui;margin-top:8px}.card{background:#15151b;border-radius:14px;padding:14px;"
            "margin:14px 0}.row{display:flex;gap:8px;align-items:center}.logo{width:32px;height:32px;border-radius:50%;background:#8b5cf6;"
            "display:grid;place-items:center;font-weight:700}.grade{margin-left:auto;background:#3fb67a;color:#000;border-radius:8px;"
            "padding:2px 8px;font-weight:700}.msg{background:#2a2a35;padding:10px;border-radius:10px}label{display:block;margin-top:10px}"
            "input[type=range]{width:100%}summary{margin-top:12px;color:#bbb}a{color:#8b5cf6}"
            "#top{display:flex;justify-content:space-between;align-items:baseline;gap:8px}#top b{font-size:20px}#wrap video{max-height:68dvh;min-height:40dvh;object-fit:contain}"
            ".row button{flex:1;margin-top:0}.msg.bad{background:#5a2330}#card{padding-bottom:40px}</style></head>"
            f"<body>{body}</body></html>", headers={"Cache-Control": "no-store", "Referrer-Policy": "no-referrer"})

    def host_ok(request: Request) -> bool:
        return request.headers.get("host", "").split(":")[0] in ("127.0.0.1", "localhost", getattr(ctx.mcp, "host", ""))

    @app.get("/go/{oid}/{key}")
    async def go_page(oid: int, key: str, request: Request):
        if not host_ok(request) or not companion.go_valid(oid, key):
            return phone_page("Vyral", "<h2>This link has been used or has expired</h2><p class=muted>Each post's link works once, for 3 hours.</p>")
        info = await run_in_threadpool(companion.go_page, ctx, oid)
        if not info:
            return phone_page("Vyral", "<h2>That video is gone</h2>")
        e = html.escape
        return phone_page("Post it?", f"<h2>Post on {e(info['site'])}: {e(info['page'])}</h2><p>{e(info['title'])}</p>"
                          f"<img src='/go/{oid}/{e(key)}/thumb.jpg' alt=''><p class=muted>Caption</p><pre>{e(info['caption'] or '')}</pre>"
                          f"<form method=post action='/go/{oid}/{e(key)}'><button type=submit>Post it</button></form>"
                          "<p class=muted>The upload page on your computer is filled in and waiting: this presses Post there.</p>")

    @app.get("/go/{oid}/{key}/thumb.jpg")
    async def go_thumb(oid: int, key: str, request: Request):
        info = await run_in_threadpool(companion.go_page, ctx, oid) if host_ok(request) and companion.go_valid(oid, key) else None
        thumb = Path(info["thumb"]).with_suffix(".jpg") if info and info["thumb"] else None
        if not thumb or not thumb.exists():
            return Response(status_code=404)
        from fastapi.responses import FileResponse
        return FileResponse(thumb, media_type="image/jpeg", headers={"Cache-Control": "no-store"})

    @app.post("/go/{oid}/{key}")
    async def go_press(oid: int, key: str, request: Request):
        if not host_ok(request) or not companion.go_press(oid, key):
            return phone_page("Vyral", "<h2>This link has been used or has expired</h2>")
        await run_in_threadpool(audit_press, oid)
        return phone_page("Posting", "<h2>Posting now</h2><p class=muted>Your computer presses Post in a few seconds. "
                          "You'll see it in Vyral's Posted history.</p>")

    def audit_press(oid: int) -> None:
        with ctx.db.session() as s:
            audit(s, "clip.posted_from_phone", "output", oid, {})

    @app.post("/companion/result")
    async def companion_result(request: Request):
        if (bad := allowed(request)):
            return bad
        body = await request.json()
        try:
            oid = int(body["output_id"])
            if body.get("attention"):  # waiting for you to press Post, or stopped at a captcha / login: a Discord ping
                out = await run_in_threadpool(companion.attention, ctx, oid, str(body.get("text") or ""),
                                              "stopped" if body.get("stopped") else "ready")
            elif body.get("posted"):
                out = await run_in_threadpool(companion.posted, ctx, oid, (body.get("post_url") or "").strip() or None)
            else:
                out = await run_in_threadpool(companion.failed, ctx, oid, str(body.get("reason") or "unknown"))
        except (KeyError, ValueError, TypeError) as e:
            return JSONResponse({"error": str(e)}, status_code=422)
        return JSONResponse(out)

    # ---- reviewing from your phone: /m/<key> (Settings > Muse & posting makes the key; no cookies, the link is the key) ----
    import time
    from urllib.parse import parse_qs, quote
    bad_keys: dict[str, list[float]] = {}  # client address -> times of wrong keys in the last 10 minutes
    played: set[int] = set()  # videos streamed to the phone page: approving needs one (with the page's own watched flag)

    def phone_gate(request: Request, key: str) -> Response | None:
        if not host_ok(request):
            return JSONResponse({"error": "Forbidden host"}, status_code=421)
        ip, now = request.client.host if request.client else "?", time.monotonic()
        recent = bad_keys[ip] = [t for t in bad_keys.get(ip, []) if now - t < 600]
        if len(recent) >= 10:
            return Response("Too many wrong links. Try again in 10 minutes.", status_code=429)
        if not companion.phone_ok(ctx, key):
            recent.append(now)
            return phone_page("Vyral", "<h2>This link doesn't work</h2><p class=muted>It was revoked or replaced. "
                              "Get the current one in Vyral: Settings, Muse &amp; posting, Review on your phone.</p>")
        return None

    async def form(request: Request) -> dict[str, str]:
        return {k: ",".join(v) if k == "pages" else v[0]  # the ticked pages: all of them
                for k, v in parse_qs((await request.body()).decode("utf-8", "replace"), keep_blank_values=True).items()}

    async def reply(request: Request, key: str, msg: str, ok: bool = True) -> Response:
        """The page's own fetch gets JSON (the message and the new count); a plain form post is sent back to the page."""
        if "application/json" in request.headers.get("accept", ""):
            return JSONResponse({"ok": ok, "msg": msg, **await run_in_threadpool(phone_counts, ctx)}, status_code=200 if ok else 400,
                                headers={"Cache-Control": "no-store"})
        return Response(status_code=303, headers={"Location": f"/m/{quote(key)}?msg={quote(msg)}", "Cache-Control": "no-store"})

    @app.get("/m/{key}")
    async def phone_review(key: str, request: Request):
        if (bad := phone_gate(request, key)):
            return bad
        msg = request.query_params.get("msg")
        body = (
            "<style>html,body{height:100%;overflow:hidden;padding:0;background:#000}"
            "#feed{position:fixed;inset:0;overflow-y:scroll;scroll-snap-type:y mandatory;overscroll-behavior:contain;-webkit-overflow-scrolling:touch}"
            ".slide{position:relative;height:100vh;height:100dvh;scroll-snap-align:start;scroll-snap-stop:always;background:#000;overflow:hidden}"
            ".slide img,.slide video{position:absolute;inset:0;width:100%;height:100%;object-fit:cover;background:transparent;border-radius:0;max-height:none}"
            ".done{position:absolute;inset:0;background:#000b;display:grid;place-items:center;font:700 22px system-ui}"
            "#top{position:fixed;top:0;left:0;right:0;z-index:5;padding:calc(env(safe-area-inset-top) + 8px) 16px 18px;text-align:center;pointer-events:none;"
            "text-shadow:0 1px 3px #000;background:linear-gradient(#0009,transparent)}#count{font-weight:700}#sub{display:block;font-size:12px;color:#ccc}"
            "#snd{display:none;margin-top:4px;font-size:12px;background:#0007;border-radius:10px;padding:3px 10px;display:inline-block}"
            "#rail{position:fixed;right:8px;bottom:calc(env(safe-area-inset-bottom) + 24px);z-index:5;flex-direction:column;gap:16px;align-items:center}"
            "#rail button{width:52px;height:52px;padding:0;margin:0;border-radius:50%;background:#0006;color:#fff;display:grid;place-items:center}"
            "#rail svg{width:28px;height:28px;fill:currentColor}#rail .off{opacity:.45}#rail .on{color:#fe2c55}"
            "#info{position:fixed;left:0;right:76px;bottom:calc(env(safe-area-inset-bottom) + 20px);z-index:5;flex-direction:column;gap:6px;padding:0 14px;"
            "text-shadow:0 1px 3px #000;pointer-events:none}#info>*{pointer-events:auto}#name{font-weight:800;font-size:17px}"
            "#cap{margin:0;font-size:15px;display:-webkit-box;-webkit-line-clamp:2;-webkit-box-orient:vertical;overflow:hidden;white-space:pre-wrap}"
            "#cap.open{display:block;max-height:35dvh;overflow:auto}#info .grade{margin:0;font-size:12px;align-self:flex-start}"
            "#held{display:none;background:#5a2330;border-radius:10px;padding:6px 10px;font-size:13px}"
            "#toast{position:fixed;top:calc(env(safe-area-inset-top) + 56px);left:16px;right:16px;z-index:9;text-align:center;background:#2a2a35;border-radius:12px;"
            "padding:10px;opacity:0;transition:opacity .2s;pointer-events:none}#toast.bad{background:#5a2330}"
            "#empty{position:fixed;inset:0;display:none;place-items:center;text-align:center;padding-top:40vh}"
            "#scrim{display:none;position:fixed;inset:0;z-index:20;background:#0008}"
            "#sheet{position:fixed;left:0;right:0;bottom:0;z-index:21;background:#15151b;border-radius:18px 18px 0 0;padding:16px 16px calc(env(safe-area-inset-bottom) + 16px);"
            "max-height:75dvh;overflow:auto;transform:translateY(105%);transition:transform .2s}#sheet.open{transform:none}"
            ".prow{display:flex;align-items:center;gap:12px;padding:10px 0}.prow .pn{flex:1;display:flex;flex-direction:column}.prow input{width:24px;height:24px}"
            "</style><div id=feed></div>"
            "<div id=top><span id=count></span><span id=sub></span><span id=snd>Tap for sound</span></div>"
            + (f"<p class=msg style='position:fixed;top:90px;left:16px;right:16px;z-index:9'>{html.escape(msg)}</p>" if msg else "")
            + "<div id=toast></div><p id=empty class=muted>Nothing waiting for review.</p>"
            "<div id=rail style='display:none'>"
            "<button id=bheart aria-label='Approve and post' class=off><span id=i_heart></span></button>"
            "<button id=bbubble aria-label='Edit caption and trim'><span id=i_bubble></span></button>"
            "<button id=bshare aria-label='Pages to post to'><span id=i_share></span></button>"
            "<button id=bx aria-label='Reject'><span id=i_x></span></button></div>"
            "<div id=info style='display:none'><span id=held></span><span><span id=grade class=grade></span></span><b id=name></b><p id=cap></p></div>"
            "<div id=scrim></div><div id=sheet>"
            "<div id=sh_edit><p class=muted>Caption (leave it to keep each page's own)</p><textarea id=capbox rows=4 maxlength=2200></textarea>"
            "<label>Cut from the start <span id=o_cut_start>0.0 s</span><input type=range id=cut_start min=0 max=0 step=0.1 value=0></label>"
            "<label>Cut from the end <span id=o_cut_end>0.0 s</span><input type=range id=cut_end min=0 max=0 step=0.1 value=0></label>"
            "<button id=trim class=alt>Trim and re-render</button><button id=save>Save</button></div>"
            "<div id=sh_pages><b>Post to</b><div id=pglist></div><button id=pdone>Done</button></div>"
            "<div id=sh_no><b>Reject</b><textarea id=note rows=3 maxlength=500 placeholder='Why not? (teaches the screener)'></textarea><button id=reject class=no>Reject</button></div></div>"
            f"<script>var KEY={json.dumps(key)};{PHONE_JS}</script>")
        return phone_page("Vyral review", body)

    @app.get("/m/{key}/list")
    async def phone_list(key: str, request: Request, offset: int = 0, limit: int | None = None):
        if (bad := phone_gate(request, key)):
            return bad
        return JSONResponse(await run_in_threadpool(phone_clips, ctx, max(offset, 0), min(max(limit or PHONE_PAGE, 1), 50)), headers={"Cache-Control": "no-store"})

    @app.get("/m/{key}/video/{oid}")
    async def phone_video(key: str, oid: int, request: Request):
        if (bad := phone_gate(request, key)):
            return bad
        p = await run_in_threadpool(phone_file, ctx, oid)
        if not p:
            return Response(status_code=404)
        played.add(oid)
        from fastapi.responses import FileResponse  # ?v=<file time> in the address: a re-render is a new address, so this can be cached
        return FileResponse(p, media_type="video/mp4", headers={"Cache-Control": "private, max-age=3600"})  # answers Range requests (206)

    @app.get("/m/{key}/thumb/{oid}")
    async def phone_thumb(key: str, oid: int, request: Request):
        if (bad := phone_gate(request, key)):
            return bad
        p = await run_in_threadpool(phone_file, ctx, oid, True)
        if not p:
            return Response(status_code=404)
        from fastapi.responses import FileResponse
        return FileResponse(p, media_type="image/jpeg", headers={"Cache-Control": "private, max-age=3600"})

    @app.post("/m/{key}/approve/{oid}")
    async def phone_approve(key: str, oid: int, request: Request):
        if (bad := phone_gate(request, key)):
            return bad
        f = await form(request)
        if f.get("watched") != "1" or oid not in played:
            return await reply(request, key, "Watch the video before approving", False)
        clip = await run_in_threadpool(phone_clip_of, ctx, oid)
        chosen = {int(x) for x in f["pages"].split(",") if x.isdigit()} if "pages" in f else None  # none sent: every page
        oids = [p["oid"] for p in clip["pages"] if chosen is None or p["oid"] in chosen] if clip else []
        if not oids:
            return await reply(request, key, "Pick at least one page", False)
        edited = f.get("caption") if f.get("caption") != f.get("original") else None
        def go():
            names = []
            with ctx.db.session() as s:
                for x in oids:
                    o = posting.approve(s, x, "you", watched=True, caption=edited)
                    names.append((o.destination.display_name or o.destination.handle) if o.destination else o.platform)
            return names
        try:
            pages = await run_in_threadpool(go)
        except posting.PostingError as err:
            return await reply(request, key, str(err), False)
        return await reply(request, key, f"Posting now to {', '.join(pages)}")

    @app.post("/m/{key}/reject/{oid}")
    async def phone_reject(key: str, oid: int, request: Request):
        if (bad := phone_gate(request, key)):
            return bad
        note = (await form(request)).get("note", "").strip() or "Rejected"
        clip = await run_in_threadpool(phone_clip_of, ctx, oid)
        def no():
            with ctx.db.session() as s:
                for i, p in enumerate(clip["pages"] if clip else [{"oid": oid}]):
                    posting.reject(s, p["oid"], "you", note, teach=i == 0)  # one clip, one lesson
        try:
            await run_in_threadpool(no)
        except posting.PostingError as err:
            return await reply(request, key, str(err), False)
        return await reply(request, key, "Rejected. Vyral learns from your note.")

    @app.post("/m/{key}/trim/{oid}")
    async def phone_trim_route(key: str, oid: int, request: Request):
        if (bad := phone_gate(request, key)):
            return bad
        f = await form(request)
        try:
            await run_in_threadpool(phone_trim, ctx, oid, float(f.get("cut_start") or 0), float(f.get("cut_end") or 0))
        except (ToolError, ValueError) as err:
            return await reply(request, key, str(err), False)
        played.discard(oid)
        return await reply(request, key, "Trimmed: re-rendering")

    return app


class Server:
    """Runs the MCP app on <address>:<port> (Settings) in a background thread for as long as Vyral runs."""

    def __init__(self, ctx):
        self.ctx, self.thread, self.server, self.error = ctx, None, None, None

    def start(self) -> None:
        import uvicorn
        with self.ctx.db.session() as s:
            cfg = load_settings(s).posting
        if not cfg.mcp_enabled:
            return
        sock = socket.socket(socket.AF_INET, socket.SOCK_STREAM)
        try:
            sock.bind((cfg.mcp_host, cfg.mcp_port))
        except OSError as e:
            sock.close()
            self.error = (f"Port {cfg.mcp_port} is already in use ({e.strerror}); the MCP server for Muse is off. Pick another port in Settings."
                          if e.errno in (48, 98, 10048) else
                          # Windows (Hyper-V, WSL, Docker) can reserve port ranges: binding then fails with "access denied"
                          f"Windows has reserved port {cfg.mcp_port} for something else ({e.strerror}); the bridge is off. Pick another port in Settings."
                          if e.errno in (10013, 13) and cfg.mcp_host == "127.0.0.1" else
                          f"Can't listen on {cfg.mcp_host} ({e.strerror}): is Tailscale running and is that this computer's Tailscale address?")
            log.error("MCP server not started: %s", self.error)
            return
        socks = [sock]
        if cfg.mcp_host != "127.0.0.1":  # on Tailscale for Muse elsewhere, and on this computer too (the companion extension)
            local = socket.socket(socket.AF_INET, socket.SOCK_STREAM)
            try:
                local.bind(("127.0.0.1", cfg.mcp_port))
                socks.append(local)
            except OSError as e:
                local.close()
                log.warning("the bridge isn't on 127.0.0.1:%s as well (%s)", cfg.mcp_port, e.strerror)
        token(self.ctx)
        self.server = uvicorn.Server(uvicorn.Config(create_app(self.ctx), log_level="warning", access_log=False))
        self.thread = threading.Thread(target=self.server.run, kwargs={"sockets": socks}, name="mcp", daemon=True)
        self.thread.start()
        for _ in range(100):  # ready before anyone is told it's on
            if self.server.started or not self.thread.is_alive():
                break
            threading.Event().wait(0.05)
        if not self.server.started:  # it stopped (or never came up): don't report it as running
            self.server.should_exit = True
            self.server, self.error = None, f"The bridge didn't start on {cfg.mcp_host}:{cfg.mcp_port}; see logs/clippr.log, or try another port in Settings."
            log.error("MCP server not started: %s", self.error)
            return
        self.port, self.host, self.error = cfg.mcp_port, cfg.mcp_host, None
        log.info("MCP server for Muse on http://%s:%s/mcp", cfg.mcp_host, cfg.mcp_port)

    def stop(self) -> None:
        if self.server:
            self.server.should_exit = True
            self.thread.join(timeout=5)
            self.server = None

    def restart(self) -> None:
        self.stop()
        self.start()

    def state(self) -> dict[str, Any]:
        return {"running": bool(self.server), "port": getattr(self, "port", None), "error": self.error}

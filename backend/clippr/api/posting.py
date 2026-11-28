"""The app's side of review and publishing: approve or reject a page's video, and the MCP bridge's status (with its token, so you can give it to Muse). The rules live in ../posting.py."""
from __future__ import annotations

from datetime import datetime
from pathlib import Path
from typing import Literal

import httpx
from fastapi import APIRouter, Depends
from pydantic import BaseModel, Field
from sqlalchemy.orm import Session

from .. import companion, events, mcp, notify, posting, screen, style, tuner
from .deps import ApiError, ctx, db
from .system import load_settings

router = APIRouter()


class ReviewIn(BaseModel):
    decision: Literal["approve", "reject"]
    reason: str = Field("", max_length=500)
    watched: bool = False
    caption: str | None = Field(None, max_length=2200)
    scheduled_at: datetime | None = None


@router.post("/outputs/{oid}/review")
def review(oid: int, body: ReviewIn, c=Depends(ctx), s: Session = Depends(db)):
    try:
        if body.decision == "approve":
            o = posting.approve(s, oid, "you", watched=body.watched, caption=body.caption, scheduled_at=body.scheduled_at)
        else:
            o = posting.reject(s, oid, "you", body.reason or "Rejected")
    except posting.PostingError as e:
        raise ApiError(409, "not_allowed", str(e))
    page = (o.destination.display_name or o.destination.handle) if o.destination else o.platform
    msg = None if body.decision != "approve" else f"Scheduled for {body.scheduled_at:%b %d %H:%M}" if body.scheduled_at else f"Posting now to {page}"
    return {"id": o.id, "review": o.review, "review_note": o.review_note, "message": msg}


@router.get("/bridge")
def bridge(c=Depends(ctx), s: Session = Depends(db)):
    cfg = load_settings(s).posting
    state = c.mcp.state() if c.mcp else {"running": False, "port": None, "error": None}
    return {"mcp": {**state, "enabled": cfg.mcp_enabled, "url": f"http://{cfg.mcp_host}:{cfg.mcp_port}/mcp", "host": cfg.mcp_host, "token": mcp.token(c)}}


@router.post("/bridge/restart")
def restart(c=Depends(ctx)):
    """After changing the MCP port or toggle in Settings."""
    if c.mcp:
        c.mcp.restart()
    return c.mcp.state() if c.mcp else {}


def _tailscale_ip() -> str | None:
    """This computer's Tailscale address from the tailscale CLI, when it's installed; else None (copy it from the app)."""
    import shutil
    import subprocess
    exe = shutil.which("tailscale") or next((p for p in ("/Applications/Tailscale.app/Contents/MacOS/Tailscale",
                                                         r"C:\Program Files\Tailscale\tailscale.exe") if Path(p).exists()), None)
    if not exe:
        return None
    try:
        out = subprocess.run([exe, "ip", "-4"], capture_output=True, text=True, timeout=3).stdout.split()
    except (OSError, subprocess.SubprocessError):
        return None
    return out[0] if out else None


def _phone(c, s: Session) -> dict:
    cfg = load_settings(s).posting
    key = companion.phone_key(c)
    return {"link": f"http://{cfg.mcp_host}:{cfg.mcp_port}/m/{key}" if key else None, "on_tailscale": cfg.mcp_host != "127.0.0.1",
            "bridge_host": cfg.mcp_host, "tailscale_ip": _tailscale_ip(), "bridge_on": cfg.mcp_enabled}


@router.get("/phone")
def phone(c=Depends(ctx), s: Session = Depends(db)):
    """Settings > Muse & posting > Review on your phone."""
    return _phone(c, s)


@router.post("/phone/new")
def phone_new(c=Depends(ctx), s: Session = Depends(db)):
    """A new phone link; the old one stops working."""
    companion.phone_key(c, new=True)
    return _phone(c, s)


@router.delete("/phone")
def phone_revoke(c=Depends(ctx), s: Session = Depends(db)):
    companion.phone_revoke(c)
    return _phone(c, s)


@router.post("/phone/discord")
def phone_discord(c=Depends(ctx), s: Session = Depends(db)):
    """Posts the link to your Discord, to open it on your phone."""
    link = _phone(c, s)["link"]
    hook = events.webhook_for(c.secrets, "approvals")
    if not link:
        raise ApiError(409, "no_link", "Make a phone link first")
    if not hook:
        raise ApiError(409, "no_webhook", "Add a Discord webhook in Settings > Notifications first")
    try:
        with httpx.Client(timeout=15) as http:
            notify.send(http, hook, {"content": f"📱 Review Vyral clips on your phone: {link}"})
    except notify.NotifyError as e:
        raise ApiError(502, "discord_error", str(e))
    except httpx.HTTPError:
        raise ApiError(502, "network", "Couldn't reach Discord. Check your internet connection.")
    return {"ok": True}


@router.get("/learned")
def get_learned(s: Session = Depends(db)):
    """What the screener has learned from your review notes (screen.py), with the note behind each change, and how
    many of your reviews are in (Vyral approves by itself after posting.AUTO_APPROVE_AFTER)."""
    return {**screen.learned(s), "your_reviews": posting.your_reviews(s), "auto_after": posting.AUTO_APPROVE_AFTER}


@router.post("/learned/reset")
def reset_learned(s: Session = Depends(db)):
    screen.reset(s)
    s.flush()
    from .. import obsidian
    obsidian.write_taught(s)  # the vault's playbook forgets it too
    return screen.learned(s)


class StyleLink(BaseModel):
    url: str = Field(min_length=8, max_length=500)


@router.get("/style")
def get_style(s: Session = Depends(db)):
    """Your style (style.py): every clip measured and what was learned from them."""
    return style.view(s)


@router.post("/style/learn")
def learn_style(body: StyleLink, c=Depends(ctx)):
    """Measure one of your clips (a TikTok, Reel or Short link) and add it to your style."""
    url = body.url.strip()
    if not url.startswith("https://"):
        raise ApiError(422, "invalid_input", "Paste the https link to the clip")
    c.jobs.enqueue("style.learn", {"url": url}, max_attempts=2)
    return {"queued": True}


@router.post("/style/forget")
def forget_style(body: StyleLink | None = None, s: Session = Depends(db)):
    """Forget one measured clip, or all of them (back to Vyral's own defaults)."""
    style.forget(s, body.url if body else None)
    return style.view(s)


@router.post("/style/apply")
def apply_style(c=Depends(ctx)):
    """Cut every waiting clip you didn't edit again to your style."""
    c.jobs.enqueue("style.apply", {}, max_attempts=1)
    return {"queued": True}


@router.get("/tuned")
def get_tuned(s: Session = Depends(db)):
    """What Vyral has found gets more views on your pages, and what it's still testing (tuner.py)."""
    return {**tuner.state(s), "names": tuner.NAMES, "min_posts": tuner.MIN_POSTS}


@router.post("/tuned/reset")
def reset_tuned(s: Session = Depends(db)):
    tuner.reset(s)
    s.flush()
    from .. import obsidian
    obsidian.write_taught(s)  # the vault's playbook forgets it too
    return {**tuner.state(s), "names": tuner.NAMES, "min_posts": tuner.MIN_POSTS}


@router.get("/companion")
def companion_status(s: Session = Depends(db), c=Depends(ctx)):
    """Is the Chrome extension connected, which version, its folder, and each page's signed-in light."""
    from .. import companion
    return companion.status(s, c.config.data_dir)


@router.post("/companion/folder")
def companion_folder(c=Depends(ctx)):
    """Makes sure the extension's folder is up to date and shows it (desktop), for Chrome's Load unpacked."""
    from .clips import _reveal
    from .. import companion
    try:
        out = companion.install(c.config.data_dir)
    except OSError as e:
        raise ApiError(422, "folder", f"Couldn't update the extension folder ({e.strerror or e})")
    if c.config.desktop_mode:
        _reveal(Path(out["folder"]))
    return out


@router.post("/companion/extension")
def save_extension(c=Depends(ctx)):
    """Puts the Vyral Companion browser extension in Downloads (or your save folder's folder) and shows it, ready to
    load in Chrome: chrome://extensions, Developer mode on, Load unpacked, pick this folder."""
    import shutil
    from .clips import _reveal
    from .system import save_folder
    from .. import companion
    src = companion.extension_dir()
    if not src:
        raise ApiError(410, "missing", "The extension isn't in this copy of Vyral")
    with c.db.session() as s:
        dest = save_folder(load_settings(s)).parent / "Vyral Companion"
    try:
        shutil.rmtree(dest, ignore_errors=True)
        shutil.copytree(src, dest)
    except OSError as e:
        raise ApiError(422, "folder", f"Couldn't save it to {dest} ({e.strerror or e})")
    if c.config.desktop_mode:
        _reveal(dest)
    return {"path": str(dest)}

"""Reviewing from your phone: /m/<key> on the bridge (key, host, watched, posting rules, video Range) and its Discord link."""
from pathlib import Path

from fastapi.testclient import TestClient

from clippr import companion, mcp, notify
from clippr.models import Clip, ClipOutput
from test_mcp import _clip

H = {"Host": "127.0.0.1:47821"}


def _setup(env):
    ctx, c, fake = env
    cid, tt, yt = _clip(ctx, c, fake)
    key = companion.phone_key(ctx, new=True)
    return ctx, c, cid, TestClient(mcp.create_app(ctx)), key


def _oids(mc, key):
    """The first page video of every waiting clip, from the JSON list the page fetches."""
    return [c["oid"] for c in mc.get(f"/m/{key}/list?limit=50", headers=H).json()["clips"]]


def test_key_host_watched_rules_and_range(env, monkeypatch):
    ctx, c, cid, mc, key = _setup(env)
    oids = _oids(mc, key)
    assert oids, "the waiting videos are listed"
    oid = oids[0]

    # Wrong key, wrong host: refused. The key is compared in constant time.
    calls = []
    import hmac
    orig = hmac.compare_digest
    monkeypatch.setattr(hmac, "compare_digest", lambda a, b: calls.append(1) or orig(a, b))
    assert "doesn't work" in mc.get("/m/wrong", headers=H).text and calls
    assert mc.get(f"/m/{key}", headers={"Host": "evil.com"}).status_code == 421
    assert mc.get(f"/m/wrong/video/{oid}", headers=H).status_code == 200 and b"doesn't work" in mc.get(f"/m/wrong/video/{oid}", headers=H).content

    # Approve needs the video watched: the page's flag and the stream served to it.
    r = mc.post(f"/m/{key}/approve/{oid}", data={"watched": "1", "caption": "x"}, headers=H, follow_redirects=False)
    assert r.status_code == 303 and "Watch" in r.headers["location"]
    with ctx.db.session() as s:
        path = Path(s.get(ClipOutput, oid).file_path)
    r = mc.get(f"/m/{key}/video/{oid}", headers={**H, "Range": "bytes=10-109"})
    assert r.status_code == 206 and r.content == path.read_bytes()[10:110]
    r = mc.post(f"/m/{key}/approve/{oid}", data={"watched": "0"}, headers=H, follow_redirects=False)
    assert "Watch" in r.headers["location"]

    # Held back (quarantined) is refused by posting's own rules.
    with ctx.db.session() as s:
        s.get(Clip, cid).safety = {"status": "fail", "flags": []}
    r = mc.post(f"/m/{key}/approve/{oid}", data={"watched": "1"}, headers=H, follow_redirects=False)
    assert "Posting now" not in r.headers["location"]
    with ctx.db.session() as s:
        assert s.get(ClipOutput, oid).review == "pending"
        s.get(Clip, cid).safety = {"status": "pass", "flags": []}

    r = mc.post(f"/m/{key}/approve/{oid}", data={"watched": "1", "caption": "from my phone"}, headers=H, follow_redirects=False)
    assert "Posting" in r.headers["location"]
    with ctx.db.session() as s:
        o = s.get(ClipOutput, oid)
        assert (o.review, o.reviewed_by, o.description) == ("approved", "you", "from my phone")

    # Reject goes through posting.reject (note kept, screener taught).
    if len(oids) > 1:
        mc.post(f"/m/{key}/reject/{oids[1]}", data={"note": "too short"}, headers=H)
        with ctx.db.session() as s:
            assert (s.get(ClipOutput, oids[1]).review, s.get(ClipOutput, oids[1]).review_note) == ("rejected", "too short")

    # Revoked: the link stops working.
    companion.phone_revoke(ctx)
    assert "doesn't work" in mc.get(f"/m/{key}", headers=H).text


def test_wrong_keys_are_rate_limited(env):
    ctx, c, fake = env
    companion.phone_key(ctx, new=True)
    mc = TestClient(mcp.create_app(ctx))
    for _ in range(10):
        mc.get("/m/nope", headers=H)
    assert mc.get("/m/nope", headers=H).status_code == 429


def test_discord_ping_links_the_phone_page_only_on_tailscale(env):
    ctx, c, fake = env
    ctx.mcp.host, ctx.mcp.port = "127.0.0.1", 47821  # as a running bridge reports it
    key = companion.phone_key(ctx, new=True)
    assert companion.phone_link(ctx) is None
    ctx.mcp.host = "100.115.250.79"
    link = companion.phone_link(ctx)
    assert link == f"http://100.115.250.79:47821/m/{key}"
    assert link in notify.ready_message("t", None, [], review_link=link)["embeds"][0]["description"]
    assert "Review on phone" not in notify.ready_message("t", None, [])["embeds"][0]["description"]
    companion.phone_revoke(ctx)
    assert companion.phone_link(ctx) is None


def test_a_clip_for_two_pages_is_one_card_and_approving_posts_the_ticked_pages(env):
    ctx, c, cid, mc, key = _setup(env)  # this clip goes to a TikTok page and a YouTube page
    cards = mcp.phone_clips(ctx)["clips"]
    assert len(cards) == 1 and len(cards[0]["pages"]) == 2 and len(_oids(mc, key)) == 1  # one video to watch, not two
    first, second = (p["oid"] for p in cards[0]["pages"])
    mc.get(f"/m/{key}/video/{first}", headers=H)
    r = mc.post(f"/m/{key}/approve/{first}", data={"watched": "1", "pages": str(second), "caption": "x", "original": "x"},
                headers=H, follow_redirects=False)
    assert "Posting%20now" in r.headers["location"]
    with ctx.db.session() as s:
        assert s.get(ClipOutput, second).review == "approved" and s.get(ClipOutput, first).review == "pending"  # only the ticked one


def _more_clips(ctx, cid, n):
    """n more ready clips (copies of the first, each with its own video file and page videos)."""
    import shutil
    with ctx.db.session() as s:
        src = s.get(Clip, cid)
        for k in range(n):
            c = Clip(**{col.name: getattr(src, col.name) for col in Clip.__table__.columns if col.name not in ("id", "created_at")})
            s.add(c)
            s.flush()
            for o in s.query(ClipOutput).filter(ClipOutput.clip_id == cid).all():
                new = Path(o.file_path).with_name(f"copy{k}-{o.id}.mp4")
                shutil.copyfile(o.file_path, new)
                s.add(ClipOutput(**{col.name: getattr(o, col.name) for col in ClipOutput.__table__.columns if col.name not in ("id", "file_path", "clip_id")},
                                 clip_id=c.id, file_path=str(new)))


def test_count_matches_the_app_and_the_list_pages_without_a_cap(env, monkeypatch):
    ctx, c, cid, mc, key = _setup(env)
    _more_clips(ctx, cid, 4)
    monkeypatch.setattr(mcp, "PHONE_PAGE", 2)
    first = mc.get(f"/m/{key}/list", headers=H).json()
    app = [o for cl in c.get("/api/clips").json() for o in cl["outputs"] if o["status"] == "ready" and o["review"] == "pending"]
    assert (first["total"], first["pages"]) == (5, len(app)) and len(first["clips"]) == 2  # the app's waiting set, a page of it
    seen = [x["clip_id"] for off in (0, 2, 4) for x in mc.get(f"/m/{key}/list?offset={off}", headers=H).json()["clips"]]
    assert len(seen) == len(set(seen)) == 5
    # A clip the screener holds back is still shown, with its reason; you may approve it (you=True rules) unless it is quarantined.
    with ctx.db.session() as s:
        s.get(Clip, cid).grade = {"score": 5, "tier": "D", "screen": {"pass": True, "reasons": []}}
    held = next(x for x in mc.get(f"/m/{key}/list?limit=50", headers=H).json()["clips"] if x["clip_id"] == cid)
    assert held["held_back"] and held["can_approve"]
    with ctx.db.session() as s:
        s.get(Clip, cid).safety = {"status": "fail", "flags": []}
    assert mc.get(f"/m/{key}/list", headers=H).json()["total"] == 4  # quarantined: not waiting in the app either


def test_video_and_thumb_look_up_one_output_and_refuse_what_is_not_waiting(env, monkeypatch):
    ctx, c, cid, mc, key = _setup(env)
    oid = _oids(mc, key)[0]
    monkeypatch.setattr(mcp, "_phone_clips", lambda s: 1 / 0)  # the fast path never builds the queue
    assert mc.get(f"/m/{key}/video/{oid}", headers=H).status_code == 200
    t = mc.get(f"/m/{key}/thumb/{oid}", headers=H)
    assert t.status_code == 200 and t.headers["content-type"] == "image/jpeg" and t.content[:2] == b"\xff\xd8"
    with ctx.db.session() as s:
        s.get(ClipOutput, oid).review = "approved"
    assert mc.get(f"/m/{key}/video/{oid}", headers=H).status_code == 404 and mc.get(f"/m/{key}/thumb/{oid}", headers=H).status_code == 404
    with ctx.db.session() as s:
        o = s.get(ClipOutput, oid)
        o.review = "pending"
        s.get(Clip, o.clip_id).safety = {"status": "fail", "flags": []}
    assert mc.get(f"/m/{key}/video/{oid}", headers=H).status_code == 404
    assert mc.get(f"/m/{key}/video/999999", headers=H).status_code == 404


def test_json_approve_and_reject_return_the_new_count(env):
    ctx, c, cid, mc, key = _setup(env)
    _more_clips(ctx, cid, 2)
    first, second = _oids(mc, key)[:2]
    J = {**H, "Accept": "application/json"}
    r = mc.post(f"/m/{key}/approve/{first}", data={"watched": "1"}, headers=J)
    assert r.status_code == 400 and not r.json()["ok"] and r.json()["total"] == 3  # not played yet
    mc.get(f"/m/{key}/video/{first}", headers=H)
    r = mc.post(f"/m/{key}/approve/{first}", data={"watched": "1", "caption": "x", "original": "x"}, headers=J)
    assert r.status_code == 200 and r.json()["ok"] and r.json()["total"] == 2
    r = mc.post(f"/m/{key}/reject/{second}", data={"note": "boring"}, headers=J)
    assert r.json()["total"] == 1
    assert mc.get(f"/m/{key}/list", headers=H).json()["total"] == 1


def test_the_feed_page_is_one_shell_with_the_rail_and_no_videos_in_it(env):
    ctx, c, cid, mc, key = _setup(env)
    page = mc.get(f"/m/{key}", headers=H).text
    assert "id=feed" in page and "id=bheart" in page and "viewport-fit=cover" in page and "<video" not in page.split("<script>")[0]  # videos are made by the page, one at a time
    assert "—" not in page

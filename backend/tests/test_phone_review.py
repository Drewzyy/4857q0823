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
    page = mc.get(f"/m/{key}", headers=H).text
    return [int(x.split("'")[0]) for x in page.split(f"/m/{key}/video/")[1:]]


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
    path = Path(next(i for i in mcp.phone_queue(ctx) if i["oid"] == oid)["file"])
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
    cards = mcp.phone_clips(ctx)
    assert len(cards) == 1 and len(cards[0]["pages"]) == 2 and len(_oids(mc, key)) == 1  # one video to watch, not two
    first, second = (p["oid"] for p in cards[0]["pages"])
    mc.get(f"/m/{key}/video/{first}", headers=H)
    r = mc.post(f"/m/{key}/approve/{first}", data={"watched": "1", "pages": str(second), "caption": "x", "original": "x"},
                headers=H, follow_redirects=False)
    assert "Posting%20now" in r.headers["location"]
    with ctx.db.session() as s:
        assert s.get(ClipOutput, second).review == "approved" and s.get(ClipOutput, first).review == "pending"  # only the ticked one

"""The Chrome extension's heartbeat, the per-page lights, the connected timeout, and the extension folder it loads from."""
import json
from datetime import datetime, timedelta, timezone

from fastapi.testclient import TestClient

from clippr import companion, mcp
from clippr.models import DestinationAccount


def _bridge(ctx):
    return TestClient(mcp.create_app(ctx), base_url="http://127.0.0.1:47821"), {"Authorization": f"Bearer {mcp.token(ctx)}"}


def test_light_rules_match_the_extension():
    acc = {"handle": "@mypage", "display_name": "My page"}
    assert companion.light(acc, None)[0] == "amber"
    assert companion.light(acc, {"signedIn": None})[0] == "amber"
    assert companion.light(acc, {"signedIn": False}) == ("grey", "Not signed in")
    assert companion.light(acc, {"signedIn": True})[0] == "amber"
    assert companion.light(acc, {"signedIn": True, "handle": "@MyPage"})[0] == "green"
    assert companion.light(acc, {"signedIn": True, "name": "my page"})[0] == "green"
    assert companion.light(acc, {"signedIn": True, "handle": "@other"}) == ("amber", "Signed in as @other: switch account")


def test_heartbeat_needs_the_token_and_shows_in_the_app(client, ctx, monkeypatch):
    companion._beats.clear()
    with ctx.db.session() as s:
        s.add(DestinationAccount(platform="tiktok", external_id="a", handle="@mypage", display_name="My page", settings={}))
        s.add(DestinationAccount(platform="youtube", external_id="b", handle="", display_name="Kai Clips", settings={}))
    assert not client.get("/api/companion").json()["connected"]
    mc, auth = _bridge(ctx)
    body = {"version": "1.2.0", "enabled": True, "every": 5, "seen": {
        "tiktok": {"signedIn": True, "handle": "@mypage", "at": "x"}, "youtube": {"signedIn": False}, "evil": {"signedIn": True}}}
    assert mc.post("/companion/status", json=body).status_code == 401
    assert mc.post("/companion/status", json=[1], headers=auth).status_code == 422
    r = mc.post("/companion/status", json=body, headers=auth).json()
    assert r["bundled_version"] == json.loads((companion.extension_dir() / "manifest.json").read_text())["version"]
    st = client.get("/api/companion").json()
    assert st["connected"] and st["version"] == "1.2.0" and st["enabled"] and st["folder"].endswith("chrome-extension")
    lights = {a["platform"]: a["light"] for a in st["accounts"]}
    assert lights == {"tiktok": "green", "youtube": "grey"}
    companion._beats[""]["at"] = datetime.now(timezone.utc) - timedelta(minutes=11)  # more than twice its 5 minute tick
    st = client.get("/api/companion").json()
    assert not st["connected"] and st["last_seen"] and {a["light"] for a in st["accounts"]} == {"amber"}


def test_extension_folder_copied_only_when_the_version_changes(tmp_path, monkeypatch):
    src = tmp_path / "bundled"
    src.mkdir()
    (src / "manifest.json").write_text(json.dumps({"version": "1.0.0"}))
    (src / "background.js").write_text("// one")
    monkeypatch.setattr(companion, "extension_dir", lambda: src)
    data = tmp_path / "data"
    assert companion.install(data)["copied"]
    dest = data / "chrome-extension"
    assert (dest / "background.js").read_text() == "// one"
    (dest / "mine.txt").write_text("left alone")
    assert not companion.install(data)["copied"] and (dest / "mine.txt").exists()  # same version: untouched
    (src / "manifest.json").write_text(json.dumps({"version": "1.1.0"}))
    (src / "background.js").write_text("// two")
    assert companion.install(data)["copied"]
    assert (dest / "background.js").read_text() == "// two" and not (dest / "mine.txt").exists()
    assert sorted(p.name for p in data.iterdir()) == ["chrome-extension"]  # no temp or old copies left behind
    monkeypatch.setattr(companion, "extension_dir", lambda: None)
    assert not companion.install(data)["copied"] and companion.bundled_version() is None


def test_ping_needs_no_token_but_everything_else_still_does(ctx):
    from fastapi.testclient import TestClient
    mc = TestClient(mcp.create_app(ctx), base_url="http://127.0.0.1:47821")
    assert mc.get("/companion/ping").json() == {"ok": True, "app": "vyral"}
    assert mc.get("/companion/ping", headers={"Host": "evil.com"}).status_code == 421
    for method, path in (("get", "/companion/next"), ("get", "/companion/accounts"), ("post", "/companion/status"),
                         ("get", "/companion/video/1"), ("post", "/companion/result")):
        assert getattr(mc, method)(path, headers={"Authorization": "Bearer wrong"}).status_code == 401, path
    assert mc.get("/companion/accounts", headers={"Authorization": f"Bearer {mcp.token(ctx)}"}).status_code == 200


# ---- several Chrome profiles ----
def _two_tiktok_jobs(ctx, tmp_path, monkeypatch):
    from clippr.models import Clip, ClipOutput
    monkeypatch.setattr("clippr.media.ffmpeg.probe", lambda p: type("I", (), {"duration": 40.0})())
    (tmp_path / "v.mp4").write_bytes(b"x")
    ids = {}
    with ctx.db.session() as s:
        for h in ("@one", "@two"):
            d = DestinationAccount(platform="tiktok", external_id=h, handle=h, display_name=h, settings={})
            s.add(d)
            s.flush()
            c = Clip(expires_at=datetime.now(timezone.utc) + timedelta(days=9), files_dir=str(tmp_path), title="t",
                     source_path=str(tmp_path / "v.mp4"), grade={"score": 80, "screen": {"pass": True}}, safety={"status": "pass"})
            s.add(c)
            s.flush()
            o = ClipOutput(clip_id=c.id, destination_id=d.id, platform="tiktok", status="ready", render_state="ready", review="approved",
                           reviewed_by="you", quality={"status": "pass"}, file_path=str(tmp_path / "v.mp4"), description="hi")
            s.add(o)
            s.flush()
            ids[h] = o.id
    companion._beats.clear()
    companion._leases.clear()
    return ids


def _beat(inst, handle, label=""):
    seen = {"tiktok": {"signedIn": True, "handle": handle}} if handle else {"tiktok": {"signedIn": None}}
    companion.heartbeat({"instance": inst, "label": label, "version": "1", "enabled": True, "seen": seen})


def _next(ctx, inst):
    why = []
    with ctx.db.session() as s:
        job = companion.next_job(s, why, inst)
    return job and job["output_id"], why


def test_each_profile_gets_only_its_own_accounts_job(ctx, tmp_path, monkeypatch):
    ids = _two_tiktok_jobs(ctx, tmp_path, monkeypatch)
    _beat("a", "@one", "TikTok 1")
    _beat("b", "@two", "TikTok 2")
    assert _next(ctx, "a")[0] == ids["@one"] and _next(ctx, "b")[0] == ids["@two"]
    assert _next(ctx, "a")[0] == ids["@one"]  # asked again: still its own, never @two's
    companion._leases.clear()
    _beat("b", "@other")
    assert _next(ctx, "b") == (None, ["@one posts from TikTok 1", "no Chrome profile is signed in as @two"])


def test_nobody_signed_in_waits_and_a_single_cant_tell_profile_still_posts(ctx, tmp_path, monkeypatch):
    ids = _two_tiktok_jobs(ctx, tmp_path, monkeypatch)
    _beat("a", None)
    assert _next(ctx, "a")[0] == ids["@one"]  # one profile, the site can't tell: as before
    companion._leases.clear()
    _beat("b", None)
    job, why = _next(ctx, "a")
    assert job is None and why[0] == "no Chrome profile is signed in as @one"


def test_a_lease_stops_two_profiles_taking_the_same_job(ctx, tmp_path, monkeypatch):
    ids = _two_tiktok_jobs(ctx, tmp_path, monkeypatch)
    _beat("a", "@one")
    assert _next(ctx, "a")[0] == ids["@one"]
    _beat("a", "@two")  # switched account
    _beat("b", "@one")
    job, why = _next(ctx, "b")
    assert job is None and why[0] == "being posted from Chrome profile 1"
    companion._release(ids["@one"])
    assert _next(ctx, "b")[0] == ids["@one"]
    companion._leases[ids["@one"]] = ("b", datetime.now(timezone.utc) - timedelta(seconds=1))  # its 25 minutes ran out
    _beat("b", "@two")
    _beat("a", "@one")
    assert _next(ctx, "a")[0] == ids["@one"]


def test_status_lists_profiles_and_who_posts_each_page(ctx, client, tmp_path, monkeypatch):
    _two_tiktok_jobs(ctx, tmp_path, monkeypatch)
    _beat("a", "@one", "TikTok 1")
    st = client.get("/api/companion").json()
    assert [p["label"] for p in st["profiles"]] == ["TikTok 1"] and st["profiles"][0]["accounts"][0]["light"] == "green"
    assert {a["handle"]: a["posts_from"] for a in st["accounts"]} == {"@one": "TikTok 1", "@two": None}


def test_local_state_gives_only_profile_names(tmp_path):
    (tmp_path / "Local State").write_text(json.dumps({"profile": {"info_cache": {
        "Profile 2": {"name": "TikTok 2", "gaia_name": "x", "user_name": "me@x.com"}, "Default": {"name": "Me"}}}, "other": 1}))
    assert companion.chrome_profiles(tmp_path) == [{"dir": "Default", "name": "Me"}, {"dir": "Profile 2", "name": "TikTok 2"}]
    (tmp_path / "Local State").write_text("not json")
    assert companion.chrome_profiles(tmp_path) == []
    assert companion.chrome_profiles(tmp_path / "missing") == []


def test_startup_opens_each_ticked_profile_per_os(ctx, client, tmp_path, monkeypatch):
    import subprocess
    import sys
    monkeypatch.setattr(companion, "chrome_profiles", lambda folder=None: [{"dir": "Profile 2", "name": "TikTok 2"}])
    exe = tmp_path / "chrome.exe"
    exe.write_text("")
    monkeypatch.setattr(companion, "chrome_exe", lambda: str(exe))
    ran = []
    monkeypatch.setattr(subprocess, "Popen", lambda cmd, **k: ran.append(cmd))
    monkeypatch.setattr(sys, "platform", "darwin")
    assert companion.open_profile("Profile 2") and ran[-1] == ["open", "-na", "Google Chrome", "--args", "--profile-directory=Profile 2"]
    monkeypatch.setattr(sys, "platform", "win32")
    assert companion.open_profile("Profile 2") and ran[-1] == [str(exe), "--profile-directory=Profile 2"]
    assert not companion.open_profile("..\\evil") and len(ran) == 2  # only folders Chrome lists
    assert client.put("/api/settings", json={"posting": {"chrome_profiles": ["Profile 2"]}}).status_code == 200
    companion._beats.clear()
    with ctx.db.session() as s:
        assert companion.open_sites(s) == ["profile:Profile 2"] and len(ran) == 3
        companion.heartbeat({"instance": "a"})  # a connected extension: Chrome isn't launched again
        assert companion.open_sites(s) == [] and len(ran) == 3
    companion._beats.clear()
    assert companion.heartbeat({"instance": "a"}).get("open_pages") and not companion.heartbeat({"instance": "a"}).get("open_pages")


def test_a_page_rests_for_hours_when_its_site_says_too_many(ctx, tmp_path, monkeypatch):
    ids = _two_tiktok_jobs(ctx, tmp_path, monkeypatch)
    _beat("a", "@one")
    companion.failed(ctx, ids["@one"], "TikTok said: You're posting too often. Try again later")
    with ctx.db.session() as s:
        from clippr.models import ClipOutput
        s.get(ClipOutput, ids["@one"]).post_check = {}  # not the hour's snooze: the page's rest
    job, why = _next(ctx, "a")
    assert job is None and any("@one is resting until" in w for w in why)
    companion.failed(ctx, ids["@two"], "Timed out waiting for the Post button")  # an ordinary failure: no rest
    with ctx.db.session() as s:
        assert "rest_until" not in (s.get(DestinationAccount, 2).settings or {})

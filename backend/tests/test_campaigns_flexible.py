"""Campaigns with few rules: a giant pasted page, optional fields, cutting clips again on save, captions that adapt to a streamer."""
from datetime import date, datetime, timedelta, timezone

from clippr import campaigns, describe
from clippr.models import Clip, ClipOutput, Job, MetricSnapshot

PAGE = """# 🔥 KAI Fortnite Rush - Whop Clipping Campaign
Welcome to the official clipping campaign! Read everything before you submit.

## Payout
- Payout: $1.50 CPM, paid weekly
- Total budget $8,000
- Minimum 25K views to be paid

## Requirements
- Start date: December 1, 2026
- Campaign ends December 31, 2026
- Streamer: Kai
- Only TikTok and Instagram Reels allowed
- Videos must be between 20 and 45 seconds long
- You must include in the caption: #KaiArmy and tag @kaiplays
- No logos or watermarks on the video
- Do not use copyrighted music
- No NSFW or hateful content, ever
- Submissions are reviewed within 48 hours

Join here: https://whop.com/kai-clips/ and our Discord https://discord.gg/kaiarmy
"""


def test_parse_a_giant_page_keeps_what_it_cannot_map_as_other_rules():
    p = campaigns.parse(PAGE)
    assert p["creator"] == "Kai" and p["platforms"] == ["tiktok", "instagram"] and p["min_views"] == 25_000
    assert p["footage_from"] == date(2026, 12, 1) and p["ends_at"] == date(2026, 12, 31)
    assert p["required_hashtags"] == ["#KaiArmy"] and "@kaiplays" in p["must_mention"]
    assert (p["clip_rules"]["min_seconds"], p["clip_rules"]["max_seconds"], p["clip_rules"]["no_logos"]) == (20, 45, True)
    assert p["join_url"] == "https://whop.com/kai-clips/" and p["discord_url"] == "https://discord.gg/kaiarmy" and p["rules"] == PAGE.strip()
    other = " ".join(p["other_rules"])
    assert "$1.50 CPM" in other and "copyrighted music" in other and "NSFW" in other
    assert not any("#KaiArmy" in o or "seconds" in o for o in p["other_rules"])


def test_only_formats_are_checked(client):
    r = client.post("/api/campaigns", json={})
    assert r.status_code == 201 and r.json()["name"] == "Campaign" and r.json()["tag"] == "campaign"
    pasted = client.post("/api/campaigns", json={"rules": PAGE}).json()
    assert pasted["name"].startswith("🔥 KAI Fortnite Rush") and pasted["tag"].startswith("kai-fortnite-rush")
    assert client.post("/api/campaigns", json={"rules": PAGE}).json()["tag"] != pasted["tag"]  # a clash gets a number, not an error
    assert client.post("/api/campaigns", json={"required_hashtags": ["two words"]}).status_code == 422
    assert client.post("/api/campaigns", json={"platforms": ["myspace"]}).status_code == 422
    assert client.patch(f"/api/campaigns/{r.json()['id']}", json={"min_views": -1}).status_code == 422


def make_clip(ctx, creator_id, seconds, caption="great clip") -> int:
    with ctx.db.session() as s:
        c = Clip(creator_id=creator_id, title="Big moment", edit={"start": 0, "end": seconds}, expires_at=datetime.now(timezone.utc) + timedelta(days=30))
        s.add(c)
        s.flush()
        s.add(ClipOutput(clip_id=c.id, platform="tiktok", title="Big moment", description=caption))
        return c.id


def recuts(ctx) -> list[int]:
    with ctx.db.session() as s:
        return [j.payload["clip_id"] for j in s.query(Job).filter(Job.kind == "clip.recut")]


def test_saving_a_campaign_tags_fitting_clips_and_cuts_the_ones_that_break_it(ctx, client):
    kai = client.post("/api/creators", json={"name": "Kai"}).json()["id"]
    long, ok = make_clip(ctx, kai, 60), make_clip(ctx, kai, 30)
    made = client.post("/api/campaigns", json={"creator_id": kai, "required_hashtags": ["#KaiArmy"], "clip_rules": {"min_seconds": 20, "max_seconds": 45}}).json()
    assert recuts(ctx) == [long]  # the 30 second clip already follows it
    with ctx.db.session() as s:
        assert all("#KaiArmy" in o.description for o in s.query(ClipOutput))
    client.patch(f"/api/campaigns/{made['id']}", json={"clip_rules": {"min_seconds": 35, "max_seconds": 45}})
    assert sorted(recuts(ctx)) == sorted([long, long, ok])  # tightened: the short one is cut again too


def test_captions_learn_the_streamers_best_hashtags(ctx, client):
    kai = client.post("/api/creators", json={"name": "Kai"}).json()["id"]
    other = client.post("/api/creators", json={"name": "Mo"}).json()["id"]

    def post(creator, tags, views):
        cid = make_clip(ctx, creator, 30, f"Words\n\n@x {tags}")
        with ctx.db.session() as s:
            o = s.query(ClipOutput).filter_by(clip_id=cid).one()
            o.post_url = f"https://t.co/{cid}"
            s.add(MetricSnapshot(output_id=o.id, views=views))
    post(kai, "#kai #fyp #KaiArmy #gta", 9000)
    post(kai, "#kai #KaiArmy #gta #meme", 7000)
    post(kai, "#kai #meme", 100)
    post(kai, "#solo", 90_000)  # used once: not learned
    post(other, "#mo #other #other", 50_000)
    with ctx.db.session() as s:
        assert campaigns.learned_hashtags(s, kai) == ["#gta", "#kaiarmy", "#meme"]  # best average first (a tie by name); #kai, #fyp, #solo left out
        assert campaigns.learned_hashtags(s, other) == [] and campaigns.learned_hashtags(s, None) == []
    rules = {"learned": ["#kaiarmy", "#gta"], "hashtags": []}
    _, desc = describe.build("tiktok", "T", "", {}, game="Fortnite", rules=rules, streamer="kai")
    assert desc == "@kai #kai #fortnite #fyp #funny #kaiarmy #gta" and "\n" not in desc.replace("\n\n", "")  # @ first, no title, no emoji
    assert describe.build("tiktok", "T", "", {}, rules={}, streamer="kai")[1] == "@kai #kai #fyp #funny"

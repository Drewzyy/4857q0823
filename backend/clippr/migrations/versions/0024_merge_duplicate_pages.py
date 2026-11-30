"""one row per page account: duplicate pages (same platform and handle) are merged

Several rows for one account made Ready to Upload list it twice and could give a clip two videos for it. The
oldest row is kept: it takes over the others' streamers, videos, campaign and "feeds from" links.

Revision ID: 0024
Revises: 0023
"""
import json

import sqlalchemy as sa
from alembic import op

revision = "0024"
down_revision = "0023"
branch_labels = None
depends_on = None


def upgrade() -> None:
    db = op.get_bind()
    rows = db.execute(sa.text("SELECT id, platform, handle, enabled, creator_ids, settings FROM destination_accounts ORDER BY id")).all()
    groups: dict[tuple, list] = {}
    for r in rows:
        h = (r.handle or "").strip().lstrip("@").lower()
        if h:
            groups.setdefault((r.platform, h), []).append(r)
    moved: dict[int, int] = {}
    for g in groups.values():
        keep = g[0]
        ids = list(json.loads(keep.creator_ids or "[]"))
        for dup in g[1:]:
            moved[dup.id] = keep.id
            ids += [i for i in json.loads(dup.creator_ids or "[]") if i not in ids]
            db.execute(sa.text("UPDATE clip_outputs SET destination_id = :k WHERE destination_id = :d"), {"k": keep.id, "d": dup.id})
        db.execute(sa.text("UPDATE destination_accounts SET creator_ids = :c, creator_id = :f, enabled = :e WHERE id = :k"),
                   {"c": json.dumps(ids), "f": ids[0] if ids else None, "e": any(x.enabled for x in g), "k": keep.id})
    if not moved:
        return
    # A clip that ended up with two videos for one page keeps the posted one (else the oldest); the other is withdrawn, not deleted.
    for cid, did in db.execute(sa.text("SELECT clip_id, destination_id FROM clip_outputs WHERE destination_id IN :k AND status IN ('ready','uploaded') "
                                       "GROUP BY clip_id, destination_id HAVING count(*) > 1").bindparams(sa.bindparam("k", expanding=True)),
                               {"k": list(set(moved.values()))}).all():
        outs = db.execute(sa.text("SELECT id FROM clip_outputs WHERE clip_id = :c AND destination_id = :d AND status IN ('ready','uploaded') "
                                  "ORDER BY status = 'uploaded' DESC, id"), {"c": cid, "d": did}).scalars().all()
        for oid in outs[1:]:
            db.execute(sa.text("UPDATE clip_outputs SET status = 'withdrawn', review_note = 'Same page added twice' WHERE id = :o"), {"o": oid})
    for table, col in (("campaigns", "destination_ids"),):
        for rid, val in db.execute(sa.text(f"SELECT id, {col} FROM {table}")).all():  # noqa: S608 - fixed names
            old = json.loads(val or "[]")
            new = list(dict.fromkeys(moved.get(i, i) for i in old))
            if new != old:
                db.execute(sa.text(f"UPDATE {table} SET {col} = :v WHERE id = :i"), {"v": json.dumps(new), "i": rid})
    for rid, val in db.execute(sa.text("SELECT id, settings FROM destination_accounts")).all():
        st = json.loads(val or "{}")
        old = st.get("feeds_from") or []
        new = [i for i in dict.fromkeys(moved.get(i, i) for i in old) if i != rid]
        if new != old:
            st["feeds_from"] = new
            db.execute(sa.text("UPDATE destination_accounts SET settings = :v WHERE id = :i"), {"v": json.dumps(st), "i": rid})
    db.execute(sa.text("DELETE FROM destination_accounts WHERE id IN :d").bindparams(sa.bindparam("d", expanding=True)), {"d": list(moved)})


def downgrade() -> None:
    pass  # merged pages stay merged

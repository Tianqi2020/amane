import sqlite3

import pytest


@pytest.mark.asyncio(loop_scope="function")
async def test_probe(world) -> None:
    w, out = world, []
    try:
        w.put("dst/テスト片商/BBB-002/BBB-002.mp4", "old-bbb")
        await w.scan(w.dst_id)
        await w.download("AAA-001", "BBB-002", "CCC-003")
        out.append(("dl", await w.json("downloads")))
        out.append(("identity", await w.json("identity-reviews")))
        out.append(("unresolved", await w.json("reviews/unresolved")))
        org = await w.organize()
        out.append(("org", org.result))
        out.append(("dup", await w.json("duplicate-reviews")))
        out.append(("preview", await w.post("reviews/unresolved/requeue-organize")))
        db = sqlite3.connect(w.tmp / "data" / "amane.db")
        for (n,) in db.execute("select name from sqlite_master where type='table' order by name").fetchall():
            c = db.execute(f'select count(*) from "{n}"').fetchone()[0]
            if c:
                out.append(("TABLE", n, c))
        db.close()
        out.append(("tree", w.tree()))
        out.append(("undo", await w.json("undo")))
        rid = (await w.json("identity-reviews"))["items"][0]["id"]
        out.append(("resolve", await w.post(f"identity-reviews/{rid}/resolve", {"action": "online"})))
        await w.drain()
        out.append(
            ("lineage", str(await w.json(f"lineage/movie/{(await w.media('src/CCC-003.mp4')).metadata_id}"))[:3000])
        )
        out.append(("org2", (await w.organize()).result))
        dup = (await w.json("duplicate-reviews"))["items"][0]["id"]
        out.append(("keepboth", await w.post(f"duplicate-reviews/{dup}/resolve", {"action": "keep_both"})))
        out.append(("org3", (await w.organize()).result))
        film = await w.repo.get_metadata_by_number("AAA-001")
        out.append(("discard", await w.post(f"metadata/{film.id}/discard", {}, status=202)))
        await w.drain()
        out.append(("tasks", [(t.type, t.status, t.error) for t in await w.repo.list_tasks(limit=100)]))
        out.append(("tree", w.tree()))
    finally:
        for item in out:
            print(str(item)[:2500])  # noqa: T201
    pytest.fail("probe")

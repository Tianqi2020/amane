"""(fork) 上一版空条目清理的 jsonl 留档: 启动时转成撤销记录, 能放回, 不重复转."""

import json

import pytest
from sqlalchemy import text
from sqlmodel import select

from amane.db.models import Actor
from amane.db.repository import Repository
from amane.undo import undo_dir

_NAME = "orphan-cleanup-20260102T030405000000Z.jsonl"


pytestmark = pytest.mark.asyncio


async def test_old_jsonl_is_imported_once_and_restores(repo: Repository) -> None:
    async with repo._session() as session:
        actor = Actor(name="示例演员甲")
        session.add(actor)
        await session.commit()
        conn = await session.connection()
        raw = dict((await conn.execute(text("SELECT * FROM actors"))).mappings().one())
        archive = undo_dir(session).parent
        await session.delete(actor)
        await session.commit()
    archive.mkdir(parents=True, exist_ok=True)
    old = archive / _NAME
    row = {"id": raw["id"], "raw": raw, "children": {}}
    old.write_text(json.dumps({"kind": "actor", "row": row}, ensure_ascii=False, default=str) + "\n", encoding="utf-8")
    done = old.with_name(f"{old.name}.imported")

    assert await repo.import_legacy_orphan_archives() == 1
    assert not old.exists() and done.is_file()
    done.rename(old)  # 改名前中断过: 同一个文件再转不出第二条
    assert await repo.import_legacy_orphan_archives() == 0

    records, total = await repo.list_undo_records()
    assert total == 1
    assert records[0].origin == "auto" and "示例演员甲" in records[0].title
    result = await repo.restore_undo(records[0].id or 0)
    assert result is not None and result.restored == 1
    async with repo._session() as session:
        assert [a.name for a in (await session.exec(select(Actor))).all()] == ["示例演员甲"]


async def test_a_half_written_line_does_not_block_the_rest(repo: Repository) -> None:
    async with repo._session() as session:
        archive = undo_dir(session).parent
    archive.mkdir(parents=True, exist_ok=True)
    row = {"id": 7, "raw": {"id": 7, "name": "示例演员乙"}, "children": {}}
    good = json.dumps({"kind": "actor", "row": row}, ensure_ascii=False)
    (archive / _NAME).write_text(good + "\n" + good[:20], encoding="utf-8")

    assert await repo.import_legacy_orphan_archives() == 1

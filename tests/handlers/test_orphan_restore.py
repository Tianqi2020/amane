"""(fork) 旧口径清掉的资料齐全的演员按修改记录放回 (``handlers/orphan_restore.py``)."""

from datetime import UTC, datetime

import pytest

from amane.db.models import Actor, FacetKind
from amane.db.repository import Repository
from amane.enums import ActorGender
from amane.handlers.orphan_restore import restore_complete_orphan_actors


async def _add(repo: Repository, *rows: object) -> None:
    async with repo._write_session() as session:
        session.add_all(rows)
        await session.commit()


def _actor(name: str, image_urls: list[str] | None = None) -> Actor:
    return Actor(
        name=name,
        gender=ActorGender.FEMALE,
        image_urls=["https://img.example/a.jpg"] if image_urls is None else image_urls,
        birthday="1990-01-02",
        last_scraped_at=datetime(2026, 12, 20, tzinfo=UTC),
    )


@pytest.mark.asyncio(loop_scope="function")
async def test_restores_complete_actors_and_leaves_taken_names(
    repo: Repository, monkeypatch: pytest.MonkeyPatch
) -> None:
    await _add(repo, _actor("山瀬美紀"), _actor("白坂ゆり"), _actor("缺头像子", image_urls=[]))
    with monkeypatch.context() as old:  # 旧口径: 资料齐全也清
        old.setattr("amane.db.repos.orphans._has_complete_profile", lambda row: False)
        await repo.delete_orphan_facets([FacetKind.ACTOR])
    assert await repo.get_actors_by_names(["山瀬美紀", "白坂ゆり", "缺头像子"]) == []
    await _add(repo, Actor(name="白坂ゆり"))  # 这个名字现在归另一位

    outcome = await restore_complete_orphan_actors(repo)

    assert outcome.restored == ["山瀬美紀"]
    assert [name for name, _ in outcome.kept_out] == ["白坂ゆり"]
    assert [a.name for a in await repo.get_actors_by_names(["山瀬美紀"])] == ["山瀬美紀"]
    assert await repo.get_actors_by_names(["缺头像子"]) == []
    # 放回记了修改记录, 能撤回; 不重复放回
    records, _ = await repo.list_undo_records(query="恢复:")
    assert len(records) == 1 and records[0].id is not None
    assert (await restore_complete_orphan_actors(repo)).restored == []
    await repo.restore_undo(records[0].id)
    assert await repo.get_actors_by_names(["山瀬美紀"]) == []
    assert (await restore_complete_orphan_actors(repo)).restored == []

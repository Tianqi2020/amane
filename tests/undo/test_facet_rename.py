"""(fork) 分类改名改回去: 别名规则与手改标记都不留; 修改记录里也能放回."""

import pytest
from sqlmodel import SQLModel, select

from amane.db.models import FacetDedupReview, FacetKind, FacetRule
from amane.db.repository import Repository

pytestmark = pytest.mark.asyncio(loop_scope="function")


async def _all(repo: Repository, model: type[SQLModel]) -> list:
    async with repo._session() as session:
        return list((await session.exec(select(model))).all())


async def _film(repo: Repository) -> int:
    meta = await repo.upsert_metadata("AAA-001", actors=["甲"], tags=["旧标签"], studio="旧片商")
    assert meta.id
    return meta.id


async def _facet_id(repo: Repository, kind: FacetKind, name: str) -> int:
    items, _ = await repo.list_facets(kind, search=name)
    return next(item.id for item in items if item.name == name)


async def _values(repo: Repository, meta: int) -> tuple:
    row = await repo.get_metadata(meta)
    assert row is not None
    return (row.actors, row.tags, row.studio)


@pytest.mark.parametrize(
    ("kind", "old", "new"),
    [(FacetKind.ACTOR, "甲", "乙"), (FacetKind.TAG, "旧标签", "新标签"), (FacetKind.STUDIO, "旧片商", "新片商")],
)
async def test_rename_back_leaves_nothing(repo: Repository, kind: FacetKind, old: str, new: str) -> None:
    meta = await _film(repo)
    before = await _values(repo, meta)
    facet = await _facet_id(repo, kind, old)
    await repo.rename_facet_change(kind, facet, new)
    assert await _all(repo, FacetDedupReview if kind is FacetKind.ACTOR else FacetRule)

    back = await repo.rename_facet_change(kind, facet, old)

    assert await _values(repo, meta) == before
    assert await _all(repo, FacetRule) == []
    assert await _all(repo, FacetDedupReview) == []
    assert back.item is not None and back.item.name == old
    assert [(c.metadata_id, c.after == c.before) for c in back.changes] == [(meta, False)]


async def test_rename_can_be_restored_from_records(repo: Repository) -> None:
    meta = await _film(repo)
    before = await _values(repo, meta)
    facet = await _facet_id(repo, FacetKind.ACTOR, "甲")
    await repo.rename_facet_change(FacetKind.ACTOR, facet, "乙")

    records, _ = await repo.list_undo_records(kind="facet_rename")
    result = await repo.restore_undo(records[0].id)

    assert result is not None and not result.missing and not result.skipped
    assert await _values(repo, meta) == before
    assert await _all(repo, FacetRule) == []
    assert await _all(repo, FacetDedupReview) == []


async def test_rename_back_after_new_film_is_a_normal_rename(repo: Repository) -> None:
    await _film(repo)
    facet = await _facet_id(repo, FacetKind.STUDIO, "旧片商")
    await repo.rename_facet_change(FacetKind.STUDIO, facet, "新片商")
    other = await repo.upsert_metadata("AAA-002", studio="新片商")
    assert other.id
    current = await _facet_id(repo, FacetKind.STUDIO, "新片商")

    await repo.rename_facet_change(FacetKind.STUDIO, current, "旧片商")

    row = await repo.get_metadata(other.id)
    assert row is not None and row.studio == "旧片商"
    rules = [(r.source_name, r.target_name) for r in await _all(repo, FacetRule)]
    assert rules == [("新片商", "旧片商")]  # 不留反向的「旧片商 → 新片商」

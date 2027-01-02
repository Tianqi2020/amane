"""(fork) 分类合并后撤销: 名单 / 标签锁住的片关联行也回到原来的实体; 存量对不上的由核对修好."""

from __future__ import annotations

from typing import TYPE_CHECKING, Any

import pytest
from sqlmodel import col, select, update

from amane.db.models import (
    Actor,
    Director,
    FacetDedupSource,
    FacetKind,
    Metadata,
    MetadataActor,
    MetadataDirector,
    MetadataTag,
    Tag,
)
from amane.db.repo_types import FacetGroupDraft
from amane.enums import MetadataField

if TYPE_CHECKING:
    from httpx2 import AsyncClient

    from amane.db.repository import Repository

pytestmark = pytest.mark.asyncio(loop_scope="function")

_CASES = {
    "tag": (FacetKind.TAG, Tag, MetadataTag, "tag_id", "tags", MetadataField.TAGS),
    "actor": (FacetKind.ACTOR, Actor, MetadataActor, "actor_id", "actors", MetadataField.ACTORS),
    "director": (FacetKind.DIRECTOR, Director, MetadataDirector, "director_id", "directors", MetadataField.DIRECTORS),
}
OLD, NEW = "甲山花子", "乙川春子"


async def _linked(repo: Repository, case: str) -> dict[int, list[str]]:
    _, entity, link, fk, *_ = _CASES[case]
    async with repo._session() as session:
        rows = await session.exec(
            select(col(link.metadata_id), col(entity.name))
            .join(entity, col(entity.id) == col(getattr(link, fk)))
            .order_by(col(link.metadata_id), col(link.position))
        )
        out: dict[int, list[str]] = {}
        for metadata_id, name in rows.all():
            out.setdefault(metadata_id, []).append(name)
        return out


async def _films(repo: Repository, case: str) -> list[int]:
    column = _CASES[case][4]
    ids = []
    for index, name in enumerate([OLD, OLD, OLD, NEW, NEW]):
        fields: dict[str, Any] = {column: [name]}
        meta = await repo.upsert_metadata(number=f"G-{index}", title="t", **fields)
        assert meta.id is not None
        ids.append(meta.id)
    return ids


@pytest.mark.parametrize("case", list(_CASES))
async def test_undone_merge_relinks_the_locked_film(
    client: AsyncClient, repo: Repository, stop_worker: None, case: str
) -> None:
    kind, *_, column, field = _CASES[case]
    ids = await _films(repo, case)
    await repo.set_metadata_locks(ids[0], [field])
    before = await _linked(repo, case)
    draft = FacetGroupDraft(
        kind=kind, names=[OLD, NEW], suggested_canonical=NEW, confidence=0.6, reason="r", source=FacetDedupSource.LLM
    )
    [row] = await repo.replace_pending_facet_dedup(kind, [(draft, {OLD: 3, NEW: 2})])
    merged = await client.post(f"facet-dedup-reviews/{row.id}/merge", json={"canonical": NEW})
    assert merged.status_code == 200, merged.text
    assert (await _linked(repo, case))[ids[0]] == [NEW]
    [record], _ = await repo.list_undo_records(kind="facet_merge")

    assert (await client.post(f"undo/{record.id}/restore")).status_code == 200

    assert await _linked(repo, case) == before
    async with repo._session() as session:
        locked = await session.get(Metadata, ids[0])
        assert locked is not None and getattr(locked, column) == [OLD]
    assert await repo.check_facet_links() == []


@pytest.mark.parametrize("case", list(_CASES))
async def test_a_merged_locked_film_is_consistent(
    client: AsyncClient, repo: Repository, stop_worker: None, case: str
) -> None:
    """合并后没撤销: 文字仍是旧名、关联指向合并后的实体, 是正常状态, 核对不报."""
    kind, *_, field = _CASES[case]
    ids = await _films(repo, case)
    await repo.set_metadata_locks(ids[0], [field])
    draft = FacetGroupDraft(
        kind=kind, names=[OLD, NEW], suggested_canonical=NEW, confidence=0.6, reason="r", source=FacetDedupSource.LLM
    )
    [row] = await repo.replace_pending_facet_dedup(kind, [(draft, {OLD: 3, NEW: 2})])
    merged = await client.post(f"facet-dedup-reviews/{row.id}/merge", json={"canonical": NEW})
    assert merged.status_code == 200, merged.text
    after = await _linked(repo, case)
    assert after[ids[0]] == [NEW]

    assert await repo.check_facet_links() == []
    assert await _linked(repo, case) == after


@pytest.mark.parametrize("case", list(_CASES))
async def test_check_reports_links_that_disagree_and_changes_nothing(repo: Repository, case: str) -> None:
    _, entity, link, fk, _column, _field = _CASES[case]
    ids = await _films(repo, case)
    async with repo._write_session() as session:  # 撤销合并以前留下的样子: 第一部的关联停在另一个实体上
        target = (await session.exec(select(col(entity.id)).where(col(entity.name) == NEW))).one()
        await session.exec(update(link).where(col(link.metadata_id) == ids[0]).values({fk: target}))
        await session.commit()
    broken = await _linked(repo, case)

    [found] = await repo.check_facet_links()

    assert (found.metadata_id, found.listed, found.linked) == (ids[0], [OLD], [NEW])
    assert await _linked(repo, case) == broken

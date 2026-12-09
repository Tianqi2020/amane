"""改名 / 合并返回受影响影片与名字变化 (撤销与同步 NFO 的依据)."""

from __future__ import annotations

from typing import TYPE_CHECKING

import pytest

from amane.db.models import FacetKind, Metadata
from amane.db.repo_types import FacetRename, MetadataFacetChange

if TYPE_CHECKING:
    from amane.db.repository import Repository

pytestmark = pytest.mark.asyncio


async def _film(repo: Repository, number: str, kind: FacetKind, value: str) -> Metadata:
    match kind:
        case FacetKind.STUDIO:
            return await repo.upsert_metadata(number, studio=value)
        case FacetKind.PUBLISHER:
            return await repo.upsert_metadata(number, publisher=value)
        case FacetKind.SERIES:
            return await repo.upsert_metadata(number, series=value)
        case FacetKind.ACTOR:
            return await repo.upsert_metadata(number, actors=[value])
        case FacetKind.TAG:
            return await repo.upsert_metadata(number, tags=[value])
        case _:
            raise AssertionError(kind)


async def _id(repo: Repository, kind: FacetKind, name: str) -> int:
    items, _ = await repo.list_facets(kind, search=name)
    return next(item.id for item in items if item.name == name)


@pytest.mark.parametrize("kind", [FacetKind.STUDIO, FacetKind.PUBLISHER, FacetKind.SERIES])
async def test_scalar_merge_and_rename_report_changes(repo: Repository, kind: FacetKind) -> None:
    first = await _film(repo, "CHG-1", kind, "Alpha")
    second = await _film(repo, "CHG-2", kind, "Beta")
    third = await _film(repo, "CHG-3", kind, "Beta")
    await _film(repo, "CHG-4", kind, "Other")
    assert first.id and second.id and third.id

    merged = await repo.merge_facets_change(kind, await _id(repo, kind, "Alpha"), [await _id(repo, kind, "Beta")])
    assert merged.item is not None and merged.item.name == "Alpha" and merged.item.count == 3
    assert merged.renames == [FacetRename(kind=kind, old="Beta", new="Alpha")]
    assert merged.aliased == ["Beta"]
    assert merged.changes == [
        MetadataFacetChange(metadata_id=second.id, before=["Beta"], after=["Alpha"]),
        MetadataFacetChange(metadata_id=third.id, before=["Beta"], after=["Alpha"]),
    ]

    renamed = await repo.rename_facet_change(kind, await _id(repo, kind, "Alpha"), "Gamma")
    assert renamed.renames == [FacetRename(kind=kind, old="Alpha", new="Gamma")]
    assert sorted(change.metadata_id for change in renamed.changes) == sorted([first.id, second.id, third.id])
    assert all(change.before == ["Alpha"] and change.after == ["Gamma"] for change in renamed.changes)

    unchanged = await repo.rename_facet_change(kind, await _id(repo, kind, "Gamma"), "Gamma")
    assert unchanged.item is not None and unchanged.renames == [] and unchanged.changes == []


async def test_actor_merge_reports_changes_and_aliases(repo: Repository) -> None:
    both = await repo.upsert_metadata("ACT-1", actors=["三上悠亜", "三上 悠亜2", "Other"])
    only_source = await repo.upsert_metadata("ACT-2", actors=["三上 悠亜2"])
    untouched = await repo.upsert_metadata("ACT-3", actors=["Other"])
    assert both.id and only_source.id and untouched.id

    change = await repo.merge_facets_change(
        FacetKind.ACTOR,
        await _id(repo, FacetKind.ACTOR, "三上悠亜"),
        [await _id(repo, FacetKind.ACTOR, "三上 悠亜2")],
    )
    assert change.renames == [FacetRename(kind=FacetKind.ACTOR, old="三上 悠亜2", new="三上悠亜")]
    assert change.added_aliases == ["三上 悠亜2"]
    by_id = {c.metadata_id: c for c in change.changes}
    assert set(by_id) == {both.id, only_source.id}
    assert by_id[both.id].before == ["三上悠亜", "三上 悠亜2", "Other"]
    assert by_id[both.id].after == ["三上悠亜", "Other"]
    assert by_id[only_source.id].after == ["三上悠亜"]


async def test_actor_rename_reports_changes(repo: Repository) -> None:
    meta = await repo.upsert_metadata("ACT-4", actors=["旧名", "Other"])
    assert meta.id is not None
    change = await repo.rename_facet_change(FacetKind.ACTOR, await _id(repo, FacetKind.ACTOR, "旧名"), "新名")
    assert change.renames == [FacetRename(kind=FacetKind.ACTOR, old="旧名", new="新名")]
    assert change.changes == [
        MetadataFacetChange(metadata_id=meta.id, before=["旧名", "Other"], after=["新名", "Other"])
    ]


async def test_missing_entity_gives_empty_change(repo: Repository) -> None:
    assert (await repo.rename_facet_change(FacetKind.STUDIO, 999, "X")).item is None
    assert (await repo.merge_facets_change(FacetKind.STUDIO, 999, [1000])).item is None

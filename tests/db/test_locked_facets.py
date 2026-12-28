"""(fork) 用户锁住的字段: 改名 / 合并不改它, 「锁住未改」列得出, 确认后才改 (要求清单 A-18)."""

import pytest

from amane.db.models import FacetKind, MetadataField
from amane.db.repo_types import MetadataFacetChange, WriteMode
from amane.db.repository import Repository

pytestmark = pytest.mark.asyncio(loop_scope="function")

_FIELD = {
    FacetKind.ACTOR: MetadataField.ACTORS,
    FacetKind.TAG: MetadataField.TAGS,
    FacetKind.STUDIO: MetadataField.STUDIO,
}


async def _film(repo: Repository, number: str) -> int:
    meta = await repo.upsert_metadata(number, actors=["甲"], tags=["旧标签"], studio="旧片商")
    assert meta.id is not None
    return meta.id


async def _facet_id(repo: Repository, kind: FacetKind, name: str) -> int:
    items, _ = await repo.list_facets(kind, search=name)
    return next(item.id for item in items if item.name == name)


async def _names(repo: Repository, metadata_id: int, kind: FacetKind) -> list[str]:
    row = await repo.get_metadata(metadata_id)
    assert row is not None
    value = getattr(row, str(_FIELD[kind]))
    return [value] if isinstance(value, str) else list(value)


@pytest.mark.parametrize(
    ("kind", "old", "new"),
    [(FacetKind.ACTOR, "甲", "乙"), (FacetKind.TAG, "旧标签", "新标签"), (FacetKind.STUDIO, "旧片商", "新片商")],
)
async def test_locked_film_is_listed_and_changes_only_after_confirm(
    repo: Repository, kind: FacetKind, old: str, new: str
) -> None:
    locked, free = await _film(repo, "AAA-001"), await _film(repo, "AAA-002")
    await repo.set_metadata_locks(locked, [_FIELD[kind]])

    await repo.rename_facet_change(kind, await _facet_id(repo, kind, old), new)

    assert await _names(repo, free, kind) == [new]
    assert await _names(repo, locked, kind) == [old]
    expected = MetadataFacetChange(metadata_id=locked, before=[old], after=[new])
    assert await repo.list_locked_pending(kind) == [("AAA-001", expected)]
    assert await _names(repo, locked, kind) == [old]  # 只列清单不改

    # 确认时看到的值与现在不符: 不改
    stale = MetadataFacetChange(metadata_id=locked, before=[old], after=["别的"])
    assert await repo.apply_locked_pending(kind, [stale]) == []
    assert await _names(repo, locked, kind) == [old]

    assert await repo.apply_locked_pending(kind, [expected]) == [expected]
    assert await _names(repo, locked, kind) == [new]
    assert await repo.list_locked_pending(kind) == []
    row = await repo.get_metadata(locked)
    assert row is not None and str(_FIELD[kind]) in row.locked_fields
    assert {item.name: item.count for item in (await repo.list_facets(kind))[0]}[new] == 2


async def test_program_lock_is_not_a_user_lock(repo: Repository) -> None:
    film = await _film(repo, "AAA-001")
    await repo.set_metadata_locks(film, [MetadataField.STUDIO], by_user=False)

    await repo.rename_facet_change(FacetKind.STUDIO, await _facet_id(repo, FacetKind.STUDIO, "旧片商"), "新片商")

    assert await _names(repo, film, FacetKind.STUDIO) == ["新片商"]
    assert await repo.list_locked_pending(FacetKind.STUDIO) == []


async def test_merge_and_later_writes_keep_the_locked_value(repo: Repository) -> None:
    locked = await _film(repo, "AAA-001")
    other = await repo.upsert_metadata("AAA-002", studio="目标片商")
    assert other.id is not None
    await repo.set_metadata_locks(locked, [MetadataField.STUDIO])
    source = await _facet_id(repo, FacetKind.STUDIO, "旧片商")
    target = await _facet_id(repo, FacetKind.STUDIO, "目标片商")

    await repo.merge_facets_change(FacetKind.STUDIO, target, [source])
    await repo.upsert_metadata("AAA-001", title="重刮")

    assert await _names(repo, locked, FacetKind.STUDIO) == ["旧片商"]
    [(_number, change)] = await repo.list_locked_pending(FacetKind.STUDIO)
    assert change.after == ["目标片商"]


async def test_manual_write_of_the_field_still_applies_rules(repo: Repository) -> None:
    film = await _film(repo, "AAA-001")
    await repo.rename_facet_change(FacetKind.STUDIO, await _facet_id(repo, FacetKind.STUDIO, "旧片商"), "新片商")

    await repo.update_metadata(film, mode=WriteMode.MANUAL, studio="旧片商")

    assert await _names(repo, film, FacetKind.STUDIO) == ["新片商"]


async def test_block_rule_still_applies_to_a_locked_field(repo: Repository) -> None:
    film = await _film(repo, "AAA-001")
    await repo.set_metadata_locks(film, [MetadataField.TAGS])
    await repo.batch_delete_facets(FacetKind.TAG, [await _facet_id(repo, FacetKind.TAG, "旧标签")], add_rule=True)

    await repo.upsert_metadata("AAA-001", title="重刮")

    assert await _names(repo, film, FacetKind.TAG) == []

"""(fork) 用户锁住的字段: 改名 / 合并不改它, 「锁住未改」列得出, 确认后才改 (要求清单 A-18)."""

import pytest

from amane.db.models import FacetKind, MetadataField
from amane.db.repo_types import FacetRename, MetadataFacetChange, WriteMode
from amane.db.repos import tag_translations
from amane.db.repository import Repository
from amane.db.series_state import is_active
from amane.undo import new_batch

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

    nfo: dict[int, list[FacetRename]] = {}
    assert await repo.apply_locked_pending(kind, [expected], nfo_renames=nfo) == [expected]
    assert nfo == {locked: [FacetRename(kind=kind, old=old, new=new)]}  # 按规则的改动照常同步旧名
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


async def _locked_tag_film(repo: Repository, number: str, tags: list[str]) -> int:
    meta = await repo.upsert_metadata(number, tags=tags)
    assert meta.id is not None
    await repo.set_metadata_locks(meta.id, [MetadataField.TAGS])
    return meta.id


async def test_changes_without_rules_are_recorded_and_forced_only_after_confirm(repo: Repository) -> None:
    locked = await _locked_tag_film(repo, "AAA-001", ["甲", "乙", "丙"])
    skipped: set[int] = set()

    # 两次不写规则的改动 (改名、去掉) 合在一起列出.
    await repo.move_library_tag("甲", "甲新", keep_rules=False, writes_nfo=True, skipped=skipped)
    change = MetadataFacetChange(metadata_id=locked, before=["甲", "丙"], after=["甲", "乙", "丙"])
    assert await repo.set_film_tags([change], skipped=skipped) == []

    assert skipped == {locked}
    assert await _names(repo, locked, FacetKind.TAG) == ["甲", "乙", "丙"]
    expected = MetadataFacetChange(metadata_id=locked, before=["甲", "乙", "丙"], after=["甲新", "丙"])
    assert await repo.list_locked_pending(FacetKind.TAG) == [("AAA-001", expected)]

    batch = new_batch()
    assert await repo.apply_locked_pending(FacetKind.TAG, [expected], batch=batch) == [expected]
    assert await _names(repo, locked, FacetKind.TAG) == ["甲新", "丙"]
    assert await repo.list_locked_pending(FacetKind.TAG) == []

    # 撤销放回原值, 清单里又列得出.
    await repo.restore_undo_batch(batch)
    assert await _names(repo, locked, FacetKind.TAG) == ["甲", "乙", "丙"]
    assert await repo.list_locked_pending(FacetKind.TAG) == [("AAA-001", expected)]


async def test_recorded_change_is_dropped_once_the_value_moved_on(repo: Repository) -> None:
    locked = await _locked_tag_film(repo, "AAA-001", ["甲"])
    await repo.set_film_tags([MetadataFacetChange(metadata_id=locked, before=["乙"], after=["甲"])])
    [(_number, expected)] = await repo.list_locked_pending(FacetKind.TAG)

    await repo.update_metadata(locked, mode=WriteMode.MANUAL, tags=["丁"])

    assert await repo.list_locked_pending(FacetKind.TAG) == []
    assert await repo.apply_locked_pending(FacetKind.TAG, [expected]) == []
    assert await _names(repo, locked, FacetKind.TAG) == ["丁"]


async def test_renaming_a_series_keeps_the_old_name_of_locked_films_activated(repo: Repository) -> None:
    films = [await repo.upsert_metadata(number, series="旧系列") for number in ("AAA-001", "AAA-002")]
    assert films[0].id is not None
    await repo.set_metadata_locks(films[0].id, [MetadataField.SERIES])

    await repo.rename_facet_change(FacetKind.SERIES, await _facet_id(repo, FacetKind.SERIES, "旧系列"), "新系列")

    async with repo._session() as session:
        assert await is_active(session, "旧系列")
        assert await is_active(session, "新系列")


async def test_forced_change_syncs_only_what_the_step_would_write_to_nfo(repo: Repository) -> None:
    locked = await _locked_tag_film(repo, "AAA-001", ["甲", "乙", "标记", "丙"])
    # 只改库的一步 (题材归一、改显示名): 甲 → 甲新.
    await repo.set_film_tags(
        [MetadataFacetChange(metadata_id=locked, before=["甲新", "乙", "标记", "丙"], after=["甲", "乙", "标记", "丙"])]
    )
    # 会写 NFO 的一步: 乙 → 乙新 同步, 标记只从库里删.
    rename = FacetRename(kind=FacetKind.TAG, old="乙", new="乙新")
    await repo.set_film_tags(
        [MetadataFacetChange(metadata_id=locked, before=["甲", "乙新", "丙"], after=["甲", "乙", "标记", "丙"])],
        nfo_renames={locked: [rename]},
    )
    # 同一部片还有按规则的改动: 丙 → 丙新.
    await repo.rename_facet_change(FacetKind.TAG, await _facet_id(repo, FacetKind.TAG, "丙"), "丙新")
    [(_number, expected)] = await repo.list_locked_pending(FacetKind.TAG)

    nfo: dict[int, list[FacetRename]] = {}
    assert await repo.apply_locked_pending(FacetKind.TAG, [expected], nfo_renames=nfo) == [expected]

    assert await _names(repo, locked, FacetKind.TAG) == ["甲新", "乙新", "丙新"]
    # 规则改动照常同步, 挡下记录只追加它存下的那部分 (甲 → 甲新与删标记只改库).
    assert nfo == {locked: [FacetRename(kind=FacetKind.TAG, old="丙", new="丙新"), rename]}


async def test_tag_rename_does_not_scan_every_film_for_locks(repo: Repository, monkeypatch: pytest.MonkeyPatch) -> None:
    locked = await _locked_tag_film(repo, "AAA-001", ["甲"])
    await _locked_tag_film(repo, "AAA-002", ["别的"])
    asked: list[list[int] | None] = []
    real = tag_translations.user_locked_facets

    async def spy(session, ids=None):
        asked.append(None if ids is None else list(ids))
        return await real(session, ids)

    monkeypatch.setattr(tag_translations, "user_locked_facets", spy)
    skipped: set[int] = set()

    await repo.move_library_tag("甲", "甲新", keep_rules=False, skipped=skipped)

    assert skipped == {locked}
    assert asked and all(ids == [locked] for ids in asked)

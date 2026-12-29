"""NFO_TAG_REPAIR: 去掉旧 NFO 导入留下的生成型标签, 拆开拼坏的 X·4P, 同步 NFO, 重复执行不再改动."""

from __future__ import annotations

from typing import TYPE_CHECKING

import pytest

from amane.config import HotSettings
from amane.db.models import (
    FacetKind,
    FacetRule,
    FacetRuleAction,
    Metadata,
    MetadataTag,
    NfoFieldReview,
    NfoReviewStatus,
    Tag,
    TagTranslation,
    TaskType,
)
from amane.db.repo_types import FacetRename, MetadataFacetChange
from amane.enums import Language, MetadataField
from amane.handlers import NfoFieldSyncPayload, NfoTagRepairHandler, NfoTagRepairPayload
from amane.handlers import nfo_tag_repair as module

if TYPE_CHECKING:
    from amane.db.repository import Repository

pytestmark = pytest.mark.asyncio


async def _seed(repo: Repository, films: dict[str, list[str]], favorites: frozenset[str] = frozenset()) -> None:
    """``films`` 是番号 → 标签 (按顺序); 同名标签只建一个实体, 没有影片的标签用 ``orphans`` 另建."""
    async with repo._write_session() as session:
        tags: dict[str, Tag] = {}
        for number, names in films.items():
            meta = Metadata(number=number, tags=list(names))
            session.add(meta)
            await session.flush()
            assert meta.id is not None
            for position, name in enumerate(names):
                if name not in tags:
                    tags[name] = Tag(name=name, is_favorite=name in favorites)
                    session.add(tags[name])
                    await session.flush()
                tag_id = tags[name].id
                assert tag_id is not None
                session.add(MetadataTag(metadata_id=meta.id, tag_id=tag_id, position=position))
        for name in favorites - set(tags):
            session.add(Tag(name=name, is_favorite=True))
        await session.commit()


async def _add_unlinked(repo: Repository, *names: str) -> None:
    async with repo._write_session() as session:
        for name in names:
            session.add(Tag(name=name))
        await session.commit()


async def _tags_of(repo: Repository, number: str) -> list[str]:
    meta = await repo.get_metadata_by_number(number)
    assert meta is not None
    return meta.tags


async def _entity_names(repo: Repository) -> set[str]:
    return {e.name for e in await repo.list_facet_dedup_entities(FacetKind.TAG)}


async def _syncs(repo: Repository) -> list[NfoFieldSyncPayload]:
    return [
        NfoFieldSyncPayload.model_validate(t.payload)
        for t in await repo.list_tasks(task_types=[TaskType.NFO_FIELD_SYNC])
    ]


def _handler(repo: Repository, **hot: object) -> NfoTagRepairHandler:
    return NfoTagRepairHandler(repo, HotSettings.model_validate(hot))


FILMS = {
    "MIDE-907": ["中文字幕", "ハイビジョン", "MIDE", "OL·4P", "3P・4P", "单体作品"],
    "WAAA-083": ["中文字幕", "帧率:60FPS", "4K", "中出し·4P", "OL"],
    "116SHN-040": ["116SHN", "美腿", "50％OFFセール第7弾"],
    "T28-595": ["T28", "SM", "谜·4P"],
    "ABC-001": ["SM", "116SHN", "3P·4P", "中出し", "人妻·主妇", "寝取り・寝取られ・NTR"],
}


async def test_repair_removes_generated_and_splits_glued_tags(repo: Repository) -> None:
    await _seed(repo, FILMS, favorites=frozenset({"帧率:60FPS"}))
    await _add_unlinked(repo, "分辨率:1080P", "片商: X")

    first = await _handler(repo).handle(NfoTagRepairPayload())

    assert first.success and first.result is not None
    result = first.result
    assert await _tags_of(repo, "MIDE-907") == ["ハイビジョン", "OL", "3P・4P", "单体作品"]
    # 拆出的 3P・4P 落到库里已有的实体, X 落到已有的同键标签.
    assert await _tags_of(repo, "WAAA-083") == ["4K", "中出し", "3P・4P", "OL"]
    assert await _tags_of(repo, "116SHN-040") == ["美腿"]
    # 番号前缀按片判断: T28-595 的 T28 去掉, 别的片里同名的 116SHN 与 SM 保留; 无依据的谜·4P 不拆.
    assert await _tags_of(repo, "T28-595") == ["SM", "谜·4P"]
    assert await _tags_of(repo, "ABC-001") == FILMS["ABC-001"]
    names = await _entity_names(repo)
    # 没有影片关联且不是收藏的实体删除; 收藏的保留 (即使不再有影片).
    assert not names & {
        "中文字幕",
        "MIDE",
        "OL·4P",
        "中出し·4P",
        "T28",
        "50％OFFセール第7弾",
    }
    # 本来就没有影片关联的候选不是这次换掉的, 不动.
    assert {"分辨率:1080P", "片商: X"} <= names
    assert "帧率:60FPS" in names
    assert {"4K", "OL", "3P・4P", "谜·4P", "SM", "116SHN"} <= names
    assert (
        result.films_changed,
        result.marks_removed,
        result.prefixes_removed,
        result.promos_removed,
        result.glued_split,
        result.glued_unknown_skipped,
    ) == (4, 3, 3, 1, 2, 1)
    assert result.tags_deleted == len({"中文字幕", "MIDE", "OL·4P", "中出し·4P", "T28", "50％OFFセール第7弾"})

    second = await _handler(repo).handle(NfoTagRepairPayload())

    assert second.result is not None
    assert not any(second.result.model_dump(exclude={"type", "glued_unknown_skipped"}).values())
    assert second.result.glued_unknown_skipped == 1
    assert await _entity_names(repo) == names
    assert await _tags_of(repo, "MIDE-907") == ["ハイビジョン", "OL", "3P・4P", "单体作品"]


async def test_repair_syncs_nfo_only_for_names_not_owned_by_file_marks(repo: Repository) -> None:
    await _seed(repo, FILMS)

    result = (await _handler(repo).handle(NfoTagRepairPayload())).result

    assert result is not None
    syncs = await _syncs(repo)
    assert len(syncs) == result.nfo_sync_tasks
    by_ids: dict[int, list[tuple[str, str, tuple[str, ...]]]] = {}
    for payload in syncs:
        for metadata_id in payload.metadata_ids:
            by_ids.setdefault(metadata_id, []).extend((r.old, r.new, tuple(r.extra)) for r in payload.renames)
    numbers = {}
    for number in FILMS:
        meta = await repo.get_metadata_by_number(number)
        assert meta is not None and meta.id is not None
        numbers[number] = meta.id
    # 去掉「中文字幕」「帧率:60FPS」不同步 NFO (由 nfo_marks 管); 拼坏的拆开、促销与番号前缀删除要同步.
    assert by_ids[numbers["MIDE-907"]] == [("MIDE", "", ()), ("OL·4P", "OL", ("3P・4P",))]
    assert by_ids[numbers["WAAA-083"]] == [("中出し·4P", "中出し", ("3P・4P",))]
    assert by_ids[numbers["116SHN-040"]] == [("116SHN", "", ()), ("50％OFFセール第7弾", "", ())]
    assert by_ids[numbers["T28-595"]] == [("T28", "", ())]
    assert numbers["ABC-001"] not in by_ids
    # 同样的改动合在一个任务里.
    assert all(len(p.metadata_ids) == len(set(p.metadata_ids)) for p in syncs)

    await _handler(repo).handle(NfoTagRepairPayload())
    assert len(await _syncs(repo)) == len(syncs)


async def test_repair_skips_nfo_sync_when_disabled(repo: Repository) -> None:
    await _seed(repo, FILMS)

    result = (await _handler(repo, facet_dedup={"sync_nfo": False}).handle(NfoTagRepairPayload())).result

    assert result is not None and result.films_changed > 0 and result.nfo_sync_tasks == 0
    assert await _syncs(repo) == []


async def test_repair_respects_configured_templates(repo: Repository) -> None:
    await _seed(repo, {"AAA-001": ["[制作]某片商", "内嵌字幕", "巨乳", "片商:某片商"]})
    hot = {
        "nfo": {
            "tags": {
                "studio": {"element": "tag", "template": "[制作]{value}"},
                "subtitle": {"element": "tag", "template": "内嵌字幕"},
            }
        }
    }

    await _handler(repo, **hot).handle(NfoTagRepairPayload())

    assert await _tags_of(repo, "AAA-001") == ["巨乳"]


async def test_repair_keeps_going_after_a_failed_batch(repo: Repository, monkeypatch: pytest.MonkeyPatch) -> None:
    await _seed(repo, {f"AAA-{i:03d}": ["中文字幕", "巨乳"] for i in range(5)})
    monkeypatch.setattr(module, "_BATCH", 2)
    original = type(repo).set_film_tags
    calls = 0

    async def flaky(self: Repository, changes: object, **kwargs: object) -> object:
        nonlocal calls
        calls += 1
        if calls == 2:
            raise RuntimeError("down")
        return await original(self, changes, **kwargs)  # type: ignore[arg-type]

    with monkeypatch.context() as patch:
        patch.setattr(type(repo), "set_film_tags", flaky)
        with pytest.raises(RuntimeError):
            await _handler(repo).handle(NfoTagRepairPayload())
    done = [n for n in FILMS_AAA if "中文字幕" not in await _tags_of(repo, n)]
    assert 0 < len(done) < 5

    result = (await _handler(repo).handle(NfoTagRepairPayload())).result

    assert result is not None and result.films_changed == 5 - len(done)
    for number in FILMS_AAA:
        assert await _tags_of(repo, number) == ["巨乳"]
    assert "中文字幕" not in await _entity_names(repo)


FILMS_AAA = [f"AAA-{i:03d}" for i in range(5)]


async def test_repair_deletes_automatic_translations_of_generated_tags(repo: Repository) -> None:
    await _seed(repo, {"AAA-001": ["中文字幕", "巨乳"]})
    async with repo._write_session() as session:
        for source, translated, manual in [
            ("中文字幕", "中文字幕", False),
            ("帧率:60FPS", "帧率:60FPS", False),
            ("50％OFFセール第7弾", "五折", False),
            ("中文字幕", "手改", True),  # 同键同语言只允许一行, 换语言
            ("ハイビジョン", "高清", False),
        ]:
            lang = Language.ZH_TW if manual else Language.ZH_CN
            session.add(
                TagTranslation(source=source, source_key=source, translated=translated, target_lang=lang, manual=manual)
            )
        await session.commit()

    result = (await _handler(repo).handle(NfoTagRepairPayload())).result

    assert result is not None and result.translations_deleted == 3
    rows, _ = await repo.list_tag_translations(search=None, offset=0, limit=50)
    assert sorted((r.source, r.manual) for r in rows) == [("ハイビジョン", False), ("中文字幕", True)]
    again = (await _handler(repo).handle(NfoTagRepairPayload())).result
    assert again is not None and again.translations_deleted == 0


async def test_old_rename_payload_without_extra_still_deserializes() -> None:
    """升级前已排队的 NFO 同步任务载荷没有 extra 字段."""
    payload = NfoFieldSyncPayload.model_validate(
        {"renames": [{"kind": "tag", "old": "甲", "new": "乙"}], "metadata_ids": [1]}
    )
    assert payload.renames == [FacetRename(kind=FacetKind.TAG, old="甲", new="乙")]
    assert payload.renames[0].extra == []


async def _add_rule(repo: Repository, source: str, action: FacetRuleAction, target: str | None = None) -> None:
    async with repo._write_session() as session:
        session.add(FacetRule(kind=FacetKind.TAG, source_name=source, action=action, target_name=target))
        await session.commit()


async def test_glued_split_goes_through_tag_governance_rules(repo: Repository) -> None:
    await _seed(repo, {"AAA-001": ["OL·4P", "巨乳"], "AAA-002": ["痴女·4P"], "AAA-003": ["OL", "痴女", "3P・4P"]})
    await _add_rule(repo, "OL", FacetRuleAction.BLOCK)
    await _add_rule(repo, "痴女", FacetRuleAction.ALIAS, "痴女系")

    result = (await _handler(repo).handle(NfoTagRepairPayload())).result

    assert result is not None
    # 被屏蔽的 X 不写 (只留 3P・4P), 别名的 X 写成目标名.
    assert await _tags_of(repo, "AAA-001") == ["3P・4P", "巨乳"]
    assert await _tags_of(repo, "AAA-002") == ["痴女系", "3P・4P"]
    assert result.glued_blocked == 1
    syncs = {(r.old, r.new, tuple(r.extra)) for p in await _syncs(repo) for r in p.renames}
    assert ("OL·4P", "3P・4P", ()) in syncs
    assert ("痴女·4P", "痴女系", ("3P・4P",)) in syncs


async def test_glued_split_drops_generated_parts(repo: Repository) -> None:
    await _seed(repo, {"AAA-001": ["OL", "中文字幕·4P", "3P・4P"]})

    await _handler(repo).handle(NfoTagRepairPayload())

    assert await _tags_of(repo, "AAA-001") == ["OL", "3P・4P"]


async def test_only_replaced_tags_are_deleted(repo: Repository) -> None:
    await _seed(repo, {"AAA-001": ["中文字幕", "巨乳"]})
    # 没有影片的候选标签 (这里是库里本来就孤立的同类名) 不是这次换掉的, 不动.
    await _add_unlinked(repo, "50％OFFセール第1弾")

    result = (await _handler(repo).handle(NfoTagRepairPayload())).result

    assert result is not None
    assert "50％OFFセール第1弾" in await _entity_names(repo)
    assert "中文字幕" not in await _entity_names(repo)
    assert result.tags_deleted == 1


async def test_sync_task_failure_does_not_lose_the_change(repo: Repository, monkeypatch: pytest.MonkeyPatch) -> None:
    await _seed(repo, {"AAA-001": ["OL·4P", "OL", "3P・4P"], "AAA-002": ["50％OFFセール第1弾", "巨乳"]})
    original = type(repo).create_task
    failed = False

    async def flaky(self: Repository, *args: object, **kwargs: object) -> object:
        nonlocal failed
        if not failed:
            failed = True
            raise RuntimeError("down")
        return await original(self, *args, **kwargs)  # type: ignore[arg-type]

    with monkeypatch.context() as patch:
        patch.setattr(type(repo), "create_task", flaky)
        with pytest.raises(RuntimeError):
            await _handler(repo).handle(NfoTagRepairPayload())
    # 同步任务先于改库提交: 失败时库里没改, 重跑能把改动与同步一并做完.
    assert await _tags_of(repo, "AAA-002") == ["50％OFFセール第1弾", "巨乳"]

    result = (await _handler(repo).handle(NfoTagRepairPayload())).result

    assert result is not None and result.films_changed == 2
    renames = {(r.old, r.new) for p in await _syncs(repo) for r in p.renames}
    assert {("OL·4P", "OL"), ("50％OFFセール第1弾", "")} <= renames


async def test_repair_cleans_tag_review_candidates(repo: Repository) -> None:
    await _seed(repo, {"AAA-001": ["巨乳"], "BBB-002": ["巨乳"]})
    first = await repo.get_metadata_by_number("AAA-001")
    second = await repo.get_metadata_by_number("BBB-002")
    assert first is not None and first.id is not None and second is not None and second.id is not None
    clean = NfoFieldReview(
        metadata_id=0, field=MetadataField.TAGS, status=NfoReviewStatus.PENDING, nfo_value=["巨乳"], online_value=["OL"]
    )
    dirty = NfoFieldReview(
        metadata_id=0,
        field=MetadataField.TAGS,
        status=NfoReviewStatus.PENDING,
        nfo_value=["中文字幕", "BBB", "巨乳", "OL·4P", "帧率:60FPS"],
        online_value=["期間限定セール", "单体作品"],
    )
    other = NfoFieldReview(
        metadata_id=0, field=MetadataField.TITLE, status=NfoReviewStatus.PENDING, nfo_value="中文字幕", online_value="x"
    )
    await repo.replace_nfo_reviews(first.id, [clean])
    await repo.replace_nfo_reviews(second.id, [dirty, other])

    result = (await _handler(repo).handle(NfoTagRepairPayload())).result

    assert result is not None and result.reviews_cleaned == 1
    rows, _ = await repo.list_nfo_reviews(metadata_id=second.id, limit=10)
    by_field = {row.review.field: row.review for row in rows}
    assert by_field[MetadataField.TAGS].nfo_value == ["巨乳", "OL", "3P・4P"]
    assert by_field[MetadataField.TAGS].online_value == ["单体作品"]
    assert by_field[MetadataField.TITLE].nfo_value == "中文字幕"
    rows, _ = await repo.list_nfo_reviews(metadata_id=first.id, limit=10)
    assert rows[0].review.nfo_value == ["巨乳"]

    again = (await _handler(repo).handle(NfoTagRepairPayload())).result
    assert again is not None and again.reviews_cleaned == 0


async def test_locked_films_are_neither_changed_nor_synced_to_nfo(repo: Repository) -> None:
    """(fork, A-18) 用户锁住标签的片: 库里不改, NFO 同步任务里也没有它; 记进「锁住未改」."""
    promo = "50％OFFセール第7弾"  # 促销标签要同步进 NFO (文件属性标记不同步)
    await _seed(repo, {"ABC-001": [promo, "SM"], "ABC-002": [promo, "SM"]})
    locked = await repo.get_metadata_by_number("ABC-001")
    free = await repo.get_metadata_by_number("ABC-002")
    assert locked is not None and locked.id is not None and free is not None
    await repo.set_metadata_locks(locked.id, [MetadataField.TAGS])

    outcome = await _handler(repo).handle(NfoTagRepairPayload())

    assert outcome.success and outcome.result is not None
    assert outcome.result.films_changed == 1 and outcome.result.locked_skipped == 1
    assert await _tags_of(repo, "ABC-001") == [promo, "SM"]
    assert [s.metadata_ids for s in await _syncs(repo)] == [[free.id]]
    [(number, change)] = await repo.list_locked_pending(FacetKind.TAG)
    assert number == "ABC-001" and change.after == ["SM"]
    nfo: dict[int, list[FacetRename]] = {}
    await repo.apply_locked_pending(FacetKind.TAG, [change], nfo_renames=nfo)
    assert nfo == {locked.id: [FacetRename(kind=FacetKind.TAG, old=promo, new="")]}


async def test_rerun_replaces_its_own_locked_records(repo: Repository) -> None:
    """(fork, A-18) 重跑先清掉自己上次记的: 这次不会再改的不留在清单里."""
    promo = "50％OFFセール第7弾"
    await _seed(repo, {"ABC-001": [promo, "SM"]})
    locked = await repo.get_metadata_by_number("ABC-001")
    assert locked is not None and locked.id is not None
    await repo.set_metadata_locks(locked.id, [MetadataField.TAGS])
    stale = MetadataFacetChange(metadata_id=locked.id, before=[promo], after=[promo, "SM"])
    await repo.set_film_tags([stale], source=TaskType.NFO_TAG_REPAIR.value)  # 上次记的: 去掉 SM

    await _handler(repo).handle(NfoTagRepairPayload())

    [(_number, change)] = await repo.list_locked_pending(FacetKind.TAG)
    assert change.after == ["SM"]

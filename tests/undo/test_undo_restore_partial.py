"""(fork) 直接合并、部分恢复、恢复后再编辑时的撤销."""

import asyncio
import importlib
import json
import os
import time

import pytest
from sqlalchemy import text
from sqlmodel import SQLModel, select

from amane import operator_context
from amane.compilation.models import Judgment, Link
from amane.db.models import (
    Actor,
    ActorFieldReview,
    ActorFieldReviewKind,
    ActorFieldReviewStatus,
    Comment,
    FacetDedupReview,
    FacetDedupSource,
    FacetDedupStatus,
    FacetKind,
    ImageReview,
    ImageReviewKind,
    ImageReviewResolution,
    ImageReviewStatus,
    MediaFile,
    Metadata,
    NfoFieldReview,
    NfoReviewChoice,
    NfoReviewStatus,
    Studio,
    Tag,
)
from amane.db.repo_types import WriteMode
from amane.db.repository import Repository
from amane.db.undo_models import UndoRecord
from amane.enums import MetadataField
from amane.undo import undo_dir

pytestmark = pytest.mark.asyncio(loop_scope="function")


async def _all(repo: Repository, model: type[SQLModel]) -> list:
    async with repo._session() as session:
        return list((await session.exec(select(model))).all())


async def _sql(repo: Repository, sql: str, **params: object) -> list[tuple]:
    async with repo._session() as session:
        conn = await session.connection()
        result = await conn.execute(text(sql), params)
        rows = [tuple(r) for r in result.all()] if result.returns_rows else []
        await session.commit()
        return rows


async def _records(repo: Repository) -> list[UndoRecord]:
    """新的在前."""
    records, _ = await repo.list_undo_records(limit=200)
    return records


async def _restore(repo: Repository, record: UndoRecord):
    result = await repo.restore_undo(record.id or 0)
    assert result is not None
    return result


async def _tag_film(repo: Repository, film: int, name: str) -> None:
    tags, _ = await repo.ensure_user_tags([name])
    await repo.apply_metadata_user_tags([film], [tags[0].id or 0], action="attach")


async def _actors(repo: Repository) -> dict[str, str | None]:
    return {a.name: a.birthday for a in await _all(repo, Actor)}


@pytest.mark.parametrize("merge", ["direct", "user_tag"])
async def test_direct_merge_is_recorded_and_fully_undone(repo: Repository, merge: str) -> None:
    await repo.upsert_metadata("TST-001", actors=["甲"], tags=["旧标"])
    await repo.upsert_metadata("TST-002", actors=["乙"], tags=["新标"])
    if merge == "direct":
        await _sql(repo, "update actors set birthday='1990-01-01' where name='甲'")
        ids = {a.name: a.id for a in await _all(repo, Actor)}
        kind, table = FacetKind.ACTOR, "metadata_actors"
    else:
        first, second = [m.id or 0 for m in await _all(repo, Metadata)]
        await _tag_film(repo, first, "甲")
        await _tag_film(repo, second, "乙")
        ids = {name: i for i, name in await _sql(repo, "select id, name from user_tags")}
        kind, table = FacetKind.USER_TAG, "metadata_user_tags"
    before = sorted(await _sql(repo, f"select * from {table}"))
    films = await _sql(repo, "select number, actors, tags from metadata order by number")

    await repo.merge_facets_change(kind, ids["乙"] or 0, [ids["甲"] or 0])

    record = (await _records(repo))[0]
    assert record.action == "merge"
    await _restore(repo, record)
    assert sorted(await _sql(repo, f"select * from {table}")) == before
    assert await _sql(repo, "select number, actors, tags from metadata order by number") == films
    if merge == "direct":
        assert await _actors(repo) == {"甲": "1990-01-01", "乙": None}
    assert next(r for r in await _records(repo) if r.id == record.id).restored_at is not None


async def test_restore_keeps_the_lock_of_a_field_edited_again(repo: Repository) -> None:
    await repo.upsert_metadata("TST-001", actors=["甲"])
    [actor] = await _all(repo, Actor)
    await repo.update_actor(actor.id or 0, mode=WriteMode.MANUAL, birthday="1990-01-01")
    await repo.update_actor(actor.id or 0, mode=WriteMode.MANUAL, birthday="1991-02-02")

    result = await _restore(repo, (await _records(repo))[-1])

    [actor] = await _all(repo, Actor)
    assert actor.birthday == "1991-02-02"
    assert "birthday" in actor.locked_fields
    assert any(s["column"] == "birthday" for s in result.skipped)


async def test_restore_of_a_single_edit_still_unlocks(repo: Repository) -> None:
    await repo.upsert_metadata("TST-001", actors=["甲"])
    [actor] = await _all(repo, Actor)
    await repo.update_actor(actor.id or 0, mode=WriteMode.MANUAL, birthday="1990-01-01")

    await _restore(repo, (await _records(repo))[0])

    [actor] = await _all(repo, Actor)
    assert actor.birthday is None
    assert "birthday" not in actor.locked_fields


async def test_restore_keeps_aliases_edited_again(repo: Repository) -> None:
    await repo.upsert_metadata("TST-001", actors=["甲"])
    [actor] = await _all(repo, Actor)
    await repo.update_actor(actor.id or 0, mode=WriteMode.MANUAL, aliases=["一"])
    await repo.update_actor(actor.id or 0, mode=WriteMode.MANUAL, aliases=["二"])

    await _restore(repo, (await _records(repo))[-1])

    assert await _sql(repo, "select name from actor_aliases") == [("二",)]
    [actor] = await _all(repo, Actor)
    assert "aliases" in actor.locked_fields


async def test_partial_film_restore_works_again_after_the_new_film_is_deleted(repo: Repository) -> None:
    meta = await repo.upsert_metadata("TST-001", title="刮到的")
    await repo.create_comment(meta.id or 0, "评论")
    await repo.update_metadata(meta.id or 0, mode=WriteMode.MANUAL, title="原标题")
    await repo.delete_metadata(meta.id or 0)
    first = (await _records(repo))[0]
    await repo.upsert_metadata("TST-001", title="新标题")
    await _restore(repo, first)
    again = next(m for m in await _all(repo, Metadata))
    await repo.delete_metadata(again.id or 0)

    await _restore(repo, first)

    assert [(m.number, m.title) for m in await _all(repo, Metadata)] == [("TST-001", "原标题")]
    assert [c.body for c in await _all(repo, Comment)] == ["评论"]


async def test_reingested_film_lists_the_hand_edits_that_did_not_come_back(repo: Repository) -> None:
    meta = await repo.upsert_metadata("tst-001", title="刮到的")
    await repo.update_metadata(meta.id or 0, mode=WriteMode.MANUAL, title="手改的")
    await repo.delete_metadata(meta.id or 0)
    record = (await _records(repo))[0]
    await repo.upsert_metadata("TST-001", title="刮到的")

    result = await _restore(repo, record)

    assert [m.number for m in await _all(repo, Metadata)] == ["TST-001"]  # 只差大小写: 按同一部接上
    assert any("title" in m["reason"] for m in result.missing)
    assert (await _records(repo))[-1].restored_at is None


async def test_studio_rename_restore_reaches_films_added_afterwards(repo: Repository) -> None:
    await repo.upsert_metadata("TST-001", studio="片商甲", actors=["人甲"])
    [studio] = await _all(repo, Studio)
    [actor] = await _all(repo, Actor)
    await repo.rename_facet_change(FacetKind.STUDIO, studio.id or 0, "片商乙")
    await repo.rename_facet_change(FacetKind.ACTOR, actor.id or 0, "人乙")
    await repo.upsert_metadata("TST-002", studio="片商乙", actors=["人乙"])
    records = await _records(repo)

    for record in records:
        await _restore(repo, record)

    films = await _sql(repo, "select number, studio, actors from metadata order by number")
    assert [(n, s, json.loads(a)) for n, s, a in films] == [
        ("TST-001", "片商甲", ["人甲"]),
        ("TST-002", "片商甲", ["人甲"]),
    ]


async def test_deleted_tag_comes_back_into_a_list_changed_since(repo: Repository) -> None:
    await repo.upsert_metadata("TST-001", tags=["一", "二", "三"])
    ids = {t.name: t.id for t in await _all(repo, Tag)}
    await repo.batch_delete_facets(FacetKind.TAG, [ids["二"] or 0])
    record = (await _records(repo))[0]
    await repo.upsert_metadata("TST-001", tags=["一", "三", "四"])

    await _restore(repo, record)

    [meta] = await _all(repo, Metadata)
    assert meta.tags == ["一", "二", "三", "四"]
    links = await _sql(repo, "select t.name from metadata_tags l join tags t on t.id = l.tag_id order by l.position")
    assert [n for (n,) in links] == ["一", "二", "三", "四"]


async def test_skipped_list_does_not_leave_a_lone_link(repo: Repository) -> None:
    await repo.upsert_metadata("TST-001", actors=["甲", "乙"])
    ids = {a.name: a.id for a in await _all(repo, Actor)}
    await repo.batch_delete_facets(FacetKind.ACTOR, [ids["乙"] or 0])
    record = (await _records(repo))[0]
    [meta] = await _all(repo, Metadata)
    await repo.update_metadata(meta.id or 0, mode=WriteMode.MANUAL, actors=["丙"])  # 用户锁住了名单

    await _restore(repo, record)

    linked = await _sql(repo, "select a.name from metadata_actors l join actors a on a.id = l.actor_id")
    assert linked == [("丙",)]


async def test_undo_of_a_restore_keeps_an_entity_used_since(repo: Repository) -> None:
    await repo.upsert_metadata("TST-001", tags=["一"])
    [tag] = await _all(repo, Tag)
    await repo.batch_delete_facets(FacetKind.TAG, [tag.id or 0])
    await _restore(repo, (await _records(repo))[0])
    restored = (await _records(repo))[0]
    await repo.upsert_metadata("TST-002", tags=["一"])

    await _restore(repo, restored)

    assert [t.name for t in await _all(repo, Tag)] == ["一"]
    assert len(await _sql(repo, "select * from metadata_tags")) == 1


async def test_restored_note_in_the_api_has_no_progress(repo: Repository) -> None:
    from amane.api.routes.undo import _item

    meta = await repo.upsert_metadata("TST-001")
    await repo.delete_metadata(meta.id or 0)
    await _restore(repo, (await _records(repo))[0])

    item = _item((await _records(repo))[-1])

    assert "done" not in json.loads(item.restored_note or "{}")


async def test_old_orphan_archive_gets_seven_days_from_discovery(repo: Repository) -> None:
    meta = await repo.upsert_metadata("TST-001")
    await repo.delete_metadata(meta.id or 0)
    [record] = await _records(repo)
    async with repo._session() as session:
        directory = undo_dir(session)
    path = directory / record.file
    os.utime(path, (time.time() - 30 * 86400, time.time() - 30 * 86400))
    await _sql(repo, "delete from undo_records")

    await repo.check_undo_records()

    assert path.is_file()
    marker = path.with_name(f"{path.name}.orphan")
    os.utime(marker, (time.time() - 8 * 86400, time.time() - 8 * 86400))
    await repo.check_undo_records()
    assert not path.exists()
    assert not marker.exists()


async def test_busy_archive_is_not_marked_broken(repo: Repository, monkeypatch: pytest.MonkeyPatch) -> None:
    meta = await repo.upsert_metadata("TST-001")
    await repo.delete_metadata(meta.id or 0)

    def busy(*_: object) -> None:
        raise PermissionError("busy")

    with monkeypatch.context() as patch:
        patch.setattr("amane.db.repos.undo.read_archive", busy)
        assert await repo.check_undo_records() == 0
    assert (await _records(repo))[0].blocked_reason is None


async def test_broken_mark_is_cleared_once_the_archive_reads_again(repo: Repository) -> None:
    meta = await repo.upsert_metadata("TST-001")
    await repo.delete_metadata(meta.id or 0)
    [record] = await _records(repo)
    async with repo._session() as session:
        path = undo_dir(session) / record.file
    data = path.read_bytes()
    broken = bytearray(data)
    broken[len(broken) // 2] ^= 0xFF
    path.write_bytes(bytes(broken))
    assert await repo.check_undo_records() == 1

    path.write_bytes(data)
    await repo.check_undo_records()

    assert (await _records(repo))[0].blocked_reason is None


async def test_restore_commits_in_chunks_and_resumes(repo: Repository, monkeypatch: pytest.MonkeyPatch) -> None:
    ids = [(await repo.upsert_metadata(f"TST-{i:03d}", actors=["甲"])).id or 0 for i in range(20)]
    await repo.batch_delete_metadata(ids)
    record = (await _records(repo))[0]
    module = importlib.import_module("amane.undo.restore")
    monkeypatch.setattr(module, "HOLD_SECONDS", 0.0)
    monkeypatch.setattr(module, "YIELD_SECONDS", 0.0)

    real = module._Restorer.restore_row
    calls = 0

    async def fail_halfway(self, entry) -> None:
        nonlocal calls
        calls += 1
        if calls == 12:
            raise RuntimeError("断电")
        await real(self, entry)

    with monkeypatch.context() as patch:
        patch.setattr(module._Restorer, "restore_row", fail_halfway)
        with pytest.raises(RuntimeError):
            await repo.restore_undo(record.id or 0)
    assert 0 < len(await _all(repo, Metadata)) < 20
    partial = next(r for r in await _records(repo) if r.id == record.id)
    assert partial.restored_at is None

    await _restore(repo, record)

    assert len(await _all(repo, Metadata)) == 20
    assert len(await _sql(repo, "select * from metadata_actors")) == 20
    assert next(r for r in await _records(repo) if r.id == record.id).restored_at is not None
    for undo in [r for r in await _records(repo) if r.action == "restore"]:
        await _restore(repo, undo)  # 撤回两次放回 (中断的和续上的): 一部不剩
    assert await _all(repo, Metadata) == []


async def _nfo_review(repo: Repository) -> tuple[int, int]:
    meta = await repo.upsert_metadata("TST-001", title="网上标题")
    async with repo._session() as session:
        review = NfoFieldReview(
            metadata_id=meta.id or 0,
            field=MetadataField.TITLE,
            status=NfoReviewStatus.PENDING,
            nfo_value="旧标题",
            online_value="网上标题",
        )
        session.add(review)
        await session.commit()
        return meta.id or 0, review.id or 0


async def test_resolved_review_can_go_back_to_pending(repo: Repository) -> None:
    _, review_id = await _nfo_review(repo)
    await repo.resolve_nfo_review(review_id, NfoReviewChoice.NFO, {"title": "旧标题"})

    await _restore(repo, (await _records(repo))[0])

    [meta] = await _all(repo, Metadata)
    assert meta.title == "网上标题"
    assert "title" not in meta.locked_fields
    [review] = await _all(repo, NfoFieldReview)
    assert (review.status, review.choice) == (NfoReviewStatus.PENDING, None)


async def test_review_is_not_reverted_when_the_value_changed_since(repo: Repository) -> None:
    metadata_id, review_id = await _nfo_review(repo)
    await repo.resolve_nfo_review(review_id, NfoReviewChoice.NFO, {"title": "旧标题"})
    record = (await _records(repo))[0]
    await repo.update_metadata(metadata_id, mode=WriteMode.MANUAL, title="又改的标题")

    result = await _restore(repo, record)

    [meta] = await _all(repo, Metadata)
    assert meta.title == "又改的标题"
    [review] = await _all(repo, NfoFieldReview)
    assert review.status == NfoReviewStatus.MANUAL
    assert [s["column"] for s in result.skipped] == ["title"]
    assert next(r for r in await _records(repo) if r.id == record.id).restored_at is None


async def test_rejected_duplicate_group_and_kept_actor_field_go_back(repo: Repository) -> None:
    await repo.upsert_metadata("TST-001", actors=["甲"])
    [actor] = await _all(repo, Actor)
    await repo.update_actor(actor.id or 0, mode=WriteMode.MANUAL, birthday="1990-01-01")
    async with repo._session() as session:
        dup = FacetDedupReview(
            kind=FacetKind.TAG, names=["一", "1"], source=FacetDedupSource.RULE, status=FacetDedupStatus.PENDING
        )
        field = ActorFieldReview(
            actor_id=actor.id or 0,
            field="birthday",
            kind=ActorFieldReviewKind.CONFLICT,
            status=ActorFieldReviewStatus.PENDING,
            candidates={"1991-01-01": ["x"]},
        )
        session.add_all([dup, field])
        await session.commit()
    await repo.reject_facet_dedup(dup.id or 0)
    await repo.resolve_actor_field_review(field.id or 0)

    for record in [r for r in await _records(repo) if r.kind.startswith("review_")]:
        await _restore(repo, record)

    assert [r.status for r in await _all(repo, FacetDedupReview)] == [FacetDedupStatus.PENDING]
    assert [r.status for r in await _all(repo, ActorFieldReview)] == [ActorFieldReviewStatus.PENDING]


async def test_confirmed_duplicate_group_goes_back_to_pending(repo: Repository) -> None:
    await repo.upsert_metadata("TST-001", tags=["巨乳"])
    await repo.upsert_metadata("TST-002", tags=["大胸"])
    async with repo._session() as session:
        review = FacetDedupReview(
            kind=FacetKind.TAG, names=["巨乳", "大胸"], source=FacetDedupSource.RULE, status=FacetDedupStatus.PENDING
        )
        session.add(review)
        await session.commit()
    await repo.merge_facet_group(FacetKind.TAG, ["巨乳", "大胸"], "巨乳", review=review.id or 0, record=True)

    await _restore(repo, (await _records(repo))[0])

    assert sorted(t.name for t in await _all(repo, Tag)) == ["大胸", "巨乳"]
    [row] = await _all(repo, FacetDedupReview)
    assert row.status == FacetDedupStatus.PENDING


async def test_cover_review_goes_back_to_pending(repo: Repository) -> None:
    meta = await repo.upsert_metadata("TST-001")
    async with repo._session() as session:
        review = ImageReview(
            metadata_id=meta.id or 0, kind=ImageReviewKind.LOCAL_DIFFERS, status=ImageReviewStatus.PENDING
        )
        session.add(review)
        await session.commit()
    async with repo.cover_review_record(review.id or 0, meta.id or 0):
        await repo.settle_image_review(review.id or 0, ImageReviewResolution.KEPT)

    await _restore(repo, (await _records(repo))[0])

    [row] = await _all(repo, ImageReview)
    assert (row.status, row.resolution) == (ImageReviewStatus.PENDING, None)


async def test_media_record_does_not_come_back_into_the_library_that_took_its_id(repo: Repository) -> None:
    old = await repo.create_library("旧库", "/old")
    media = await repo.create_media_file(old.id or 0, path="/old/TST-001.mp4")
    await repo.delete_media_file(media.id or 0)
    record = (await _records(repo))[0]
    await repo.delete_library(old.id or 0)
    new = await repo.create_library("新库", "/new")
    assert new.id != old.id  # (Q623) 编号不再复用
    async with repo._session() as session:  # 加编号不复用之前复用过编号的库里, 仍不能放回别的库
        await session.execute(text("UPDATE libraries SET id = :old WHERE id = :new"), {"old": old.id, "new": new.id})
        await session.commit()

    result = await _restore(repo, record)

    assert await _all(repo, MediaFile) == []
    assert result.restored == 0 and result.missing


async def test_restore_does_not_write_onto_the_link_that_took_the_row_id(repo: Repository) -> None:
    compilation = await repo.upsert_metadata("TST-100")
    source = await repo.upsert_metadata("TST-001")
    kept = Link("TST-100", "TST-001", compilation_id=compilation.id, source_id=source.id)
    other = Link("TST-100", "TST-002", compilation_id=compilation.id)  # 原片不在库里
    await repo.replace_compilations(Judgment(links=(kept, other)))
    await repo.delete_metadata(source.id or 0)
    record = (await _records(repo))[0]
    # 重算整批替换: 行号从头排, 原来那条的行号现在是另一条
    await repo.replace_compilations(Judgment(links=(other, Link("TST-100", "TST-001", compilation_id=compilation.id))))

    await _restore(repo, record)

    restored = next(m for m in await _all(repo, Metadata) if m.number == "TST-001")
    links = dict(await _sql(repo, "select source_number, source_id from compilation_links"))
    assert links == {"TST-002": None, "TST-001": restored.id}


async def test_batch_delete_leaves_a_gap_between_batches(repo: Repository, monkeypatch: pytest.MonkeyPatch) -> None:
    ids = [(await repo.upsert_metadata(f"TST-{i:03d}")).id or 0 for i in range(3)]
    monkeypatch.setattr(importlib.import_module("amane.db.repos.metadata"), "BATCH_SIZE", 1)
    real = asyncio.sleep
    gaps: list[float] = []

    async def spy(delay: float, *args: object) -> None:
        gaps.append(delay)
        await real(0, *args)

    monkeypatch.setattr(asyncio, "sleep", spy)

    await repo.batch_delete_metadata(ids)

    assert len([g for g in gaps if g > 0]) == 2  # 批与批之间让别的进程写库


async def test_who_touched_the_row_last_does_not_count_as_a_change(repo: Repository) -> None:
    """操作者列是记账: 审核之后别人碰过同一行 (结论没变), 恢复照常."""
    _, review_id = await _nfo_review(repo)
    with operator_context.as_operator("ui"):
        await repo.resolve_nfo_review(review_id, NfoReviewChoice.NFO, {"title": "旧标题"})
    record = (await _records(repo))[0]
    with operator_context.as_operator("api:other"):
        async with repo._session() as session:
            review = await session.get(NfoFieldReview, review_id)
            assert review is not None
            review.online_value = "另一个网上标题"
            session.add(review)
            await session.commit()

    result = await _restore(repo, record)

    assert result.skipped == [] and result.notes == []
    [review] = await _all(repo, NfoFieldReview)
    assert (review.status, review.choice) == (NfoReviewStatus.PENDING, None)

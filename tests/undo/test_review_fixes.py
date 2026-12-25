"""(fork) 审核发现的问题各一条回归."""

import asyncio
import json
import os
import time
from datetime import UTC, datetime

import pytest
from sqlalchemy import text
from sqlmodel import SQLModel, select

from amane.db.models import Actor, Comment, FacetKind, MediaFile, Metadata, RoutineType, Schedule, Studio, Tag
from amane.db.repository import Repository
from amane.db.shielded import ShieldedSession
from amane.db.undo_models import UndoRecord
from amane.undo import recording, undo_dir
from amane.undo.store import clean_value
from amane.undo.translations import KIND as TRANSLATIONS

pytestmark = pytest.mark.asyncio(loop_scope="function")


async def _all(repo: Repository, model: type[SQLModel]) -> list:
    async with repo._session() as session:
        return list((await session.exec(select(model))).all())


async def _restore_oldest(repo: Repository, kind: str):
    records, _ = await repo.list_undo_records(kind=kind)
    result = await repo.restore_undo(records[-1].id or 0)
    assert result is not None
    return result


async def test_restore_picks_the_edited_film_not_the_first_one(repo: Repository) -> None:
    await repo.upsert_metadata("TST-000")  # 无关的片, 编号最小
    await repo.upsert_metadata("TST-001", studio="片商S2")
    [studio] = await _all(repo, Studio)
    await repo.batch_delete_facets(FacetKind.STUDIO, [studio.id or 0])

    await _restore_oldest(repo, "facet_delete")

    assert {m.number: m.studio for m in await _all(repo, Metadata)} == {"TST-000": None, "TST-001": "片商S2"}


async def test_restore_of_a_rename_leaves_a_later_namesake_alone(repo: Repository) -> None:
    await repo.upsert_metadata("TST-001", actors=["甲"])
    [actor] = await _all(repo, Actor)
    await repo.rename_facet_change(FacetKind.ACTOR, actor.id or 0, "乙")
    await repo.rename_facet_change(FacetKind.ACTOR, actor.id or 0, "丙")
    async with repo._session() as session:
        session.add(Actor(name="乙"))
        await session.commit()

    await _restore_oldest(repo, "facet_rename")

    assert sorted(a.name for a in await _all(repo, Actor)) == ["丙", "乙"]


async def test_cancel_during_commit_keeps_the_archive(repo: Repository, monkeypatch: pytest.MonkeyPatch) -> None:
    meta = await repo.upsert_metadata("TST-001")
    real = ShieldedSession.commit

    async def commit_then_cancel(self: ShieldedSession) -> None:
        await real(self)
        raise asyncio.CancelledError

    with monkeypatch.context() as patch:
        patch.setattr(ShieldedSession, "commit", commit_then_cancel)
        with pytest.raises(asyncio.CancelledError):
            await repo.delete_metadata(meta.id or 0)
    assert await _all(repo, Metadata) == []

    await _restore_oldest(repo, "film_delete")

    assert [m.number for m in await _all(repo, Metadata)] == ["TST-001"]


async def test_startup_drops_old_archives_without_a_record(repo: Repository) -> None:
    await repo.upsert_metadata("TST-001")
    [meta] = await _all(repo, Metadata)
    await repo.delete_metadata(meta.id)
    async with repo._session() as session:
        directory = undo_dir(session)
    [record], _ = await repo.list_undo_records()
    orphan = directory / "202601" / "000000-orphan.json.zst"
    fresh = directory / "202601" / "000001-fresh.json.zst"
    orphan.parent.mkdir(parents=True, exist_ok=True)
    for path in (orphan, fresh):
        path.write_bytes(b"x")
    old = time.time() - 30 * 86400
    os.utime(orphan, (old, old))
    os.utime(directory / record.file, (old, old))

    await repo.check_undo_records()
    assert orphan.exists()  # 7 天从发现没有记录指向起算, 不按文件自己的时间

    for marker in directory.glob("*/*.orphan"):
        if marker.name.startswith(orphan.name):
            os.utime(marker, (old, old))
    await repo.check_undo_records()

    assert not orphan.exists() and fresh.exists() and (directory / record.file).is_file()


async def test_locks_and_sources_are_reverted_key_by_key(repo: Repository) -> None:
    await repo.upsert_metadata("TST-001")
    [meta] = await _all(repo, Metadata)

    async def put(locked: list[str], sources: dict[str, str]) -> None:
        async with repo._session() as session:
            row = await session.get(Metadata, meta.id)
            assert row is not None
            row.locked_fields, row.field_sources = locked, sources
            session.add(row)
            await session.commit()

    async with repo._session() as session, recording(session, kind="t", title="t", action="update") as rec:
        await rec.capture("metadata", [meta.id])
        row = await session.get(Metadata, meta.id)
        assert row is not None
        row.locked_fields, row.field_sources = ["title"], {"title": "manual"}
        session.add(row)
        await rec.commit()
    await put(["title", "studio"], {"title": "manual", "studio": "dmm"})  # 之后别的字段又动过

    await _restore_oldest(repo, "t")

    [meta] = await _all(repo, Metadata)
    assert meta.locked_fields == ["studio"] and meta.field_sources == {"studio": "dmm"}


async def test_partial_restore_can_be_retried_without_duplicates(repo: Repository) -> None:
    films = [(await repo.upsert_metadata(number)).id or 0 for number in ("TST-001", "TST-002")]
    ids = [comment.id for film in films if (comment := await repo.create_comment(film, f"评 {film}"))]
    async with repo._session() as session, recording(session, kind="t", title="t", action="delete") as rec:
        await rec.capture("comments", ids)
        for comment_id in ids:
            await session.delete(await session.get(Comment, comment_id))
        await rec.commit()
    async with repo._session() as session:
        await session.delete(await session.get(Metadata, films[1]))
        await session.commit()

    first = await _restore_oldest(repo, "t")
    second = await _restore_oldest(repo, "t")

    assert first.restored == 1 and len(first.missing) == 1
    assert second.restored == 0 and len(second.missing) == 1 and not second.already
    assert len(await _all(repo, Comment)) == 1
    records, _ = await repo.list_undo_records(kind="t")
    assert records[-1].restored_at is None and records[-1].restored_note


async def test_reused_film_id_does_not_receive_old_comments(repo: Repository) -> None:
    old = (await repo.upsert_metadata("TST-001")).id or 0
    comment = await repo.create_comment(old, "旧片的评论")
    assert comment is not None
    await repo.delete_comment(comment.id or 0)
    async with repo._session() as session:
        await session.delete(await session.get(Metadata, old))
        await session.commit()
    assert (await repo.upsert_metadata("TST-002")).id == old  # 编号被新片用上了

    records, _ = await repo.list_undo_records()
    result = await repo.restore_undo(records[0].id or 0)

    assert result is not None and result.restored == 0 and result.missing
    assert await _all(repo, Comment) == []


async def test_restored_film_uses_the_actors_current_name(repo: Repository) -> None:
    meta = await repo.upsert_metadata("TST-001", actors=["旧名"])
    await repo.delete_metadata(meta.id or 0)
    async with repo._session() as session:
        [actor] = (await session.exec(select(Actor))).all()
        actor.name = "新名"
        session.add(actor)
        await session.commit()

    await _restore_oldest(repo, "film_delete")

    assert [a.name for a in await _all(repo, Actor)] == ["新名"]
    assert [m.actors for m in await _all(repo, Metadata)] == [["新名"]]


async def test_film_added_again_gets_the_users_data_back(repo: Repository) -> None:
    old = (await repo.upsert_metadata("TST-001", actors=["甲"])).id or 0
    await repo.create_comment(old, "我的评论")
    await repo.delete_metadata(old)
    await repo.upsert_metadata("TST-009")  # 占掉旧编号
    new = (await repo.upsert_metadata("TST-001", actors=["乙"])).id or 0

    result = await _restore_oldest(repo, "film_delete")

    assert not result.missing
    assert [c.metadata_id for c in await _all(repo, Comment)] == [new]
    assert {m.number: m.actors for m in await _all(repo, Metadata)} == {"TST-009": [], "TST-001": ["乙"]}


async def test_one_broken_archive_does_not_stop_the_batch(repo: Repository) -> None:
    ids = [(await repo.upsert_metadata(f"TST-00{i}")).id or 0 for i in range(1, 4)]
    for film in ids:
        await repo.delete_metadata(film)
    records, _ = await repo.list_undo_records()
    async with repo._session() as session:
        directory = undo_dir(session)
        for record in records:
            row = await session.get(UndoRecord, record.id)
            assert row is not None
            row.batch = "b1"
            session.add(row)
        await session.commit()
    (directory / records[1].file).write_bytes(b"broken")

    result = await repo.restore_undo_batch("b1")

    assert result is not None and result.notes
    assert sorted(m.number for m in await _all(repo, Metadata)) == ["TST-001", "TST-003"]


async def test_restored_schedule_does_not_fire_at_once(repo: Repository) -> None:
    schedule = await repo.create_schedule(cron="0 3 * * *", task_type=next(iter(RoutineType)), payload={})
    await repo.update_schedule(schedule.id or 0, next_run=datetime(2000, 1, 1, tzinfo=UTC))
    await repo.delete_schedule(schedule.id or 0)

    await _restore_oldest(repo, (await repo.list_undo_records())[0][0].kind)

    [back] = await _all(repo, Schedule)
    assert back.enabled and back.next_run is None


async def test_undoing_a_restore_after_a_new_file_was_bound(repo: Repository) -> None:
    library = await repo.create_library(name="库", path="/lib")
    meta = await repo.upsert_metadata("TST-001")
    await repo.delete_metadata(meta.id or 0)
    first = await _restore_oldest(repo, "film_delete")
    async with repo._session() as session:
        session.add(
            MediaFile(path="/lib/n.mp4", path_key="/lib/n.mp4", library_id=library.id or 0, metadata_id=meta.id)
        )
        await session.commit()

    result = await repo.restore_undo(first.record_id or 0)

    assert result is not None
    assert await _all(repo, Metadata) == []
    assert [m.metadata_id for m in await _all(repo, MediaFile)] == [None]


def test_passkeys_and_feed_queries_are_not_archived() -> None:
    url = "https://example.invalid/rss?passkey=AAAA1111&cat=2"
    assert "AAAA1111" not in str(clean_value("feeds", "url", url))
    payload = json.dumps(
        {
            "passkey": "AAAA1111",
            "rsskey": "BBBB2222",
            "pwd": "CCCC3333",
            "sid": "DDDD4444",
            "session": "EEEE5555",
            "number": "TST-001",
        }
    )
    cleaned = str(clean_value("tasks", "payload", payload))
    assert "TST-001" in cleaned
    assert not any(secret in cleaned for secret in ("AAAA1111", "BBBB2222", "CCCC3333", "DDDD4444", "EEEE5555"))
    assert "AAAA1111" not in str(clean_value("tasks", "payload", json.dumps({"u": url})))


async def test_restoring_a_rename_reports_names_for_nfo_sync(repo: Repository) -> None:
    meta = await repo.upsert_metadata("TST-001", actors=["甲", "丙"], studio="旧片商")
    [studio] = await _all(repo, Studio)
    await repo.rename_facet_change(FacetKind.STUDIO, studio.id or 0, "新片商")
    actor = next(a for a in await _all(repo, Actor) if a.name == "甲")
    await repo.rename_facet_change(FacetKind.ACTOR, actor.id or 0, "乙")

    records, _ = await repo.list_undo_records(kind="facet_rename")
    renames, films = [], set()
    for record in records:
        result = await repo.restore_undo(record.id or 0)
        assert result is not None
        renames += result.renames
        films |= set(result.films)

    assert renames == [("actor", "乙", "甲"), ("studio", "新片商", "旧片商")] and films == {meta.id}


async def test_bulk_edits_archive_only_the_film_columns_they_change(repo: Repository) -> None:
    await repo.upsert_metadata("TST-001", tags=["大标签"], studio="片商甲", plot="很长的简介")
    [studio] = await _all(repo, Studio)
    await repo.batch_delete_facets(FacetKind.STUDIO, [studio.id or 0])
    [tag] = await _all(repo, Tag)
    await repo.rename_facet_change(FacetKind.TAG, tag.id or 0, "改名标签")

    records, _ = await repo.list_undo_records()
    for record in records:
        found = await repo.get_undo_record(record.id or 0)
        assert found is not None and found[1] is not None
        films = [e["before"] for e in found[1]["entries"] if e["t"] == "metadata" and e["before"]]
        assert films and all("plot" not in row and "raw" not in row for row in films)
    for record in records:
        result = await repo.restore_undo(record.id or 0)
        assert result is not None and not result.missing
    [meta] = await _all(repo, Metadata)
    assert (meta.tags, meta.studio, meta.plot) == (["大标签"], "片商甲", "很长的简介")


async def test_restore_reports_why_a_row_cannot_be_written(repo: Repository) -> None:
    async with repo._session() as session, recording(session, kind="t", title="t", action="delete") as rec:
        rec.add({"t": "actors", "before": {"id": 5}, "after": None, "root": True})  # 缺必填列
        rec.add({"t": "gone_table", "before": {"id": 1}, "after": None, "root": True})
        await rec.commit()

    result = await _restore_oldest(repo, "t")

    reasons = {m["table"]: m["reason"] for m in result.missing}
    assert "缺" in reasons["actors"] and "没有这张表" in reasons["gone_table"]


async def test_dropped_columns_are_listed_and_old_missing_backups_are_flagged(repo: Repository) -> None:
    async with repo._session() as session:
        session.add(Actor(name="甲"))
        await session.commit()
        conn = await session.connection()
        row = dict((await conn.execute(text("SELECT * FROM actors"))).mappings().one())
        await conn.execute(text("DELETE FROM actors"))
        await session.commit()
    async with repo._session() as session, recording(session, kind=TRANSLATIONS, title="t", action="delete") as rec:
        rec.add({"t": "actors", "before": {**row, "gone_column": 1}, "after": None, "root": True})
        await rec.commit()

    assert await repo.check_undo_records(limit=0) == 1
    async with repo._session() as session:
        row = (await session.exec(select(UndoRecord))).one()
        row.blocked_reason = None
        session.add(row)
        await session.commit()
    result = await _restore_oldest(repo, TRANSLATIONS)

    assert any(s["column"] == "gone_column" for s in result.skipped)

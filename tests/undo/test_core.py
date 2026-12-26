"""(fork) 撤销记录核心: 取前像、放回、再撤回去、跳过后来改过的列."""

from pathlib import Path

import pytest
from sqlalchemy import Column, ForeignKey, Integer, String, Table, text
from sqlmodel import SQLModel, select

from amane.db.models import Actor, ActorAlias, Comment, Metadata, MetadataActor, MetadataUserTag, UserTag
from amane.db.repository import Repository
from amane.db.undo_models import UndoRecord
from amane.undo import UndoWriteError, recording, referencing

pytestmark = pytest.mark.asyncio(loop_scope="function")


async def _delete(repo: Repository, table: str, row_id: int) -> int:
    """直接用核心删一行 (各删除入口另有自己的测试)."""
    async with (
        repo._write_session() as session,
        recording(session, kind="test", title=f"删 {table}", action="delete") as rec,
    ):
        await rec.capture(table, [row_id])
        conn = await session.connection()
        await conn.execute(text(f'DELETE FROM "{table}" WHERE id = :v'), {"v": row_id})
        record = await rec.commit()
    assert record is not None and record.id is not None
    return record.id


async def _all(repo: Repository, model: type[SQLModel]) -> list:
    async with repo._session() as session:
        return list((await session.exec(select(model))).all())


async def _film(repo: Repository, number: str = "AAA-001") -> int:
    meta = await repo.upsert_metadata(number, title="片名", actors=["演员甲"], studio="商")
    assert meta.id is not None
    await repo.create_comment(meta.id, "好看")
    async with repo._write_session() as session:
        tag = UserTag(name=f"标 {number}")
        session.add(tag)
        await session.flush()
        assert tag.id is not None
        session.add(MetadataUserTag(metadata_id=meta.id, user_tag_id=tag.id))
        await session.commit()
    return meta.id


async def test_delete_and_restore_brings_back_children(repo: Repository) -> None:
    film = await _film(repo)
    links = await _all(repo, MetadataActor)
    record_id = await _delete(repo, "metadata", film)
    assert await _all(repo, Comment) == [] and await _all(repo, MetadataActor) == []

    result = await repo.restore_undo(record_id)
    assert result is not None and not result.missing and not result.skipped
    [meta] = await _all(repo, Metadata)
    assert (meta.id, meta.number, meta.title, meta.studio) == (film, "AAA-001", "片名", "商")
    assert [c.body for c in await _all(repo, Comment)] == ["好看"]
    assert await _all(repo, MetadataActor) == links
    assert len(await _all(repo, MetadataUserTag)) == 1


async def test_restore_twice_does_nothing_and_restore_can_be_undone(repo: Repository) -> None:
    record_id = await _delete(repo, "metadata", await _film(repo))
    first = await repo.restore_undo(record_id)
    second = await repo.restore_undo(record_id)
    assert first is not None and second is not None and second.already and second.restored == 0
    assert len(await _all(repo, Metadata)) == 1

    assert first.record_id is not None
    await repo.restore_undo(first.record_id)  # 撤回这次恢复
    assert await _all(repo, Metadata) == [] and await _all(repo, Comment) == []


async def test_taken_id_gets_a_new_one_and_children_follow(repo: Repository) -> None:
    film = await _film(repo)
    record_id = await _delete(repo, "metadata", film)
    other = await repo.upsert_metadata("BBB-002")
    assert other.id == film

    result = await repo.restore_undo(record_id)
    assert result is not None and not result.missing
    by_number = {m.number: m.id for m in await _all(repo, Metadata)}
    assert by_number["AAA-001"] != film
    assert [c.metadata_id for c in await _all(repo, Comment)] == [by_number["AAA-001"]]
    assert [c.metadata_id for c in await _all(repo, MetadataActor)] == [by_number["AAA-001"]]


async def test_actor_swept_after_delete_is_restored_with_the_film(repo: Repository) -> None:
    film = await _film(repo)
    [actor] = await _all(repo, Actor)
    await repo.update_actor(actor.id, aliases=["别名甲"])
    record_id = await _delete(repo, "metadata", film)
    async with repo._write_session() as session:  # 空条目清理把演员收走了
        conn = await session.connection()
        await conn.execute(text("DELETE FROM actor_aliases"))
        await conn.execute(text("DELETE FROM actors"))
        await session.commit()

    result = await repo.restore_undo(record_id)
    assert result is not None and not result.missing
    assert [a.name for a in await _all(repo, Actor)] == ["演员甲"]
    assert [a.name for a in await _all(repo, ActorAlias)] == ["别名甲"]
    assert len(await _all(repo, MetadataActor)) == 1


async def test_columns_edited_afterwards_are_kept_and_listed(repo: Repository) -> None:
    film = await _film(repo)
    [comment] = await _all(repo, Comment)
    async with repo._write_session() as session, recording(session, kind="test", title="改评论", action="edit") as rec:
        await rec.capture("comments", [comment.id])
        row = await session.get(Comment, comment.id)
        assert row is not None
        row.body = "改过"
        session.add(row)
        record = await rec.commit()
    assert record is not None and record.id is not None
    await repo.update_comment(comment.id, body="又改了")

    result = await repo.restore_undo(record.id)
    assert result is not None and result.restored == 0
    assert [(s["column"], s["id"]) for s in result.skipped] == [("body", comment.id)]
    assert [c.body for c in await _all(repo, Comment)] == ["又改了"]
    assert film


async def test_nothing_is_changed_when_the_archive_cannot_be_written(repo: Repository, tmp_path: Path) -> None:
    film = await _film(repo)
    (tmp_path / "archive").write_text("占住", encoding="utf-8")
    with pytest.raises(UndoWriteError):
        await _delete(repo, "metadata", film)
    assert len(await _all(repo, Metadata)) == 1 and len(await _all(repo, Comment)) == 1
    assert await _all(repo, UndoRecord) == []


async def test_archive_is_removed_when_the_change_fails(repo: Repository, tmp_path: Path) -> None:
    film = await _film(repo)
    with pytest.raises(RuntimeError):
        async with (
            repo._write_session() as session,
            recording(session, kind="test", title="删", action="delete") as rec,
        ):
            await rec.capture("metadata", [film])
            raise RuntimeError("改库失败")
    assert not list((tmp_path / "archive" / "undo").rglob("*.zst"))


async def test_secret_columns_keep_no_old_value(repo: Repository) -> None:
    table = Table(
        "undo_secret_probe",
        SQLModel.metadata,
        Column("id", Integer, primary_key=True),
        Column("api_token", String),
        Column("metadata_id", Integer, ForeignKey("metadata.id", ondelete="CASCADE")),
    )
    try:
        assert ("undo_secret_probe", "metadata_id") in referencing("metadata")  # 新增的引用自动带上
        await repo.initialize()
        film = await _film(repo)
        async with repo._write_session() as session:
            conn = await session.connection()
            await conn.execute(table.insert().values(api_token="very-secret", metadata_id=film))
            await session.commit()
        record_id = await _delete(repo, "metadata", film)
        found = await repo.get_undo_record(record_id)
        assert found is not None and "very-secret" not in str(found[1])

        result = await repo.restore_undo(record_id)
        assert result is not None and [s["column"] for s in result.skipped] == ["api_token"]
        async with repo._session() as session:
            conn = await session.connection()
            assert (await conn.execute(select(table.c.api_token, table.c.metadata_id))).all() == [(None, film)]
    finally:
        SQLModel.metadata.remove(table)


async def test_cleanup_drops_old_records_and_their_files(repo: Repository, tmp_path: Path) -> None:
    first = await _delete(repo, "metadata", await _film(repo))
    second = await _delete(repo, "metadata", await _film(repo, "BBB-002"))
    async with repo._write_session() as session:
        row = await session.get(UndoRecord, first)
        assert row is not None
        row.created_at = row.created_at.replace(year=row.created_at.year - 2)
        session.add(row)
        await session.commit()

    assert (await repo.cleanup_undo(0, 0)).records == 0
    assert (await repo.cleanup_undo(180, 1)).records == 1  # 超容量只清已恢复的, 第二条还没恢复
    assert [r.id for r in await _all(repo, UndoRecord)] == [second]
    assert len(list((tmp_path / "archive" / "undo").rglob("*.zst"))) == 1
    assert [r.id for r in (await repo.list_undo_records(query="metadata", restored=False))[0]] == [second]
    assert await repo.list_undo_records(restored=True) == ([], 0)


async def test_secrets_inside_json_and_urls_are_not_archived(repo: Repository, tmp_path: Path) -> None:
    feed = await repo.create_feed(name="源", url="https://rss.example.com/x?passkey=abcdef123456&token=zzz999zzz999")
    assert feed.id is not None
    schedule_payload = '{"library_id": 1, "api_key": "very-secret-key", "nested": [{"cookie": "c=1"}]}'
    async with repo._write_session() as session:
        conn = await session.connection()
        await conn.execute(
            text("INSERT INTO schedules (cron, task_type, payload, enabled) VALUES ('* * * * *', 'REFRESH', :p, 1)"),
            {"p": schedule_payload},
        )
        await session.commit()
    async with repo._write_session() as session, recording(session, kind="test", title="删", action="delete") as rec:
        await rec.capture("feeds", [feed.id])
        await rec.capture("schedules", [1])
        conn = await session.connection()
        await conn.execute(text("DELETE FROM feeds"))
        await conn.execute(text("DELETE FROM schedules"))
        record = await rec.commit()
    assert record is not None and record.id is not None
    found = await repo.get_undo_record(record.id)
    assert found is not None
    for secret in ("very-secret-key", "c=1", "zzz999zzz999"):
        assert secret not in str(found[1])

    result = await repo.restore_undo(record.id)
    assert result is not None
    assert sorted((s["table"], s["column"]) for s in result.skipped) == [("feeds", "url"), ("schedules", "payload")]
    async with repo._session() as session:
        conn = await session.connection()
        [(url, enabled)] = (await conn.execute(text("SELECT url, enabled FROM feeds"))).all()
        [(payload,)] = (await conn.execute(text("SELECT payload FROM schedules"))).all()
    assert "zzz999zzz999" not in url and enabled == 0
    assert "library_id" in payload and "very-secret-key" not in payload


async def test_startup_check_blocks_broken_archives(repo: Repository, tmp_path: Path) -> None:
    good = await _delete(repo, "metadata", await _film(repo))
    bad = await _delete(repo, "metadata", await _film(repo, "BBB-002"))
    async with repo._session() as session:
        row = await session.get(UndoRecord, bad)
        assert row is not None
    (tmp_path / "archive" / "undo" / row.file).write_bytes(b"")

    assert await repo.check_undo_records() == 1
    reasons = {r.id: r.blocked_reason for r in await _all(repo, UndoRecord)}
    assert reasons[good] is None and reasons[bad]

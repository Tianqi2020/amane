"""(fork) 删媒体库、清空演员、评论、订阅源等: 都能放回."""

from pathlib import Path
from types import SimpleNamespace
from typing import Any, cast

import pytest
from sqlalchemy import text
from sqlmodel import SQLModel, select

from amane.agent.trace import delete_session_dir
from amane.app.trash_janitor import TrashJanitor
from amane.config.manager import UndoConfig
from amane.db.models import (
    Actor,
    ActorAlias,
    Comment,
    Feed,
    FeedItem,
    Library,
    MediaFile,
    RoutineType,
    SavedQuery,
    SavedQueryEntity,
    Schedule,
)
from amane.db.repository import Repository
from amane.enums import Language, MetadataField
from amane.llm.cache import TranslationCache
from amane.parsing import StereoFormat

pytestmark = pytest.mark.asyncio(loop_scope="function")


async def _all(repo: Repository, model: type[SQLModel]) -> list:
    async with repo._session() as session:
        return list((await session.exec(select(model))).all())


async def _add(repo: Repository, *rows: SQLModel) -> None:
    async with repo._write_session() as session:
        session.add_all(rows)
        await session.commit()


async def _restore_last(repo: Repository, kind: str):
    records, _ = await repo.list_undo_records(kind=kind)
    assert records and records[0].id is not None, kind
    result = await repo.restore_undo(records[0].id)
    assert result is not None
    return result


async def _library_with_file(repo: Repository) -> tuple[int, int, int]:
    library = await repo.create_library(name="库", path="/lib")
    other = await repo.create_library(name="来源库", path="/in")
    meta = await repo.upsert_metadata("AAA-001")
    assert library.id and other.id and meta.id
    await repo.update_library(other.id, organize_target_id=library.id, auto_organize=True)
    await _add(
        repo,
        MediaFile(
            path="/lib/a.mp4",
            path_key="/lib/a.mp4",
            library_id=library.id,
            metadata_id=meta.id,
            stereo_format=StereoFormat.NONE,
            chinese_subtitle=True,
        ),
    )
    return library.id, other.id, meta.id


async def test_deleted_library_comes_back(repo: Repository) -> None:
    library, other, film = await _library_with_file(repo)
    assert await repo.delete_library(library) == 1

    result = await _restore_last(repo, "library_delete")

    assert not result.missing and not result.skipped
    libraries = {lib.id: lib for lib in await _all(repo, Library)}
    assert libraries[library].name == "库"
    assert (libraries[other].organize_target_id, libraries[other].auto_organize) == (library, True)
    [media] = await _all(repo, MediaFile)
    assert (media.metadata_id, media.stereo_format, media.chinese_subtitle) == (film, StereoFormat.NONE, True)


async def test_rebuilt_library_gets_its_file_bindings_back(repo: Repository) -> None:
    library, _, film = await _library_with_file(repo)
    await repo.delete_library(library)
    rebuilt = await repo.create_library(name="重建的库", path="/lib")
    assert rebuilt.id is not None
    await _add(repo, MediaFile(path="/lib/a.mp4", path_key="/lib/a.mp4", library_id=rebuilt.id))

    result = await _restore_last(repo, "library_delete")

    assert not result.missing
    assert sorted(lib.name for lib in await _all(repo, Library)) == ["来源库", "重建的库"]
    [media] = await _all(repo, MediaFile)
    assert (media.library_id, media.metadata_id, media.stereo_format) == (rebuilt.id, film, StereoFormat.NONE)
    assert any(s["column"] == "name" for s in result.skipped)


async def _actor(repo: Repository, name: str) -> int:
    await repo.upsert_metadata(f"AAA-{name}", actors=[name])
    actor = next(a for a in await _all(repo, Actor) if a.name == name)
    await repo.update_actor(actor.id, birthday="1990-01-02", height=160, aliases=[f"{name}别名"])
    return actor.id


@pytest.mark.parametrize("batch", [False, True])
async def test_cleared_actor_comes_back(repo: Repository, batch: bool) -> None:
    await _check_clear(repo, batch)


async def test_cleared_actors_in_batch_come_back(repo: Repository) -> None:
    await _check_clear(repo, True)


async def _check_clear(repo: Repository, batch: bool) -> None:
    ids = [await _actor(repo, "演员甲")] + ([await _actor(repo, "演员乙")] if batch else [])
    before = {a.id: (a.birthday, a.height, a.locked_fields) for a in await _all(repo, Actor)}
    if batch:
        assert await repo.batch_clear_actor_person(ids) == (2, 0)
    else:
        assert await repo.clear_actor_person(ids[0]) is not None

    result = await _restore_last(repo, "actor_clear")

    assert not result.missing and not result.skipped
    assert {a.id: (a.birthday, a.height, a.locked_fields) for a in await _all(repo, Actor)} == before
    assert len(await _all(repo, ActorAlias)) == len(ids)


async def test_comment_edit_and_delete(repo: Repository) -> None:
    meta = await repo.upsert_metadata("AAA-001")
    assert meta.id is not None
    comment = await repo.create_comment(meta.id, "原文")
    assert comment is not None and comment.id is not None
    await repo.update_comment(comment.id, body="改后")
    await _restore_last(repo, "comment_edit")
    assert [c.body for c in await _all(repo, Comment)] == ["原文"]

    assert await repo.delete_comment(comment.id)
    await _restore_last(repo, "comment_delete")
    assert [c.body for c in await _all(repo, Comment)] == ["原文"]


async def test_feed_with_history_comes_back(repo: Repository) -> None:
    feed = await repo.create_feed(name="源", url="https://rss.example.com/x")
    assert feed.id is not None
    await _add(repo, FeedItem(feed_id=feed.id, item_key="k1"), FeedItem(feed_id=feed.id, item_key="k2"))
    ids = [i.id for i in await _all(repo, FeedItem)]
    await repo.delete_feed_items(feed.id, ids[:1])
    await _restore_last(repo, "feed_items_delete")
    assert len(await _all(repo, FeedItem)) == 2

    await repo.delete_feed(feed.id)
    await _restore_last(repo, "feed_delete")
    [back] = await _all(repo, Feed)
    assert back.id == feed.id and {i.feed_id for i in await _all(repo, FeedItem)} == {feed.id}


async def test_schedule_and_saved_query_and_tracking(repo: Repository) -> None:
    await _add(
        repo,
        Schedule(cron="1 * * * *", task_type=RoutineType.CLEANUP, payload={}, name="定时"),
        SavedQuery(sql="SELECT 1", name="查询", entity=SavedQueryEntity.METADATA, persisted=True),
    )
    [schedule] = await _all(repo, Schedule)
    assert await repo.delete_schedule(schedule.id)
    await _restore_last(repo, "schedule_delete")
    assert [s.name for s in await _all(repo, Schedule)] == ["定时"]

    assert await repo.delete_saved_queries([1]) == (1, 0)
    await _restore_last(repo, "saved_query_delete")
    async with repo._session() as session:
        conn = await session.connection()
        assert (await conn.execute(text("SELECT name FROM saved_queries"))).scalars().all() == ["查询"]


async def test_translation_cache_backup_is_restored_without_overwriting(repo: Repository, tmp_path: Path) -> None:
    cache = TranslationCache(tmp_path / "translations.db")
    await cache.put("あ", Language.ZH_CN, MetadataField.TITLE, "提示", "甲", "m")
    await repo.record_translation_clear(tmp_path / "translations.db")
    await cache.clear()
    await cache.put("い", Language.ZH_CN, MetadataField.TITLE, "提示", "乙", "m")

    result = await _restore_last(repo, "translation_cache_clear")

    assert not result.missing
    assert await cache.has_output("甲", MetadataField.TITLE) and await cache.has_output("乙", MetadataField.TITLE)
    await cache.close()


async def test_removed_session_directory_is_not_deleted_for_good(tmp_path: Path) -> None:
    folder = tmp_path / "agent" / "sessions" / "1"
    folder.mkdir(parents=True)
    (folder / "messages.json").write_text("[]", encoding="utf-8")
    delete_session_dir(tmp_path, 1)
    assert not folder.exists()
    assert [p.name for p in (tmp_path / "trash").rglob("messages.json")] == ["messages.json"]


@pytest.mark.parametrize(("days", "left"), [(0, 1), (30, 0)])
async def test_retention_setting_drives_cleanup(repo: Repository, days: int, left: int) -> None:
    await _check_retention(repo, days, left)


async def test_retention_setting_keeps_or_drops(repo: Repository) -> None:
    await _check_retention(repo, 0, 1)
    await _check_retention(repo, 30, 0)


async def _check_retention(repo: Repository, days: int, left: int) -> None:
    meta = await repo.upsert_metadata(f"AAA-{days}")
    assert meta.id is not None
    comment = await repo.create_comment(meta.id, "旧的")
    assert comment is not None and comment.id is not None and await repo.delete_comment(comment.id)
    async with repo._write_session() as session:
        conn = await session.connection()
        await conn.execute(text("UPDATE undo_records SET created_at = '2020-01-01 00:00:00'"))
        await session.commit()
    hot = SimpleNamespace(undo=UndoConfig(retention_days=days, max_gb=0))
    janitor = TrashJanitor(repo, cast("Any", SimpleNamespace(hot=hot)), cast("Any", None))
    await janitor.run_undo_once()
    assert (await repo.list_undo_records())[1] == left
    await repo.cleanup_undo(1, 0)

"""``reimport_fields`` 限定范围的重刮: 范围外被锁的字段完全不动, 批量重导不排整理, 规则解锁不越界."""

from __future__ import annotations

from typing import TYPE_CHECKING

import pytest

from amane.db.models import Metadata, NfoFieldReview, NfoReviewChoice, NfoReviewStatus, TaskType
from amane.db.repo_types import WriteMode
from amane.enums import MetadataField
from amane.handlers import ScrapePayload
from amane.lineage.guard import lineage_write
from amane.llm.adjudicator import Choice
from amane.parsing import ContentType
from tests.handlers.test_legacy_nfo_import import NFO, DatesCrawler, FakeAdjudicator, OnlineCrawler, _handler, _media
from tests.handlers.test_reimport_reset import _first_import, _payload, _row, legacy_lock

if TYPE_CHECKING:
    from pathlib import Path

    from amane.db.repository import Repository
    from amane.media import ResourceStore

F = MetadataField
MIN = 60.0


def _snapshot(rows: list) -> list[tuple]:
    return sorted(
        (
            str(r.review.field),
            r.review.status,
            r.review.choice,
            r.review.reason,
            r.review.confidence,
            r.review.nfo_value,
            r.review.online_value,
        )
        for r in rows
    )


@pytest.mark.asyncio
async def test_out_of_scope_locked_row_is_untouched_and_still_unadjudicated(
    repo: Repository, resource_store: ResourceStore, tmp_path: Path
) -> None:
    """H3: 范围外被锁字段的待审行 (reason / confidence 为空) 逐字段不变, 仍算「没经过大模型」."""
    media_id = await _first_import(repo, resource_store, tmp_path)
    meta = await repo.get_metadata_by_number("ABC-123")
    assert meta is not None and meta.id is not None
    await repo.set_metadata_locks(meta.id, {F.TITLE})  # 用户在界面上点了锁
    before, _ = await repo.list_nfo_reviews(metadata_id=meta.id)
    assert before[0].review.reason == "" and before[0].review.confidence is None
    handler = _handler(repo, resource_store, OnlineCrawler(), FakeAdjudicator(Choice.ONLINE))

    payload = _payload(media_id, reset=True).model_copy(update={"reimport_fields": [F.PLOT]})
    await handler.handle(payload)

    after, _ = await repo.list_nfo_reviews(metadata_id=meta.id)
    assert _snapshot(after) == _snapshot(before)
    assert after[0].review.id == before[0].review.id
    again = await repo.get_metadata(meta.id)
    assert again is not None and "title" in again.locked_fields and again.title == "中文标题"
    assert [f.media_id for f in await repo.list_unadjudicated_files()] == [media_id]


@pytest.mark.asyncio
async def test_out_of_scope_unlocked_field_behaves_like_plain_rescrape(
    repo: Repository, resource_store: ResourceStore, tmp_path: Path
) -> None:
    """H4: 范围外没锁的字段照普通重刮: 按这一轮判定写值、换审核行 (导入不加锁)."""
    media_id = await _first_import(repo, resource_store, tmp_path)
    meta = await repo.get_metadata_by_number("ABC-123")
    assert meta is not None and meta.id is not None
    await repo.set_metadata_locks(meta.id, set())  # 用户 / 先前流程解开了 title 的锁
    handler = _handler(repo, resource_store, OnlineCrawler(), FakeAdjudicator(Choice.ONLINE))

    payload = _payload(media_id, reset=True).model_copy(update={"reimport_fields": [F.PLOT]})
    await handler.handle(payload)

    again = await repo.get_metadata(meta.id)
    assert again is not None and again.title == "日本語タイトル" and "title" not in again.locked_fields
    rows, _ = await repo.list_nfo_reviews(metadata_id=meta.id)
    assert [(str(r.review.field), r.review.status) for r in rows] == [("title", NfoReviewStatus.LLM)]


async def _two_part_copy(repo: Repository, tmp_path: Path) -> tuple[int, int, int]:
    lib = await repo.create_library(name="auto", path=str(tmp_path), auto_organize=True)
    assert lib.id is not None
    folder = tmp_path / "ABC-123"
    folder.mkdir()
    (folder / "ABC-123.nfo").write_text(NFO, encoding="utf-8")
    ids = []
    for part in ("cd1", "cd2"):
        video = folder / f"ABC-123-{part}.mp4"
        video.write_bytes(b"")
        media = await repo.create_media_file(lib.id, path=str(video), duration=60 * MIN)
        assert media.id is not None
        ids.append(media.id)
    return lib.id, ids[0], ids[1]


@pytest.mark.asyncio
@pytest.mark.parametrize("no_organize", [True, False])
async def test_no_organize_blocks_completed_copy_release(
    repo: Repository, resource_store: ResourceStore, tmp_path: Path, no_organize: bool
) -> None:
    """H1: 带 no_organize 的刮削 (批量重导) 在多段副本凑齐后也不为其余分段补排整理."""
    _, first, second = await _two_part_copy(repo, tmp_path)
    handler = _handler(repo, resource_store, OnlineCrawler(), None)
    base = {"number": "ABC-123", "content_type": ContentType.CENSORED, "legacy_nfo": True}

    await handler.handle(ScrapePayload(media_file_id=second, no_organize=True, **base))
    assert not await repo.list_tasks(task_types=(TaskType.ORGANIZE,), limit=10)
    result = await handler.handle(ScrapePayload(media_file_id=first, no_organize=no_organize, **base))

    assert result.success is True
    organize = await repo.list_tasks(task_types=(TaskType.ORGANIZE,), limit=10)
    if no_organize:
        assert organize == [] and not [f for f in result.followups if f.task_type is TaskType.ORGANIZE]
    else:
        assert len(organize) == 1  # 对照: 不带标记时凑齐的副本照常补排


async def _locked_release_case(repo: Repository, resource_store: ResourceStore, tmp_path: Path, **row: object) -> int:
    """片已经导入过; release 被锁在配信日 (规则取实体日时本该解开). 默认是旧版本导入留下的锁 (无用户记录); ``user=True`` 是手改写入随之加的锁."""
    media_id = await _media(repo, tmp_path)
    nfo = tmp_path / "ABC-123" / "ABC-123.nfo"
    nfo.write_text(
        "<movie><num>ABC-123</num><title>ABC-123 日本語タイトル</title><premiered>2025-06-17</premiered></movie>",
        encoding="utf-8",
    )
    handler = _handler(repo, resource_store, DatesCrawler(), None)
    await handler.handle(_payload(media_id, reset=False))
    meta = await repo.get_metadata_by_number("ABC-123")
    assert meta is not None and meta.id is not None
    if row.get("user"):
        await repo.update_metadata(meta.id, release="2025-06-17", mode=WriteMode.MANUAL)
    else:
        async with lineage_write("manual"), repo._session() as session:
            db_row = await session.get(Metadata, meta.id)
            assert db_row is not None
            db_row.release = "2025-06-17"
            await session.commit()
        await legacy_lock(repo, meta.id, "release")
    async with repo._session() as session:
        db_row = await session.get(Metadata, meta.id)
        assert db_row is not None
        db_row.field_sources = {**(db_row.field_sources or {}), "release": row.get("source", "local_nfo")}  # type: ignore[dict-item]
        await session.commit()
    if row.get("manual_row"):
        await repo.replace_nfo_reviews(
            meta.id,
            [NfoFieldReview(metadata_id=0, field=F.RELEASE, status=NfoReviewStatus.MANUAL, choice=NfoReviewChoice.NFO)],
        )
    return media_id


@pytest.mark.asyncio
async def test_scope_blocks_stale_release_unlock(
    repo: Repository, resource_store: ResourceStore, tmp_path: Path
) -> None:
    """H2: 限定范围 (不含 release) 的重刮, release 的锁、值、审核行都不变."""
    media_id = await _locked_release_case(repo, resource_store, tmp_path)
    meta = await repo.get_metadata_by_number("ABC-123")
    assert meta is not None and meta.id is not None
    handler = _handler(repo, resource_store, DatesCrawler(), None)
    before, _ = await repo.list_nfo_reviews(metadata_id=meta.id)

    payload = _payload(media_id, reset=True).model_copy(update={"reimport_fields": [F.PLOT]})
    await handler.handle(payload)

    again = await repo.get_metadata(meta.id)
    assert again is not None and "release" in again.locked_fields and again.release == "2025-06-17"
    after, _ = await repo.list_nfo_reviews(metadata_id=meta.id)
    assert _snapshot(after) == _snapshot(before)


@pytest.mark.asyncio
@pytest.mark.parametrize(
    "case",
    [{"source": "manual"}, {"manual_row": True}, {"user": True}],
    ids=["manual_source", "manual_row", "user_record"],
)
async def test_stale_release_unlock_respects_manual(
    repo: Repository, resource_store: ResourceStore, tmp_path: Path, case: dict
) -> None:
    media_id = await _locked_release_case(repo, resource_store, tmp_path, **case)
    handler = _handler(repo, resource_store, DatesCrawler(), None)

    await handler.handle(_payload(media_id, reset=False))

    meta = await repo.get_metadata_by_number("ABC-123")
    assert meta is not None and "release" in meta.locked_fields and meta.release == "2025-06-17"


@pytest.mark.asyncio
async def test_clear_skips_held_fields_and_replace_preserves_rows(repo: Repository) -> None:
    """M4 / H3: skip_fields 里的字段行与锁保持一致; preserve 只留旧行不插新行、不改 reason."""
    meta = await repo.upsert_metadata("SKP-001")
    assert meta.id is not None
    await repo.set_metadata_locks(meta.id, {F.TITLE, F.PLOT})
    await repo.replace_nfo_reviews(
        meta.id,
        [
            _row(F.TITLE, NfoReviewStatus.PENDING, None, nfo_value="a", online_value="b"),
            _row(F.PLOT, NfoReviewStatus.PENDING, None, nfo_value="c", online_value="d"),
        ],
    )
    cleared = await repo.clear_stale_field_reviews([meta.id], skip_fields=[F.TITLE])
    assert cleared == 1
    got = await repo.get_metadata(meta.id)
    assert got is not None and got.locked_fields == ["title", "plot"]  # 清行不动锁
    rows, _ = await repo.list_nfo_reviews(metadata_id=meta.id)
    assert [str(r.review.field) for r in rows] == ["title"]

    await repo.replace_nfo_reviews(
        meta.id, [_row(F.TITLE, NfoReviewStatus.PENDING, None, nfo_value="x", online_value="y")], preserve=[F.TITLE]
    )
    rows, _ = await repo.list_nfo_reviews(metadata_id=meta.id)
    assert [(r.review.nfo_value, r.review.reason) for r in rows] == [("a", "")]


@pytest.mark.asyncio
@pytest.mark.parametrize("no_organize", [True, False])
async def test_no_organize_blocks_organize_for_withdrawn_duration_review(
    repo: Repository, resource_store: ResourceStore, tmp_path: Path, no_organize: bool
) -> None:
    """同片另一份副本挂着片长待审, 这次刮削把待审撤掉了: no_organize 为真不为它补排整理 (假为对照)."""
    from amane.config import VideoInfoConfig
    from amane.db.models import MediaFileStatus
    from amane.handlers.duration_review import check_durations

    lib = await repo.create_library(name="auto", path=str(tmp_path), auto_organize=True)
    assert lib.id is not None
    folder = tmp_path / "ABC-123"
    folder.mkdir()
    (folder / "ABC-123.nfo").write_text(NFO, encoding="utf-8")
    meta = await repo.upsert_metadata("ABC-123", runtime=100)
    assert meta.id is not None
    ids = []
    for name, minutes in (("ABC-123.mp4", 100), ("ABC-123-C.mp4", 120)):  # 第二份是中字副本, 单独判
        (folder / name).write_bytes(b"")
        media = await repo.create_media_file(
            lib.id, path=str(folder / name), duration=minutes * MIN, metadata_id=meta.id, status=MediaFileStatus.SCRAPED
        )
        assert media.id is not None
        ids.append(media.id)
    assert (await check_durations(repo, VideoInfoConfig())).created == 1  # 中字副本 120 对 100: 待审
    assert not await repo.list_tasks(task_types=(TaskType.ORGANIZE,), limit=10)

    # 重刮把标称片长改成 120: 中字副本相符, 待审撤掉; 刮到的这份 (100 分) 改成不符.
    payload = ScrapePayload(
        number="ABC-123",
        content_type=ContentType.CENSORED,
        media_file_id=ids[0],
        legacy_nfo=True,
        no_organize=no_organize,
    )
    result = await _handler(repo, resource_store, OnlineCrawler(), None).handle(payload)

    assert result.success is True
    organize = await repo.list_tasks(task_types=(TaskType.ORGANIZE,), limit=10)
    if no_organize:
        assert organize == []
    else:
        assert [t.payload["media_file_ids"] for t in organize] == [[ids[1]]]

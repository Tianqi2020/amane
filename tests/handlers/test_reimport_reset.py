"""重新开始重提的刮削 (``reimport_reset``): 旧 NFO 导入成功、写库之前清上一轮字段审核并按规则解锁."""

from __future__ import annotations

from typing import TYPE_CHECKING

import pytest

from amane.db.models import Metadata, NfoFieldReview, NfoReviewChoice, NfoReviewStatus
from amane.db.repo_types import WriteMode
from amane.enums import MetadataField
from amane.handlers import ScrapePayload
from amane.handlers.legacy_nfo import chosen_value, import_untouched
from amane.llm.adjudicator import Choice
from amane.parsing import ContentType
from tests.handlers.test_legacy_nfo_import import FakeAdjudicator, OnlineCrawler, _handler, _media

if TYPE_CHECKING:
    from pathlib import Path

    from amane.db.repository import Repository
    from amane.media import ResourceStore

F = MetadataField


def _payload(media_id: int | None, *, reset: bool) -> ScrapePayload:
    return ScrapePayload(
        number="ABC-123",
        content_type=ContentType.CENSORED,
        media_file_id=media_id,
        legacy_nfo=True,
        reimport_reset=reset,
    )


async def _first_import(repo: Repository, resource_store: ResourceStore, tmp_path: Path) -> int:
    """没有大模型: title 沿用旧 NFO 并待审, 加锁."""
    media_id = await _media(repo, tmp_path)
    await _handler(repo, resource_store, OnlineCrawler(), None).handle(_payload(media_id, reset=False))
    meta = await repo.get_metadata_by_number("ABC-123")
    assert meta is not None and "title" in meta.locked_fields and meta.title == "中文标题"
    return media_id


@pytest.mark.asyncio
async def test_reset_clears_unlocks_so_new_ruling_lands(
    repo: Repository, resource_store: ResourceStore, tmp_path: Path
) -> None:
    media_id = await _first_import(repo, resource_store, tmp_path)
    handler = _handler(repo, resource_store, OnlineCrawler(), FakeAdjudicator(Choice.ONLINE))

    result = await handler.handle(_payload(media_id, reset=True))

    assert result.success is True and result.result is not None
    assert result.result.cleared_field_reviews == 1
    meta = await repo.get_metadata_by_number("ABC-123")
    assert meta is not None
    assert meta.title == "日本語タイトル"  # 解锁后新一轮判定 (选网上) 写得进去
    _, total = await repo.list_nfo_reviews(status=NfoReviewStatus.PENDING)
    assert total == 0


@pytest.mark.asyncio
async def test_without_reset_old_lock_blocks_new_ruling(
    repo: Repository, resource_store: ResourceStore, tmp_path: Path
) -> None:
    media_id = await _first_import(repo, resource_store, tmp_path)
    handler = _handler(repo, resource_store, OnlineCrawler(), FakeAdjudicator(Choice.ONLINE))

    result = await handler.handle(_payload(media_id, reset=False))

    assert result.result is not None and result.result.cleared_field_reviews == 0
    meta = await repo.get_metadata_by_number("ABC-123")
    assert meta is not None and meta.title == "中文标题"


@pytest.mark.asyncio
async def test_failed_import_touches_nothing(repo: Repository, resource_store: ResourceStore, tmp_path: Path) -> None:
    media_id = await _first_import(repo, resource_store, tmp_path)
    (tmp_path / "ABC-123" / "ABC-123.nfo").unlink()  # 旧 NFO 找不到: 退回普通刮削
    handler = _handler(repo, resource_store, OnlineCrawler(), FakeAdjudicator(Choice.ONLINE))

    result = await handler.handle(_payload(media_id, reset=True))

    assert result.result is not None and result.result.cleared_field_reviews == 0
    meta = await repo.get_metadata_by_number("ABC-123")
    assert meta is not None and meta.id is not None
    assert "title" in meta.locked_fields and meta.title == "中文标题"
    rows, total = await repo.list_nfo_reviews(metadata_id=meta.id)
    assert total == 1 and rows[0].review.status is NfoReviewStatus.PENDING


async def _seed_review(repo: Repository, review: NfoFieldReview, **manual: object) -> int:
    """一部带一条审核行的片; ``manual`` 经 MANUAL 写入 (同时加锁), 再单独补来源."""
    meta = await repo.upsert_metadata("ZZZ-001")
    assert meta.id is not None
    sources = manual.pop("field_sources", None)
    await repo.update_metadata(meta.id, mode=WriteMode.MANUAL, **manual)  # type: ignore[arg-type]
    if sources is not None:
        # MANUAL 写入会把字段来源记成手改; 这里要的是导入写下的来源, 直接改库.
        async with repo._session() as session:
            row = await session.get(Metadata, meta.id)
            assert row is not None
            row.field_sources = {**(row.field_sources or {}), **sources}  # type: ignore[dict-item]
            await session.commit()
    await repo.replace_nfo_reviews(meta.id, [review])
    return meta.id


def _row(field: MetadataField, status: NfoReviewStatus, choice: NfoReviewChoice | None, **kw) -> NfoFieldReview:
    return NfoFieldReview(metadata_id=0, field=field, status=status, choice=choice, **kw)


@pytest.mark.asyncio
async def test_union_row_unlocks_only_when_value_is_the_union(repo: Repository) -> None:
    nfo, online = ["中文字幕"], ["巨乳"]
    union = chosen_value(NfoReviewChoice.UNION, nfo, online)
    review = _row(
        F.TAGS, NfoReviewStatus.LLM, NfoReviewChoice.UNION, nfo_value=nfo, online_value=online, confidence=0.9
    )
    untouched = await _seed_review(repo, review, tags=union, field_sources={"tags": "local_nfo"})
    assert await repo.clear_stale_field_reviews([untouched], may_unlock=import_untouched) == 1
    assert (await repo.get_metadata(untouched)).locked_fields == []  # type: ignore[union-attr]


@pytest.mark.asyncio
async def test_union_row_edited_afterwards_stays_locked(repo: Repository) -> None:
    nfo, online = ["中文字幕"], ["巨乳"]
    review = _row(
        F.TAGS, NfoReviewStatus.LLM, NfoReviewChoice.UNION, nfo_value=nfo, online_value=online, confidence=0.9
    )
    # 来源仍是旧 NFO, 但值被人改过 (不是并集).
    edited = await _seed_review(repo, review, tags=["手改"], field_sources={"tags": "local_nfo"})
    assert await repo.clear_stale_field_reviews([edited], may_unlock=import_untouched) == 1  # 行照删
    meta = await repo.get_metadata(edited)
    assert meta is not None and meta.locked_fields == ["tags"]


@pytest.mark.asyncio
async def test_rule_decided_row_is_deleted_but_user_lock_kept(repo: Repository) -> None:
    review = _row(
        F.RELEASE,
        NfoReviewStatus.LLM,
        NfoReviewChoice.ONLINE,
        nfo_value="2020-01-01",
        online_value="2020-01-02",
        confidence=None,
        reason="规则: 取实体日",
    )
    # 值恰好等于 online_value: 若不是规则行就会被解锁; 规则行当初没加锁, 现在的锁是用户的.
    meta_id = await _seed_review(repo, review, release="2020-01-02")
    assert await repo.clear_stale_field_reviews([meta_id], may_unlock=import_untouched) == 1
    meta = await repo.get_metadata(meta_id)
    assert meta is not None and meta.locked_fields == ["release"]
    _, total = await repo.list_nfo_reviews(metadata_id=meta_id)
    assert total == 0


# --- reimport_fields: 只在指定字段范围内清行与解锁 ---


async def _seed_scoped(repo: Repository) -> int:
    """title / plot / tags / studio 都带导入写下的审核行与锁 (来源 local_nfo, 值等于旧 NFO); 另有 actors 的 MANUAL 行."""
    meta = await repo.upsert_metadata("SCP-001")
    assert meta.id is not None
    await repo.update_metadata(
        meta.id, mode=WriteMode.MANUAL, title="旧标题", plot="旧简介", tags=["旧"], studio="旧片商", actors=["甲"]
    )
    async with repo._session() as session:
        row = await session.get(Metadata, meta.id)
        assert row is not None
        row.field_sources = dict.fromkeys(("title", "plot", "tags", "studio", "actors"), "local_nfo")
        await session.commit()
    reviews = [
        _row(F.TITLE, NfoReviewStatus.PENDING, None, nfo_value="旧标题", online_value="新标题"),
        _row(
            F.PLOT, NfoReviewStatus.LLM, NfoReviewChoice.NFO, nfo_value="旧简介", online_value="新简介", confidence=0.9
        ),
        _row(F.TAGS, NfoReviewStatus.LLM, NfoReviewChoice.NFO, nfo_value=["旧"], online_value=["新"], confidence=0.9),
        _row(F.STUDIO, NfoReviewStatus.PENDING, None, nfo_value="旧片商", online_value="新片商"),
        _row(F.ACTORS, NfoReviewStatus.MANUAL, NfoReviewChoice.NFO, nfo_value=["甲"], online_value=["乙"]),
    ]
    await repo.replace_nfo_reviews(meta.id, reviews)
    return meta.id


@pytest.mark.asyncio
async def test_fields_scope_leaves_studio_review_and_lock(repo: Repository) -> None:
    meta_id = await _seed_scoped(repo)
    cleared = await repo.clear_stale_field_reviews(
        [meta_id], may_unlock=import_untouched, fields=[F.PLOT, F.TAGS, F.TITLE]
    )
    assert cleared == 3
    meta = await repo.get_metadata(meta_id)
    assert meta is not None
    assert "title" not in meta.locked_fields and "plot" not in meta.locked_fields and "tags" not in meta.locked_fields
    assert "studio" in meta.locked_fields and "actors" in meta.locked_fields
    rows, _ = await repo.list_nfo_reviews(metadata_id=meta_id)
    assert sorted(str(r.review.field) for r in rows) == ["actors", "studio"]


@pytest.mark.asyncio
async def test_fields_scope_keeps_manual_row_lock(repo: Repository) -> None:
    meta_id = await _seed_scoped(repo)
    # 范围内的 plot 另有 MANUAL 行 (用户手动定过): 锁保持, MANUAL 行不删.
    await repo.replace_nfo_reviews(
        meta_id,
        [
            _row(F.PLOT, NfoReviewStatus.MANUAL, NfoReviewChoice.NFO, nfo_value="旧简介", online_value="新简介"),
            _row(F.TITLE, NfoReviewStatus.PENDING, None, nfo_value="旧标题", online_value="新标题"),
        ],
    )
    cleared = await repo.clear_stale_field_reviews([meta_id], may_unlock=import_untouched, fields=[F.PLOT, F.TITLE])
    assert cleared == 1
    meta = await repo.get_metadata(meta_id)
    assert meta is not None and "plot" in meta.locked_fields and "title" not in meta.locked_fields
    rows, _ = await repo.list_nfo_reviews(metadata_id=meta_id)
    assert any(r.review.field is F.PLOT and r.review.status is NfoReviewStatus.MANUAL for r in rows)


@pytest.mark.asyncio
async def test_no_fields_means_all(repo: Repository) -> None:
    meta_id = await _seed_scoped(repo)
    assert await repo.clear_stale_field_reviews([meta_id], may_unlock=import_untouched) == 4
    meta = await repo.get_metadata(meta_id)
    assert meta is not None and meta.locked_fields == ["actors"]


def test_payload_fields_serialization() -> None:
    assert "reimport_fields" not in ScrapePayload(number="A-1", reimport_reset=True).model_dump(mode="json")
    dumped = ScrapePayload(number="A-1", reimport_reset=True, reimport_fields=[F.PLOT]).model_dump(mode="json")
    assert dumped["reimport_fields"] == ["plot"]
    assert ScrapePayload.model_validate({"number": "A-1"}).reimport_fields == []


@pytest.mark.asyncio
async def test_scrape_out_of_scope_field_keeps_lock_value_and_review(
    repo: Repository, resource_store: ResourceStore, tmp_path: Path
) -> None:
    media_id = await _first_import(repo, resource_store, tmp_path)  # title 待审并加锁
    handler = _handler(repo, resource_store, OnlineCrawler(), FakeAdjudicator(Choice.ONLINE))

    payload = _payload(media_id, reset=True).model_copy(update={"reimport_fields": [F.PLOT, F.TAGS]})
    result = await handler.handle(payload)

    assert result.result is not None and result.result.cleared_field_reviews == 0
    meta = await repo.get_metadata_by_number("ABC-123")
    assert meta is not None and meta.id is not None
    assert "title" in meta.locked_fields and meta.title == "中文标题"
    rows, _ = await repo.list_nfo_reviews(metadata_id=meta.id)
    assert [(str(r.review.field), r.review.status) for r in rows] == [("title", NfoReviewStatus.PENDING)]

    # 范围含 title: 与不限范围一样解锁并写入新判定.
    result = await handler.handle(_payload(media_id, reset=True).model_copy(update={"reimport_fields": [F.TITLE]}))
    assert result.result is not None and result.result.cleared_field_reviews == 1
    meta = await repo.get_metadata_by_number("ABC-123")
    assert meta is not None and meta.title == "日本語タイトル"

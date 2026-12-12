"""没读旧 NFO 文件的普通刮削用库里存的旧 NFO 快照 (``raw["local_nfo"]``) 走同一套比对: 旧 NFO 是排在最后的第一层来源.

网上没有值的字段仍取旧 NFO 的值; 已有判定行且两边值没变的冲突沿用原判定、不再问大模型 (待人工的值也不来回变);
只有新出现的冲突才裁决; 从没导入过旧 NFO 的片行为不变.
"""

from __future__ import annotations

from typing import TYPE_CHECKING

import pytest

from amane.crawlers.models import MediaMetadata
from amane.db.models import NfoFieldReview, NfoReviewChoice, NfoReviewStatus
from amane.enums import MetadataField
from amane.handlers import ScrapePayload
from amane.llm.adjudicator import Choice
from amane.parsing import ContentType
from tests.handlers.test_legacy_nfo_import import FakeAdjudicator, OnlineCrawler, _handler, _media
from tests.handlers.test_reimport_reset import _first_import, _payload

if TYPE_CHECKING:
    from pathlib import Path

    from amane.db.repository import Repository
    from amane.media import ResourceStore

F = MetadataField


def _plain() -> ScrapePayload:
    """不带文件、不读旧 NFO 的普通刮削 (定期重刮 / 合并后重刮同款)."""
    return ScrapePayload(number="ABC-123", content_type=ContentType.CENSORED, use_cache=set())


class RenamedCrawler:
    """标题换了一个写法的网上来源: 与上一轮存下的判定对不上, 是新出现的冲突."""

    async def fetch(self, query, options=None) -> MediaMetadata | None:
        return MediaMetadata.model_validate(
            {"number": "ABC-123", "title": "別の日本語タイトル", "studio": "片商", "actors": ["演员甲"], "runtime": 120}
        )


async def _title_row(repo: Repository, metadata_id: int):
    rows, _ = await repo.list_nfo_reviews(metadata_id=metadata_id)
    return next(r.review for r in rows if r.review.field is F.TITLE)


@pytest.mark.asyncio
async def test_plain_scrape_keeps_values_only_the_legacy_nfo_has(
    repo: Repository, resource_store: ResourceStore, tmp_path: Path
) -> None:
    """简介只有旧 NFO 有 (网上没有): 普通刮削后仍是旧 NFO 的简介, 来源仍记 local_nfo, 快照还在 raw 里."""
    await _first_import(repo, resource_store, tmp_path)

    await _handler(repo, resource_store, OnlineCrawler(), None).handle(_plain())

    meta = await repo.get_metadata_by_number("ABC-123")
    assert meta is not None
    assert meta.plot == "旧简介" and meta.field_sources["plot"] == "local_nfo"
    assert meta.raw["local_nfo"]["plot"] == "旧简介" and "_stale" not in meta.raw["local_nfo"]


@pytest.mark.asyncio
async def test_plain_scrape_keeps_llm_choice_of_nfo_without_asking_again(
    repo: Repository, resource_store: ResourceStore, tmp_path: Path
) -> None:
    """大模型选了旧 NFO 的冲突 (标题): 普通刮削不改值、不再问大模型、判定行原样 (同一行)."""
    media_id = await _media(repo, tmp_path)
    await _handler(repo, resource_store, OnlineCrawler(), FakeAdjudicator(Choice.NFO)).handle(
        _payload(media_id, reset=False)
    )
    meta = await repo.get_metadata_by_number("ABC-123")
    assert meta is not None and meta.id is not None and meta.title == "中文标题"
    before = await _title_row(repo, meta.id)
    assert before.status is NfoReviewStatus.LLM and before.choice is NfoReviewChoice.NFO
    again = FakeAdjudicator(Choice.ONLINE)

    await _handler(repo, resource_store, OnlineCrawler(), again).handle(_plain())

    after_meta = await repo.get_metadata(meta.id)
    assert (
        after_meta is not None and after_meta.title == "中文标题" and after_meta.field_sources["title"] == "local_nfo"
    )
    assert again.calls == []
    after = await _title_row(repo, meta.id)
    assert after.id == before.id and after.updated_at == before.updated_at


@pytest.mark.asyncio
async def test_plain_scrape_keeps_pending_conflict_value_stable(
    repo: Repository, resource_store: ResourceStore, tmp_path: Path
) -> None:
    """待人工的冲突 (没有大模型): 值暂用旧 NFO 的, 普通刮削不让它变成网上的值; 判定行仍待审、还是同一行."""
    await _first_import(repo, resource_store, tmp_path)
    meta = await repo.get_metadata_by_number("ABC-123")
    assert meta is not None and meta.id is not None
    before = await _title_row(repo, meta.id)
    assert before.status is NfoReviewStatus.PENDING

    for _ in range(2):
        await _handler(repo, resource_store, OnlineCrawler(), None).handle(_plain())
        again = await repo.get_metadata(meta.id)
        assert again is not None and again.title == "中文标题"
        row = await _title_row(repo, meta.id)
        assert row.id == before.id and row.status is NfoReviewStatus.PENDING


@pytest.mark.asyncio
async def test_plain_scrape_does_not_reask_pending_row_the_llm_could_not_decide(
    repo: Repository, resource_store: ResourceStore, tmp_path: Path
) -> None:
    """大模型答了「拿不准」(理由非空) 的待审行: 两边值没变就沿用, 不再问大模型; 理由为空的待审行 (没有大模型 / 请求失败) 会重新裁决."""
    media_id = await _media(repo, tmp_path)
    await _handler(repo, resource_store, OnlineCrawler(), FakeAdjudicator(Choice.UNDECIDED)).handle(
        _payload(media_id, reset=False)
    )
    meta = await repo.get_metadata_by_number("ABC-123")
    assert meta is not None and meta.id is not None
    await repo.replace_nfo_reviews(
        meta.id,
        [
            NfoFieldReview(
                metadata_id=0,
                field=F.TITLE,
                status=NfoReviewStatus.PENDING,
                nfo_value="中文标题",
                online_value="日本語タイトル",
                evidence={"javdb": "日本語タイトル"},
                reason="拿不准",
            )
        ],
    )
    asked = FakeAdjudicator(Choice.ONLINE)

    await _handler(repo, resource_store, OnlineCrawler(), asked).handle(_plain())

    assert asked.calls == []
    after = await repo.get_metadata(meta.id)
    assert after is not None and after.title == "中文标题"


@pytest.mark.asyncio
async def test_plain_scrape_asks_only_about_new_conflicts(
    repo: Repository, resource_store: ResourceStore, tmp_path: Path
) -> None:
    """网上的标题换了写法 (两边的值与存下的判定对不上): 按带文件导入同样的规则问大模型, 新判定替换旧行."""
    media_id = await _media(repo, tmp_path)
    await _handler(repo, resource_store, OnlineCrawler(), FakeAdjudicator(Choice.NFO)).handle(
        _payload(media_id, reset=False)
    )
    asked = FakeAdjudicator(Choice.ONLINE)

    await _handler(repo, resource_store, RenamedCrawler(), asked).handle(_plain())

    meta = await repo.get_metadata_by_number("ABC-123")
    assert meta is not None and meta.id is not None
    assert asked.calls == [[F.TITLE]]
    assert meta.title == "別の日本語タイトル"
    row = await _title_row(repo, meta.id)
    assert row.online_value == "別の日本語タイトル" and row.choice is NfoReviewChoice.ONLINE


@pytest.mark.asyncio
async def test_never_imported_film_scrapes_as_before(
    repo: Repository, resource_store: ResourceStore, tmp_path: Path
) -> None:
    """从没导入过旧 NFO 的片 (库里没有快照): 普通刮削只用网上的结果, 不问大模型, 不写判定行."""
    asked = FakeAdjudicator(Choice.NFO)
    await repo.upsert_metadata("ABC-123", title="旧标题", plot="旧简介")

    await _handler(repo, resource_store, OnlineCrawler(), asked).handle(_plain())

    meta = await repo.get_metadata_by_number("ABC-123")
    assert meta is not None and meta.id is not None
    assert meta.title == "日本語タイトル" and meta.plot is None
    assert asked.calls == [] and (await repo.list_nfo_reviews(metadata_id=meta.id))[1] == 0
    assert "local_nfo" not in meta.raw


@pytest.mark.asyncio
async def test_failed_reimport_falls_back_to_snapshot_and_marks_it_stale(
    repo: Repository, resource_store: ResourceStore, tmp_path: Path
) -> None:
    """旧 NFO 文件找不到 (重导失败): 退回普通刮削, 用库里的快照; 值不被清空, 快照留在库里并标「没找到」."""
    media_id = await _first_import(repo, resource_store, tmp_path)
    (tmp_path / "ABC-123" / "ABC-123.nfo").unlink()

    result = await _handler(repo, resource_store, OnlineCrawler(), None).handle(_payload(media_id, reset=True))

    assert result.result is not None and result.result.cleared_field_reviews == 0
    meta = await repo.get_metadata_by_number("ABC-123")
    assert meta is not None and meta.id is not None
    assert meta.plot == "旧简介" and meta.title == "中文标题"
    assert meta.raw["local_nfo"]["plot"] == "旧简介" and "_stale" in meta.raw["local_nfo"]
    row = await _title_row(repo, meta.id)
    assert row.status is NfoReviewStatus.PENDING


@pytest.mark.asyncio
async def test_plain_scrape_does_not_touch_user_locked_field(
    repo: Repository, resource_store: ResourceStore, tmp_path: Path
) -> None:
    """用户锁着的标题: 普通刮削的快照比对也不改值、不解锁、用户记录还在."""
    await _first_import(repo, resource_store, tmp_path)
    meta = await repo.get_metadata_by_number("ABC-123")
    assert meta is not None and meta.id is not None
    await repo.set_metadata_locks(meta.id, {F.TITLE})

    await _handler(repo, resource_store, RenamedCrawler(), FakeAdjudicator(Choice.ONLINE)).handle(_plain())

    after = await repo.get_metadata(meta.id)
    assert after is not None and after.title == "中文标题"
    assert after.locked_fields == ["title"] and after.user_locked_fields == ["title"]

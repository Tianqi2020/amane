"""特典版经 ScrapeHandler: 找不到商品时片长改写成文件实测 (在旧 NFO 兜底之后), 不进「片长不符」待审; 没有证据的照旧待审."""

from __future__ import annotations

from typing import TYPE_CHECKING

import pytest

from amane.config import HotSettings, NfoImportConfig
from amane.crawlers.models import MediaMetadata
from amane.handlers import ScrapeHandler, ScrapePayload
from amane.handlers.duration_review import check_durations
from amane.parsing import ContentType
from tests.handlers.test_source_identity import Factory

if TYPE_CHECKING:
    from pathlib import Path

    from amane.db.repository import Repository
    from amane.media import ResourceStore

NUMBER = "SDDE-733"
TITLE = "サンプル作品 6種のパビリオン"
MINUTES = 164


def _hot() -> HotSettings:
    hot = HotSettings(nfo_import=NfoImportConfig(auto_on_scrape=False, order_fields=[]))
    hot.scraping.content_routes[ContentType.CENSORED] = ["dmm", "r18dev"]
    return hot


def _standard(**extra: object) -> MediaMetadata:
    base = {"number": NUMBER, "title": TITLE, "release": "2024-08-06", "runtime": 149, "actors": ["甲", "乙"]}
    return MediaMetadata.model_validate({**base, **extra})


async def _scrape(
    repo: Repository,
    store: ResourceStore,
    tmp_path: Path,
    *,
    file_name: str,
    nfo_title: str | None = None,
    r18dev_extra: dict | None = None,
    precheck: bool = False,
):
    folder = tmp_path / NUMBER
    folder.mkdir()
    video = folder / file_name
    video.write_bytes(b"")
    if nfo_title is not None:
        (folder / f"{video.stem}.nfo").write_text(
            f"<movie><num>{NUMBER}</num><title>{nfo_title}</title><runtime>{MINUTES}</runtime></movie>",
            encoding="utf-8",
        )
    meta = await repo.upsert_metadata(number=NUMBER, content_type=ContentType.CENSORED, runtime=149)
    media = await repo.create_media_file(library_id=1, path=str(video), duration=MINUTES * 60, metadata_id=meta.id)
    assert media.id is not None
    if precheck:
        # 之前 (启动 / 改片长设置的批量核对) 按库里旧的标称片长建出的待审.
        await check_durations(repo, HotSettings().video_info)
        assert await repo.get_pending_duration_review_for_file(media.id) is not None
    sites = {"dmm": _standard(), "r18dev": _standard(**(r18dev_extra or {}))}
    handler = ScrapeHandler(
        repo=repo, factory=Factory(sites), resource_store=store, pipeline_config=_hot(), adjudicator=None
    )
    result = await handler.handle(
        ScrapePayload(number=NUMBER, content_type=ContentType.CENSORED, use_cache=set(), media_file_id=media.id)
    )
    return result, media.id


@pytest.mark.asyncio
@pytest.mark.parametrize(
    ("file_name", "nfo_title", "r18dev_extra"),
    [
        pytest.param("SDDE-733-V.mp4", None, None, id="filename-marker"),
        pytest.param(
            "SDDE-733.mp4",
            None,
            {"edition_candidates": [{"kind": "special", "product_id": "1sdde00733v", "runtime": 164}]},
            id="mirror-has-special",
        ),
    ],
)
async def test_unfound_special_edition_takes_the_file_runtime_and_skips_the_duration_review(
    repo: Repository,
    resource_store: ResourceStore,
    tmp_path: Path,
    file_name: str,
    nfo_title: str | None,
    r18dev_extra: dict | None,
) -> None:
    result, media_id = await _scrape(
        repo, resource_store, tmp_path, file_name=file_name, nfo_title=nfo_title, r18dev_extra=r18dev_extra
    )
    assert result.success and result.result is not None
    meta = await repo.get_metadata_by_number(NUMBER)
    assert meta is not None and meta.runtime == MINUTES
    assert meta.field_sources["runtime"] == "file_measured"
    assert await repo.get_pending_duration_review_for_file(media_id) is None


@pytest.mark.asyncio
async def test_longer_file_without_any_evidence_still_goes_to_the_duration_review(
    repo: Repository, resource_store: ResourceStore, tmp_path: Path
) -> None:
    result, media_id = await _scrape(repo, resource_store, tmp_path, file_name="SDDE-733.mp4")
    assert result.success
    meta = await repo.get_metadata_by_number(NUMBER)
    assert meta is not None and meta.runtime == 149
    assert meta.field_sources["runtime"] != "file_measured"
    review = await repo.get_pending_duration_review_for_file(media_id)
    assert review is not None


@pytest.mark.asyncio
async def test_legacy_nfo_special_title_is_not_evidence(
    repo: Repository, resource_store: ResourceStore, tmp_path: Path
) -> None:
    """旧 NFO 标题带特典标记也不免掉「片长不符」待审 (用户 12-19 定: 旧 NFO 不是依据)."""
    result, media_id = await _scrape(
        repo, resource_store, tmp_path, file_name="SDDE-733.mp4", nfo_title="【特典版】サンプル"
    )
    assert result.success
    meta = await repo.get_metadata_by_number(NUMBER)
    assert meta is not None and meta.runtime == 149
    assert meta.field_sources["runtime"] != "file_measured"
    assert await repo.get_pending_duration_review_for_file(media_id) is not None


@pytest.mark.asyncio
async def test_rescrape_clears_the_stale_duration_review_in_one_step(
    repo: Repository, resource_store: ResourceStore, tmp_path: Path
) -> None:
    """片长核对只在刮削写库之后、按最终取值做: 重刮前留下的待审 (旧的普通版标称片长) 在这一轮结束时撤掉, 刮削途中不会另出新的."""
    result, media_id = await _scrape(repo, resource_store, tmp_path, file_name="SDDE-733-V.mp4", precheck=True)
    assert result.success
    assert await repo.get_pending_duration_review_for_file(media_id) is None

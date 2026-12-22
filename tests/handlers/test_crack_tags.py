"""AI 破解片的标签: 由文件名里的模型名给出, 整理改名后重刮不丢, 类别收敛不翻译也不送待审."""

from __future__ import annotations

from typing import TYPE_CHECKING

import pytest

from amane.config import HotSettings, NfoImportConfig
from amane.config.manager import Cloud115CrackModel
from amane.crawlers.models import MediaMetadata
from amane.enums import GenreMappingAction, Language
from amane.handlers import ScrapeHandler, ScrapePayload
from amane.handlers.genre_canon import GenreCanonService
from amane.parsing import ContentType, Mosaic
from tests.handlers.test_source_identity import Factory

if TYPE_CHECKING:
    from pathlib import Path

    from amane.db.repository import Repository
    from amane.media import ResourceStore

NUMBER = "SDDE-733"


async def _scrape(repo: Repository, store: ResourceStore, models: list[str], media_id: int | None) -> list[str]:
    hot = HotSettings(nfo_import=NfoImportConfig(auto_on_scrape=False))
    hot.scraping.content_routes[ContentType.CENSORED] = ["dmm"]
    hot.cloud115.crack_models = [Cloud115CrackModel(name=name) for name in models]
    site = MediaMetadata(number=NUMBER, title="サンプル", release="2024-08-06", tags=["単体作品"])
    handler = ScrapeHandler(
        repo=repo, factory=Factory({"dmm": site}), resource_store=store, pipeline_config=hot, adjudicator=None
    )
    payload = ScrapePayload(number=NUMBER, content_type=ContentType.CENSORED, use_cache=set(), media_file_id=media_id)
    result = await handler.handle(payload)
    assert result.success, result.error
    meta = await repo.get_metadata_by_number(NUMBER)
    assert meta is not None
    return [tag for tag in meta.tags if tag in ("AI破解", *models)]


@pytest.mark.asyncio
@pytest.mark.parametrize(
    ("path", "tags", "mosaic"),
    [
        ("SDDE-733-L2DX-4K.mp4", ["AI破解", "L2DX"], Mosaic.CRACKED),
        ("AI破解 模型乙/SDDE-733/SDDE-733.mp4", ["AI破解", "模型乙"], Mosaic.CRACKED),
        # 看不出模型的、普通的、只是名字里有这几个字母的.
        ("SDDE-733-U.mp4", [], Mosaic.CRACKED),
        ("SDDE-733.mp4", [], None),
        ("XL2DXS/SDDE-733.mp4", [], None),
    ],
)
async def test_tags_come_from_the_file_path(
    repo: Repository,
    resource_store: ResourceStore,
    tmp_path: Path,
    path: str,
    tags: list[str],
    mosaic: Mosaic | None,
) -> None:
    video = tmp_path / path
    video.parent.mkdir(parents=True, exist_ok=True)
    video.write_bytes(b"")
    media = await repo.create_media_file(library_id=1, path=str(video), mosaic=Mosaic.CRACKED if "-U" in path else None)
    assert media.id is not None
    assert await _scrape(repo, resource_store, ["L2DX", "模型乙"], media.id) == tags
    stored = await repo.get_media_file(media.id)
    assert stored is not None and stored.mosaic is mosaic


@pytest.mark.asyncio
async def test_model_tag_survives_renaming_and_goes_with_the_file(
    repo: Repository, resource_store: ResourceStore, tmp_path: Path
) -> None:
    video = tmp_path / "SDDE-733-L2DX.mp4"
    video.write_bytes(b"")
    media = await repo.create_media_file(library_id=1, path=str(video))
    assert media.id is not None
    await _scrape(repo, resource_store, ["L2DX"], media.id)
    # 整理按模板改名后, 按条目重刮.
    renamed = video.rename(tmp_path / "SDDE-733.mp4")
    await repo.update_media_file(media.id, path=str(renamed))
    assert await _scrape(repo, resource_store, ["L2DX"], None) == ["AI破解", "L2DX"]

    # 全库类别收敛: 两个都是固定类别, 不进待审.
    service = GenreCanonService(repo, Language.ZH_CN, [])
    outcome = await service.canonicalize(["AI破解", "L2DX"], NUMBER)
    assert outcome.tags == ["AI破解", "L2DX"] and not outcome.failed
    assert await repo.list_genre_mappings(actions=[GenreMappingAction.REVIEW]) == []

    await repo.update_media_file(media.id, mosaic=None)
    assert await _scrape(repo, resource_store, ["L2DX"], None) == []

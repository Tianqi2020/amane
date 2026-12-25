"""(fork) 图片最终没下到 (来源本来给了地址): 任务记「完成但有问题」并给只重做图片的办法; 网络类原因自动重试."""

from __future__ import annotations

from pathlib import Path
from typing import TYPE_CHECKING, Any

import pytest

from amane import task_issues
from amane.config import HotSettings, NfoImportConfig, ScrapingConfig
from amane.enums import DownloadableResource
from amane.handlers import ScrapeHandler, ScrapePayload
from amane.handlers.models import ScrapePart
from amane.parsing import ContentType
from tests.aggregate.test_engine import MockCrawler
from tests.handlers.test_scrape_cover import _Factory, _film
from tests.media.test_archive_still import noise_png, web_of

if TYPE_CHECKING:
    from amane.db.repository import Repository
    from amane.media import ResourceStore

NUMBER = "TST-123"
COVER = "https://img.example.test/cover.jpg"
POSTER = "https://img.example.test/poster.jpg"
STILLS = ["https://img.example.test/still-1.jpg", "https://img.example.test/still-2.jpg"]


class _Web:
    """``status`` 里的地址下载失败并回报状态码 (``None`` = 连不上), 其余下到一张图."""

    exit_router = None

    def __init__(self, status: dict[str, int | None]) -> None:
        self.status = status

    async def download(self, url: str, dest: Path, *, status_out: list[int] | None = None, **_kw: Any) -> bool:
        if url in self.status:
            code = self.status[url]
            if code is not None and status_out is not None:
                status_out.append(code)
            return False
        dest.parent.mkdir(parents=True, exist_ok=True)
        dest.write_bytes(noise_png(800, 535))
        return True

    async def head(self, url: str, **_kw: Any) -> Any:
        return None


async def _run(repo: Repository, store: ResourceStore, web: _Web, **film: Any) -> Any:
    hot = HotSettings(
        nfo_import=NfoImportConfig(auto_on_scrape=False),
        scraping=ScrapingConfig(
            download_resources=[
                DownloadableResource.thumb,
                DownloadableResource.poster,
                DownloadableResource.extrafanart,
            ],
            content_routes={ContentType.CENSORED: ["dmm"]},
            rescue_routes={ContentType.CENSORED: []},
            extrafanart_archive_fallback=False,
            crop_poster=False,
        ),
    )
    factory = _Factory({"dmm": MockCrawler(_film(**film))})
    handler = ScrapeHandler(
        repo=repo, factory=factory, resource_store=store, pipeline_config=hot, adjudicator=None, web_client=web_of(web)  # type: ignore[arg-type]
    )  # fmt: skip
    payload = ScrapePayload.model_validate(
        {"number": NUMBER, "content_type": ContentType.CENSORED, "media_file_id": None, "use_cache": set()}
    )
    return await task_issues.run_collecting(handler, payload)


def _missing(outcome: Any) -> dict[str, dict[str, str]]:
    return {w.params["kind"]: w.params for w in outcome.warnings if w.code == "image_missing"}


@pytest.mark.parametrize(
    ("status", "cause", "auto"),
    [(500, "http", True), (429, "http", True), (None, "network", True), (404, "gone", False), (403, "http", False)],
)
@pytest.mark.asyncio
async def test_cover_missing_warns_with_site_and_cause(
    repo: Repository, resource_store: ResourceStore, status: int | None, cause: str, auto: bool
) -> None:
    outcome = await _run(repo, resource_store, _Web({COVER: status}), thumb_urls=[COVER])

    assert outcome.success
    found = _missing(outcome)
    assert set(found) == {"cover"}
    assert found["cover"]["site"] == "dmm" and found["cover"]["cause"] == cause
    warning = next(w for w in outcome.warnings if w.code == "image_missing")
    assert warning.subject == NUMBER and "dmm" in warning.reason
    plan = outcome.retry
    assert plan is not None and plan.network is auto
    assert plan.payload is not None
    again = ScrapePayload.model_validate(plan.payload)
    assert again.parts == {ScrapePart.images} and again.no_organize and again.media_file_id is None


@pytest.mark.asyncio
async def test_poster_and_stills_missing_warn(repo: Repository, resource_store: ResourceStore) -> None:
    outcome = await _run(
        repo,
        resource_store,
        _Web({POSTER: 503, STILLS[1]: 500}),
        thumb_urls=[COVER],
        poster_urls=[POSTER],
        extrafanart=STILLS,
    )

    found = _missing(outcome)
    assert set(found) == {"poster", "stills"}
    assert found["stills"]["count"] == "1"


@pytest.mark.asyncio
async def test_nothing_offered_or_all_downloaded_is_quiet(repo: Repository, resource_store: ResourceStore) -> None:
    outcome = await _run(repo, resource_store, _Web({}), thumb_urls=[COVER], extrafanart=STILLS)
    assert _missing(outcome) == {} and outcome.retry is None

    outcome = await _run(repo, resource_store, _Web({}), thumb_urls=[], poster_urls=[])
    assert _missing(outcome) == {}

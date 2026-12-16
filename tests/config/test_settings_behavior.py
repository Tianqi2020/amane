"""设置字段的行为测试: 同一输入下, 设置取 v1 与 v2 得到不同结果.

登记见 ``settings_coverage.py``; 其它字段的行为测试分布在各自模块. 本文件只放登记表里没有现成用例可挂的字段.
"""

from __future__ import annotations

import asyncio
from collections.abc import Iterable, Sequence
from datetime import UTC, datetime, timedelta
from typing import TYPE_CHECKING, Any, cast

import pytest
from PIL import Image

from amane.aggregate.rating import compute_rating
from amane.app.runtime import build_network_stack
from amane.config import HotSettings, NfoImportConfig, RatingConfig, ScrapingConfig, SiteConfig
from amane.crawlers.models import MediaMetadata
from amane.db.models import MediaFileStatus, NfoReviewStatus, RoutineType, TaskType
from amane.enums import Language, MetadataField
from amane.handlers import OrganizeHandler, OrganizePayload, ScrapeHandler, ScrapePayload
from amane.llm.adjudicator import Choice
from amane.media import materialize_images
from amane.net.errors import RequestError
from amane.net.http import RateLimiters
from amane.parsing import ContentType
from amane.scheduler.cron import CronScheduler
from tests.handlers import test_legacy_nfo_import as legacy
from tests.helpers import stub_web_session
from tests.media.test_pipeline import FakeClient
from tests.net.test_http import _no_sleep, _StubResponse, _StubSession

# 这里测的是各设置对刮削的影响, 不是按需抓取: javdb / javlibrary 照常当主来源请求.
pytestmark = pytest.mark.usefixtures("javdb_always_requested")

if TYPE_CHECKING:
    from pathlib import Path

    from amane.db.repository import Repository
    from amane.media import ResourceStore
    from amane.net.http import WebClient


@pytest.mark.asyncio
async def test_crop_poster_decides_whether_scrape_crops_poster(resource_store: ResourceStore, tmp_path: Path) -> None:
    """scraping.crop_poster: 只有封面时, 开则从封面裁出 poster, 关则不产生 poster."""
    produced: dict[bool, int] = {}
    for crop in (True, False):
        client = FakeClient({"https://s/t.jpg": (800, 538)})
        out = await materialize_images(
            [],
            ["https://s/t.jpg"],
            [],
            resource_store,
            cast("WebClient", client),
            HotSettings(scraping=ScrapingConfig(crop_poster=crop)),
            tmp_path / str(crop),
            content_type=ContentType.CENSORED,
        )
        produced[crop] = len(out.poster_urls)
    assert produced == {True: 1, False: 0}


class _CountingTranslator:
    def __init__(self) -> None:
        self.calls: list[MetadataField] = []

    async def translate(
        self, text: str, target: Language, field: MetadataField, *, use_cache: bool = True, glossary: Sequence[str] = ()
    ) -> str:
        self.calls.append(field)
        return f"[{target}]{text}"


class _OneSiteFactory:
    """只回一个站点, 其 fetch 返回固定标题."""

    class _Crawler:
        async def fetch(self, query: object, options: object = None) -> MediaMetadata:
            return MediaMetadata.model_validate({"number": "MIDV-123", "title": "Mock Title", "studio": "S"})

    async def get_crawlers(self, names: Iterable[str]) -> dict[str, object]:
        return {"javdb": self._Crawler()}


@pytest.mark.asyncio
async def test_translate_fields_selects_translated_fields(repo: Repository, resource_store: ResourceStore) -> None:
    """llm.translate_fields: 含 title 时标题被译并调用翻译器; 为空时标题保持原文且翻译器不被调用."""
    seen: dict[str, tuple[str | None, list[MetadataField]]] = {}
    for label, fields in (("title", [MetadataField.TITLE]), ("none", [])):
        config = HotSettings()
        config.scraping.field_language = {MetadataField.TITLE: Language.ZH_CN}
        config.llm.translate_fields = fields
        translator = _CountingTranslator()
        handler = ScrapeHandler(
            repo=repo,
            factory=_OneSiteFactory(),  # type: ignore[arg-type]
            resource_store=resource_store,
            pipeline_config=config,
            translator=translator,  # type: ignore[arg-type]
        )
        media = await repo.create_media_file(library_id=1, path=f"/media/{label}/MIDV-123.mp4")
        result = await handler.handle(
            ScrapePayload(media_file_id=media.id, number="MIDV-123", content_type=ContentType.CENSORED)
        )
        assert result.success is True
        metadata = await repo.get_metadata_by_number("MIDV-123")
        assert metadata is not None
        seen[label] = (metadata.title, translator.calls)
        # 下一轮要看到未翻译的原文, 先清掉上一轮写入的标题.
        await repo.delete_metadata(metadata.id)  # type: ignore[arg-type]
    assert seen == {
        "title": ("[zh_cn]Mock Title", [MetadataField.TITLE]),
        "none": ("Mock Title", []),
    }


@pytest.mark.asyncio
@pytest.mark.parametrize(
    ("min_confidence", "status"),
    [(0.5, NfoReviewStatus.LLM), (0.99, NfoReviewStatus.PENDING)],
)
async def test_nfo_import_min_confidence_gates_llm_ruling(
    repo: Repository,
    resource_store: ResourceStore,
    tmp_path: Path,
    min_confidence: float,
    status: NfoReviewStatus,
) -> None:
    """nfo_import.min_confidence: 大模型把握 0.95 的裁决, 门槛 0.5 时采纳, 门槛 0.99 时转人工待审."""
    adjudicator = legacy.FakeAdjudicator(Choice.NFO)
    handler = ScrapeHandler(
        repo=repo,
        factory=legacy.Factory(legacy.OnlineCrawler()),  # type: ignore[arg-type]
        resource_store=resource_store,
        pipeline_config=HotSettings(nfo_import=NfoImportConfig(min_confidence=min_confidence, order_fields=[])),
        adjudicator=adjudicator,  # type: ignore[arg-type]
    )
    media_id = await legacy._media(repo, tmp_path)

    result = await handler.handle(legacy._payload(media_id))

    assert result.success is True
    rows, _ = await repo.list_nfo_reviews()
    assert [r.review.status for r in rows] == [status]


@pytest.mark.asyncio
async def test_network_timeout_reaches_requests(monkeypatch: pytest.MonkeyPatch) -> None:
    """network.timeout: 经网络栈构造的客户端, 请求超时取该值; 调用方单次指定的超时优先."""
    sent: dict[float, tuple[float, float]] = {}
    for configured in (7.0, 45.0):
        hot = HotSettings()
        hot.network.timeout = configured
        client = build_network_stack(hot).web_client
        session = _StubSession(_StubResponse())
        stub_web_session(monkeypatch, client, session)
        await client.request("GET", "https://example.com/a")
        await client.request("GET", "https://example.com/b", timeout=3.0)
        sent[configured] = (session.calls[0]["timeout"], session.calls[1]["timeout"])
    assert sent == {7.0: (7.0, 3.0), 45.0: (45.0, 3.0)}


@pytest.mark.asyncio
async def test_network_max_retries_sets_attempt_count(monkeypatch: pytest.MonkeyPatch) -> None:
    """network.max_retries: 持续 503 时, 经网络栈构造的客户端共发出 1 + 该值 次请求."""
    monkeypatch.setattr(asyncio, "sleep", _no_sleep)
    calls: dict[int, int] = {}
    for retries in (0, 3):
        hot = HotSettings()
        hot.network.max_retries = retries
        client = build_network_stack(hot).web_client
        session = _StubSession(_StubResponse(status=503))
        stub_web_session(monkeypatch, client, session)
        with pytest.raises(RequestError):
            await client.request("GET", "https://example.com/x")
        calls[retries] = len(session.calls)
    assert calls == {0: 1, 3: 4}


@pytest.mark.asyncio
async def test_network_host_gate_actor_first_orders_gate_queue() -> None:
    """network.host_gate_actor_first: 开 = 主机门里演员刮削的请求先于先到的影片请求; 关 = 先来后到."""
    from amane.crawlers import host_gate
    from amane.crawlers.http import HttpClient
    from amane.crawlers.priority_lock import actor_request

    orders: dict[bool, list[str]] = {}
    for enabled in (True, False):
        hot = HotSettings()
        hot.network.host_gate_actor_first = enabled
        client = HttpClient(web=build_network_stack(hot).web_client)
        order: list[str] = []
        release = asyncio.Event()

        async def hold(release: asyncio.Event = release) -> None:
            await release.wait()

        async def queued(kind: str, order: list[str] = order, client: HttpClient = client) -> None:
            token = actor_request.set(kind == "actor")
            try:
                await host_gate.paced(client, "gate.example", 0.0, lambda: _record(order, kind))
            finally:
                actor_request.reset(token)

        first = asyncio.create_task(host_gate.paced(client, "gate.example", 0.0, hold))
        await asyncio.sleep(0.01)
        film = asyncio.create_task(queued("film"))
        await asyncio.sleep(0.01)
        actor = asyncio.create_task(queued("actor"))
        await asyncio.sleep(0.01)
        release.set()
        await asyncio.gather(first, film, actor)
        orders[enabled] = order
    assert orders == {True: ["actor", "film"], False: ["film", "actor"]}


async def _record(order: list[str], kind: str) -> None:
    order.append(kind)


async def _organize_once(
    repo: Repository, store: ResourceStore, root: Path, number: str, **library: Any
) -> tuple[Path, set[str]]:
    """在 root 下建库并整理一部影片, 返回源文件路径与整理后库内全部文件的相对路径."""
    root.mkdir()
    src = root / "incoming" / f"{number}.mp4"
    src.parent.mkdir()
    src.write_bytes(b"video")
    lib = await repo.create_library(name=root.name, path=str(root), copy_resources=[], **library)
    assert lib.id is not None
    meta = await repo.upsert_metadata(number=number, studio="Studio")
    await repo.create_media_file(
        lib.id, path=str(src), number=number, status=MediaFileStatus.SCRAPED, metadata_id=meta.id
    )
    handler = OrganizeHandler(repo, HotSettings(), store)
    payload = OrganizePayload(library_id=lib.id, path=str(root / "incoming"))
    await payload.resolve(repo)
    result = await handler.handle(payload)
    assert result.success is True and result.result is not None and result.result.failed == 0
    return src, {p.relative_to(root).as_posix() for p in root.rglob("*") if p.is_file()}


@pytest.mark.asyncio
async def test_library_video_template_decides_target_path(
    repo: Repository, resource_store: ResourceStore, tmp_path: Path
) -> None:
    """library.video_template: 同一影片按不同模板落到不同路径."""
    _, flat = await _organize_once(
        repo, resource_store, tmp_path / "a", "NSFS-039", write_nfo=False, video_template="{number}.{ext}"
    )
    _, nested = await _organize_once(
        repo,
        resource_store,
        tmp_path / "b",
        "NSFS-040",
        write_nfo=False,
        video_template="{studio}/{number}/{number}.{ext}",
    )
    assert flat == {"NSFS-039.mp4"}
    assert nested == {"Studio/NSFS-040/NSFS-040.mp4"}


@pytest.mark.asyncio
async def test_library_write_nfo_decides_nfo_output(
    repo: Repository, resource_store: ResourceStore, tmp_path: Path
) -> None:
    """library.write_nfo: 开则整理后与视频同目录写出 .nfo, 关则只有视频."""
    template = "{number}/{number}.{ext}"
    _, with_nfo = await _organize_once(
        repo, resource_store, tmp_path / "on", "NSFS-041", write_nfo=True, video_template=template
    )
    _, without_nfo = await _organize_once(
        repo, resource_store, tmp_path / "off", "NSFS-042", write_nfo=False, video_template=template
    )
    assert with_nfo == {"NSFS-041/NSFS-041.mp4", "NSFS-041/NSFS-041.nfo"}
    assert without_nfo == {"NSFS-042/NSFS-042.mp4"}


@pytest.mark.asyncio
async def test_poster_ratio_sets_cropped_width(resource_store: ResourceStore, tmp_path: Path) -> None:
    """scraping.poster_ratio: 从封面裁出的 poster 宽度为封面高度乘该比例."""
    widths: dict[float, int] = {}
    for ratio in (0.5, 0.7):
        client = FakeClient({"https://s/t.jpg": (800, 538)})
        out = await materialize_images(
            [],
            ["https://s/t.jpg"],
            [],
            resource_store,
            cast("WebClient", client),
            HotSettings(scraping=ScrapingConfig(poster_ratio=ratio)),
            tmp_path / str(ratio),
            content_type=ContentType.CENSORED,
        )
        got = await resource_store.get_by_url_hash(out.poster_urls[0].rsplit("/", 1)[-1])
        assert got is not None
        with Image.open(got[1]) as poster:
            widths[ratio] = poster.size[0]
    assert widths == {0.5: int(538 * 0.5), 0.7: int(538 * 0.7)}


@pytest.mark.asyncio
async def test_poster_crop_skip_ratio_decides_whether_candidate_is_used(
    resource_store: ResourceStore, tmp_path: Path
) -> None:
    """scraping.poster_crop_skip_ratio: 候选高度占封面 0.57 时, 门槛 0.5 直接采用候选, 门槛 0.9 改为裁切封面."""
    sizes = {"https://s/t.jpg": (1000, 706), "https://s/p.jpg": (300, 400)}
    urls: dict[float, list[str]] = {}
    for skip in (0.5, 0.9):
        out = await materialize_images(
            ["https://s/p.jpg"],
            ["https://s/t.jpg"],
            [],
            resource_store,
            cast("WebClient", FakeClient(sizes)),
            HotSettings(scraping=ScrapingConfig(field_priority={}, poster_crop_skip_ratio=skip)),
            tmp_path / str(skip),
            content_type=ContentType.CENSORED,
        )
        urls[skip] = out.poster_urls
    assert urls[0.5] == ["https://s/p.jpg"]
    assert len(urls[0.9]) == 1 and urls[0.9][0] != "https://s/p.jpg"


def test_site_rate_limit_sets_limiter_period() -> None:
    """scraping.site_config.*.rate_limit: 站点域名的限速取该站点的值, 未设置时取站点默认."""
    site_urls = {"javdb": ["https://javdb.example"]}
    fast = RateLimiters.from_config({}, {"javdb": SiteConfig(rate_limit=10.0)}, site_urls, default_rate=5)
    slow = RateLimiters.from_config({}, {"javdb": SiteConfig(rate_limit=0.5)}, site_urls, default_rate=5)
    assert fast.get("javdb.example").time_period == pytest.approx(1 / 10.0)
    assert slow.get("javdb.example").time_period == pytest.approx(1 / 0.5)


def test_rating_prior_mean_shrinks_toward_prior() -> None:
    """rating.prior_mean: 样本很少时综合评分向先验均值收缩, 先验取 9 比取 5 得分更高."""
    low = compute_rating({"a": 7.0}, {"a": 5}, RatingConfig(prior_mean=5.0), locked=False)
    high = compute_rating({"a": 7.0}, {"a": 5}, RatingConfig(prior_mean=9.0), locked=False)
    assert low is not None and high is not None and low < 7.0 < high


@pytest.mark.asyncio
async def test_network_proxy_reaches_requests(monkeypatch: pytest.MonkeyPatch) -> None:
    """network.proxy: 经网络栈构造的客户端, 请求使用该代理; 调用方指定直连时不使用."""
    sent: dict[str | None, tuple[str | None, str | None]] = {}
    for proxy in (None, "socks5://127.0.0.1:1080"):
        hot = HotSettings()
        hot.network.proxy = proxy
        client = build_network_stack(hot).web_client
        session = _StubSession(_StubResponse())
        stub_web_session(monkeypatch, client, session)
        await client.request("GET", "https://example.com/a")
        await client.request("GET", "https://example.com/b", use_proxy=False)
        sent[proxy] = (session.calls[0]["proxy"], session.calls[1]["proxy"])
    assert sent == {None: (None, None), "socks5://127.0.0.1:1080": ("socks5://127.0.0.1:1080", None)}


@pytest.mark.asyncio
@pytest.mark.parametrize(
    ("routine", "task_type", "payload", "expected"),
    [
        (RoutineType.CLEANUP, TaskType.CLEANUP, {"remove_missing_files": False}, {"remove_missing_files": False}),
        (RoutineType.CLEANUP, TaskType.CLEANUP, {"remove_missing_files": True}, {"remove_missing_files": True}),
        (RoutineType.UPSCALE, TaskType.UPSCALE, {"limit": 7}, {"limit": 7}),
        (RoutineType.UPSCALE, TaskType.UPSCALE, {"limit": 90}, {"limit": 90}),
        (RoutineType.R18_IMPORT, TaskType.R18_IMPORT, {"force": True}, {"force": True}),
        (RoutineType.R18_IMPORT, TaskType.R18_IMPORT, {"force": False}, {"force": False}),
        (RoutineType.RESCRAPE, TaskType.RESCRAPE, {"limit": 11}, {"limit": 11}),
        (RoutineType.POSTER_UPSCALE, TaskType.POSTER_UPSCALE, {"library_id": 3}, {"library_id": 3}),
        (RoutineType.POSTER_UPSCALE, TaskType.POSTER_UPSCALE, {"library_id": 5}, {"library_id": 5}),
        (RoutineType.RESCRAPE, TaskType.RESCRAPE, {"limit": 55}, {"limit": 55}),
    ],
)
async def test_schedule_payload_reaches_enqueued_task(
    repo: Repository, routine: RoutineType, task_type: TaskType, payload: dict[str, Any], expected: dict[str, Any]
) -> None:
    """定时任务的参数: 到期触发时按各类型载荷转换, 不同参数得到不同任务载荷."""
    await repo.create_schedule(
        cron="0 3 * * *",
        task_type=routine,
        payload={"type": routine.value, **payload},
        next_run=datetime.now(UTC) - timedelta(minutes=1),
    )

    await CronScheduler(repo)._tick()

    [task] = await repo.list_tasks(task_types=[task_type])
    assert {key: task.payload[key] for key in expected} == expected

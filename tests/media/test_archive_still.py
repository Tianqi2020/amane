"""下架片剧照存档兜底 (``media/archive_still``): DMM 剧照全是占位图时取 Wayback 里的原图副本.

假网络回放. ``fixtures/archive_still/`` 里是 2026-12-15 直连现取的真实应答 (``curl``, 间隔 > 4 秒, 未改动):
``https://web.archive.org/cdx/search/cdx?url=<DMM 剧照原址>&output=json&filter=statuscode:200&fl=timestamp,statuscode&limit=-1``
的 ``cdx_last200_rbk00012_jp1.json`` (有 200 快照) 与 ``cdx_none.json`` (没有, ``[]``); 同一地址不带过滤的 ``cdx_all_rbk00012_jp1.json``
(最近一份是 2026-01 的 302, 更早有 200); ``https://archive.org/wayback/available?url=...&timestamp=20240601`` 的
``available_error_timeout.json`` (接口超时, 回 ``archived_snapshots: {}`` 加 ``error``, 与「没有」同形); 以及旧版用的
``available_rbk00012_jp1.json`` / ``available_none.json``.
图片字节是测试里用 PIL 现生成的 (审计用过的真图含成人内容, 不留); 其余请求 (DMM 占位图重定向、404、快照下载) 由 ``FakeWeb`` 模拟.
"""

import asyncio
import json
import os
from collections.abc import AsyncGenerator
from io import BytesIO
from pathlib import Path
from typing import Any, ClassVar, cast
from urllib.parse import parse_qs, urlsplit

import pytest
import pytest_asyncio
from PIL import Image

from amane.config import HotSettings, ScrapingConfig
from amane.crawlers import archive
from amane.crawlers.http import HttpClient
from amane.crawlers.sites.official import MANUFACTURER_DOMAINS
from amane.enums import DownloadableResource
from amane.media import ResourceStore, materialize_images
from amane.media import archive_still as ast
from amane.media.placeholders import SizePolicy
from amane.media.stills_round import ExtrafanartReport
from amane.net.errors import FailureKind, FailureReason, RequestError, RequestFailure, SourceError
from amane.net.http import WebClient
from amane.parsing import ContentType
from amane.sources import SOURCES_DB_NAME, RawPageStore, SourcesStore
from amane.sources import resource_context as rc
from amane.sources import runtime as sources_runtime

FIXTURES = Path(__file__).parent / "fixtures" / "archive_still"
HAS_SNAPSHOT: list[Any] = json.loads((FIXTURES / "cdx_last200_rbk00012_jp1.json").read_text(encoding="utf-8"))
NO_SNAPSHOT: list[Any] = json.loads((FIXTURES / "cdx_none.json").read_text(encoding="utf-8"))
TIMESTAMP = HAS_SNAPSHOT[1][0]

PLACEHOLDER = "https://pics.dmm.com/mono/movie/n/now_printing/now_printing.jpg"


def pics(cid: str, n: int) -> str:
    return f"https://pics.dmm.co.jp/digital/video/{cid}/{cid}jp-{n}.jpg"


def aws(cid: str, n: int) -> str:
    return f"https://awsimgsrc.dmm.co.jp/pics_dig/digital/video/{cid}/{cid}jp-{n}.jpg"


def noise_png(width: int = 800, height: int = 450) -> bytes:
    """不可压缩的随机灰度 PNG: 字节数够大, 不被「疑似占位」的大小下限拦下."""
    buf = BytesIO()
    Image.frombytes("L", (width, height), os.urandom(width * height)).save(buf, "PNG")
    return buf.getvalue()


class FakeWeb:
    """伪 WebClient: DMM 剧照按 ``dmm`` 模式回应, 存档的可用性查询与快照下载按预设回应, 记录每个请求."""

    exit_router = None  # 没有代理池: 存档门走旧路径

    def __init__(
        self,
        *,
        dmm: str = "placeholder",
        snapshots: set[str] | None = None,
        image: bytes | None = None,
        raw_status: list[int] | None = None,
        retry_after: list[float] | None = None,
    ) -> None:
        self.dmm = dmm  # placeholder (302 到占位图) / gone (404) / timeout (无状态码失败)
        self.snapshots = snapshots  # 有快照的原址; None = 全有
        self.image = image if image is not None else noise_png()
        self.raw_status = raw_status or []  # 快照下载依次遇到的失败状态码 (之后成功)
        self.queries: list[str] = []
        self.dmm_requests: list[str] = []
        self.raw_requests: list[str] = []
        self.retry_after = retry_after or []  # 与 raw_status 同序: 429 应答带的 Retry-After
        self.raw_fail_fast: list[frozenset[int] | None] = []  # 每次快照下载收到的 fail_fast_statuses

    async def get_json(self, url: str, **_kwargs: object) -> Any:
        assert url.startswith("https://web.archive.org/cdx/search/cdx?url=")
        query = parse_qs(urlsplit(url).query)
        assert query["filter"] == ["statuscode:200"] and query["limit"] == ["-1"]  # 服务端按 200 过滤, 取最后一条
        original = query["url"][0]
        self.queries.append(original)
        if self.snapshots is not None and original not in self.snapshots:
            return NO_SNAPSHOT
        return json.loads(json.dumps(HAS_SNAPSHOT))

    async def head_info(self, url: str, **_kwargs: object) -> None:
        return None

    async def download(
        self,
        url: str,
        dest: Path,
        *,
        status_out: list[int] | None = None,
        reject_final_url: Any = None,
        fail_fast_statuses: frozenset[int] | None = None,
        retry_after_out: list[float] | None = None,
        **_kwargs: object,
    ) -> bool:
        if url.startswith("https://web.archive.org/"):
            self.raw_requests.append(url)
            self.raw_fail_fast.append(fail_fast_statuses)
            if self.raw_status:
                status = self.raw_status.pop(0)
                if status_out is not None:
                    status_out.append(status)
                if status == 429 and retry_after_out is not None and self.retry_after:
                    retry_after_out.append(self.retry_after.pop(0))
                return False
            dest.parent.mkdir(parents=True, exist_ok=True)
            dest.write_bytes(self.image)
            return True
        self.dmm_requests.append(url)
        if self.dmm == "placeholder":
            assert reject_final_url is not None and reject_final_url(PLACEHOLDER)
            return False
        if self.dmm == "gone" and status_out is not None:
            status_out.append(404)
        return False


@pytest.fixture(autouse=True)
def _fast_archive(monkeypatch: pytest.MonkeyPatch) -> list[float]:
    """去掉存档最小间隔; 门内的等待只记录、不真睡."""
    monkeypatch.setattr(archive, "ARCHIVE_MIN_INTERVAL", 0.0)
    slept: list[float] = []

    async def fake_sleep(seconds: float) -> None:
        slept.append(seconds)

    monkeypatch.setattr(archive, "_sleep", fake_sleep)
    return slept


def web_of(fake: FakeWeb) -> WebClient:
    return cast("WebClient", fake)


async def run(store: ResourceStore, fake: FakeWeb, urls: dict[str, list[str]]) -> list[Path]:
    return await store.acquire_extrafanart(
        urls, list(urls), web_of(fake), size_policy=SizePolicy(), archive_fallback=True
    )


class TestCandidates:
    def test_aws_and_pics_are_the_same_original(self) -> None:
        got = ast.archive_candidates({"dmm": [aws("abc00123", 1), pics("abc00123", 1), pics("abc00123", 2)]})
        assert got == [pics("abc00123", 1), pics("abc00123", 2)]

    def test_aws_mono_gets_category_back(self) -> None:
        url = "https://awsimgsrc.dmm.co.jp/pics_dig/mono/movie/5533id00001/5533id00001jp-3.jpg"
        assert ast.archive_original_url(url) == (
            "https://pics.dmm.co.jp/mono/movie/adult/5533id00001/5533id00001jp-3.jpg"
        )

    def test_pics_with_query_is_stripped(self) -> None:
        assert ast.archive_original_url(pics("abc00123", 4) + "?w=800") == pics("abc00123", 4)

    @pytest.mark.parametrize(
        "url",
        [
            "https://pics.dmm.co.jp/digital/video/abc00123/abc00123-1.jpg",  # 小样图
            "https://c0.jdbstatic.com/samples/ab/abcd_l_1.jpg",  # 非 DMM
            "https://pics.dmm.co.jp.example.com/digital/video/abc00123/abc00123jp-1.jpg",  # 只是开头像 DMM
            "https://pics.dmm.com/digital/video/abc00123/abc00123jp-1.jpg",  # 存档里没有这个主机的副本
        ],
    )
    def test_not_a_dmm_still(self, url: str) -> None:
        assert ast.archive_original_url(url) is None

    @pytest.mark.parametrize(("limit", "expected"), [(None, 40), (ast.ARCHIVE_STILL_MAX, 40), (3, 3), (0, 0)])
    def test_limit(self, limit: int | None, expected: int) -> None:
        urls = {"dmm": [pics("abc00123", n) for n in range(1, 41)]}
        assert len(ast.archive_candidates(urls, limit=limit)) == expected

    @pytest.mark.parametrize(("candidates", "slices"), [(0, 1), (1, 1), (10, 1), (11, 2), (20, 2), (40, 4)])
    def test_budget_grows_with_the_number_of_stills(self, candidates: int, slices: int) -> None:
        assert ast.budget_for(candidates) == ast.ARCHIVE_STILL_BUDGET * slices

    def test_key_is_stable_and_not_fetchable_form(self) -> None:
        key = ast.archive_key(pics("abc00123", 1))
        assert key == f"https://web.archive.org/web/id_/{pics('abc00123', 1)}"
        assert ast.archive_refs([pics("abc00123", 1), "https://x/y.jpg"]) == [key]


def maker(cid: str, n: int) -> str:
    return f"https://moodyz.com/contents/works/{cid}/{cid}jp-{n:02d}.jpg"


class TestMakerSiteStills:
    """(fork, Q46) 片商官网的剧照下架后也取网页存档副本; DMM 的先试, DMM 一张都没有才轮到官网的."""

    def test_candidates_put_maker_stills_after_dmm(self) -> None:
        urls = {"official": [maker("midd982", 1)], "dmm": [pics("midd982", 1)]}
        assert ast.archive_candidates(urls) == [pics("midd982", 1), maker("midd982", 1)]
        assert ast.archive_refs([maker("midd982", 1)]) == [ast.archive_key(maker("midd982", 1))]

    @pytest.mark.parametrize(
        "url",
        [
            "https://moodyz.com.example.com/a/midd982jp-01.jpg",
            "https://moodyz.com/works/detail/midd982",  # 不是图
        ],
    )
    def test_not_a_maker_still(self, url: str) -> None:
        assert ast.archive_original_url(url) is None

    def test_hosts_are_the_official_sites(self) -> None:
        from amane.utils.maker_images import MAKER_DOMAINS

        assert {d.removeprefix("www.") for d in MANUFACTURER_DOMAINS.values()} == set(MAKER_DOMAINS)

    @pytest.mark.asyncio
    async def test_maker_stills_are_tried_after_dmm_misses(self, resource_store: ResourceStore) -> None:
        stills = [maker("midd982", n) for n in (1, 2)]
        fake = FakeWeb(snapshots=set(stills), dmm="gone")
        urls = {"official": stills, "dmm": [pics("midd982", n) for n in range(1, 7)]}

        paths = await run(resource_store, fake, urls)

        assert len(paths) == 2
        assert len(fake.queries) == ast.ARCHIVE_STILL_MAX_MISSES + 2

    @pytest.mark.asyncio
    async def test_maker_stills_are_left_alone_when_dmm_is_archived(self, resource_store: ResourceStore) -> None:
        fake = FakeWeb()
        urls = {"official": [maker("rbk00012", 1)], "dmm": [pics("rbk00012", 1)]}

        paths = await run(resource_store, fake, urls)

        assert len(paths) == 1
        assert len(fake.queries) == 1


class TestFallback:
    @pytest.mark.asyncio
    async def test_placeholder_dmm_falls_back_to_archive(self, resource_store: ResourceStore) -> None:
        fake = FakeWeb()
        urls = {"dmm": [aws("rbk00012", n) for n in (1, 2, 3)] + [pics("rbk00012", n) for n in (1, 2, 3)]}

        paths = await run(resource_store, fake, urls)

        assert len(paths) == 3
        assert fake.raw_requests == [
            f"https://web.archive.org/web/{TIMESTAMP}id_/{pics('rbk00012', n)}" for n in (1, 2, 3)
        ]
        record = await resource_store.get_by_url(ast.archive_key(pics("rbk00012", 1)))
        assert record is not None
        assert record.meta["archive"] == {
            "service": "wayback",
            "original_url": pics("rbk00012", 1),
            "snapshot_url": f"https://web.archive.org/web/{TIMESTAMP}/{pics('rbk00012', 1)}",
            "raw_url": f"https://web.archive.org/web/{TIMESTAMP}id_/{pics('rbk00012', 1)}",
            "archived_at": "2023-11-23T22:42:25Z",
        }
        # DMM 原址没有留下资源行 (占位图不采用)
        assert await resource_store.get_by_url(pics("rbk00012", 1)) is None

    @pytest.mark.asyncio
    async def test_real_image_wins_before_archive(self, resource_store: ResourceStore) -> None:
        """前面的站下到真图就不碰存档."""
        fake = FakeWeb()

        async def download(url: str, dest: Path, **_kw: object) -> bool:
            dest.write_bytes(fake.image)
            return True

        fake.download = download  # type: ignore[method-assign]
        urls = {"javdb": ["https://c0.jdbstatic.com/samples/a_l_1.jpg"], "dmm": [pics("rbk00012", 1)]}
        paths = await run(resource_store, fake, urls)
        assert len(paths) == 1
        assert fake.queries == []

    @pytest.mark.asyncio
    async def test_no_snapshot_is_skipped_quietly(self, resource_store: ResourceStore) -> None:
        fake = FakeWeb(snapshots=set())
        urls = {"dmm": [pics("zzzz99998", n) for n in range(1, 7)]}

        paths = await run(resource_store, fake, urls)

        assert paths == []
        assert fake.raw_requests == []
        assert len(fake.queries) == ast.ARCHIVE_STILL_MAX_MISSES  # 连续两张没有快照就放弃

    @pytest.mark.asyncio
    async def test_single_miss_in_the_middle_does_not_stop(self, resource_store: ResourceStore) -> None:
        fake = FakeWeb(snapshots={pics("rbk00012", 1), pics("rbk00012", 3)})
        urls = {"dmm": [pics("rbk00012", n) for n in (1, 2, 3)]}

        paths = await run(resource_store, fake, urls)

        assert len(paths) == 2
        assert len(fake.queries) == 3

    @pytest.mark.asyncio
    async def test_cooldown_makes_no_request(self, resource_store: ResourceStore) -> None:
        fake = FakeWeb()
        archive._gate_for(HttpClient(web=web_of(fake))).cool_down(60.0)

        paths = await run(resource_store, fake, {"dmm": [pics("rbk00012", 1), pics("rbk00012", 2)]})

        assert paths == []
        assert fake.queries == []
        assert fake.raw_requests == []

    @pytest.mark.asyncio
    @pytest.mark.parametrize(("cap", "expected"), [(None, 20), (5, 5)])
    async def test_takes_every_listed_still_up_to_the_safety_cap(
        self, resource_store: ResourceStore, monkeypatch: pytest.MonkeyPatch, cap: int | None, expected: int
    ) -> None:
        if cap is not None:
            monkeypatch.setattr(ast, "ARCHIVE_STILL_MAX", cap)
        fake = FakeWeb()
        urls = {"dmm": [pics("rbk00012", n) for n in range(1, 21)]}

        paths = await run(resource_store, fake, urls)

        assert len(paths) == expected
        assert len(fake.queries) == expected

    @pytest.mark.asyncio
    async def test_second_run_hits_cache_without_requests(self, resource_store: ResourceStore) -> None:
        fake = FakeWeb()
        urls = {"dmm": [pics("rbk00012", 1), pics("rbk00012", 2)]}
        first = await run(resource_store, fake, urls)
        queries, raws = len(fake.queries), len(fake.raw_requests)

        second = await run(resource_store, fake, urls)

        assert second == first
        assert (len(fake.queries), len(fake.raw_requests)) == (queries, raws)

    @pytest.mark.asyncio
    async def test_429_on_download_backs_off_and_retries(
        self, resource_store: ResourceStore, _fast_archive: list[float]
    ) -> None:
        fake = FakeWeb(raw_status=[429])

        paths = await run(resource_store, fake, {"dmm": [pics("rbk00012", 1)]})

        assert len(paths) == 1
        assert len(fake.raw_requests) == 2
        assert archive.RATE_LIMIT_DEFAULT_WAIT in _fast_archive

    @pytest.mark.asyncio
    async def test_429_download_skips_generic_retry_and_obeys_retry_after(
        self, resource_store: ResourceStore, _fast_archive: list[float]
    ) -> None:
        fake = FakeWeb(raw_status=[429], retry_after=[17.0])

        paths = await run(resource_store, fake, {"dmm": [pics("rbk00012", 1)]})

        assert len(paths) == 1
        assert all(f == frozenset({429}) for f in fake.raw_fail_fast)  # 通用 429 重试关掉, 交存档门
        assert 17.0 in _fast_archive
        assert archive.RATE_LIMIT_DEFAULT_WAIT not in _fast_archive

    @pytest.mark.asyncio
    async def test_429_retry_after_over_cap_cools_down_and_gives_up_rest(self, resource_store: ResourceStore) -> None:
        fake = FakeWeb(raw_status=[429, 429], retry_after=[archive.RATE_LIMIT_MAX_WAIT + 1])

        paths = await run(resource_store, fake, {"dmm": [pics("rbk00012", n) for n in (1, 2, 3)]})

        assert paths == []
        assert len(fake.raw_requests) == 1  # 等不起: 不重试, 门冷却, 其余放弃
        assert len(fake.queries) == 1

    @pytest.mark.asyncio
    async def test_repeated_429_trips_cooldown_and_stops(self, resource_store: ResourceStore) -> None:
        fake = FakeWeb(raw_status=[429, 429, 429, 429])

        paths = await run(resource_store, fake, {"dmm": [pics("rbk00012", n) for n in (1, 2, 3)]})

        assert paths == []
        assert len(fake.raw_requests) == 2  # 重试一次后冷却, 其余不再请求
        assert len(fake.queries) == 1

    @pytest.mark.asyncio
    async def test_small_archive_image_is_rejected(self, resource_store: ResourceStore) -> None:
        """存档里的图也走长边下限 (F)."""
        fake = FakeWeb(image=noise_png(300, 200))
        assert await run(resource_store, fake, {"dmm": [pics("rbk00012", 1)]}) == []

    @pytest.mark.asyncio
    async def test_flag_off_does_not_use_archive(self, resource_store: ResourceStore) -> None:
        fake = FakeWeb()
        urls = {"dmm": [pics("rbk00012", 1)]}
        paths = await resource_store.acquire_extrafanart(urls, ["dmm"], web_of(fake), archive_fallback=False)
        assert paths == []
        assert fake.queries == []


@pytest.mark.asyncio
async def test_switch_off_never_touches_archive(resource_store: ResourceStore, tmp_path: Path) -> None:
    """设置 ``scraping.extrafanart_archive_fallback``: 开着取存档副本, 关掉一个存档请求都不发."""

    async def scrape(enabled: bool) -> FakeWeb:
        fake = FakeWeb()
        cfg = HotSettings(
            scraping=ScrapingConfig(
                download_resources=[DownloadableResource.extrafanart],
                extrafanart_archive_fallback=enabled,
            )
        )
        await materialize_images(
            [],
            [],
            [],
            resource_store,
            web_of(fake),
            cfg,
            tmp_path,
            content_type=ContentType.CENSORED,
            extrafanart_urls={"dmm": [pics("rbk00012", 1)]},
        )
        return fake

    on = await scrape(True)
    assert len(on.raw_requests) == 1
    off = await scrape(False)
    assert off.queries == []
    assert off.raw_requests == []


# ---------------------------------------------------------------------------------------------------------------------
# 负缓存: 存档明确答复「没有快照」的原址记进第一层 ``resource_fetches`` (``archive_missing``), 核对间隔内不再查
# ---------------------------------------------------------------------------------------------------------------------


@pytest_asyncio.fixture
async def sources(tmp_path: Path) -> AsyncGenerator[SourcesStore]:
    pages = RawPageStore(tmp_path / "pages.db")
    store = SourcesStore(tmp_path / SOURCES_DB_NAME, pages)
    sources_runtime.set_store(store)
    yield store
    sources_runtime.set_store(None)
    await store.close()
    await pages.close()


class FailingQueryWeb(FakeWeb):
    """可用性查询以给定的请求错误失败 (超时 / 5xx / 429), 不是「没有快照」的答复."""

    def __init__(self, failure: RequestFailure) -> None:
        super().__init__(snapshots=set())
        self.failure = failure

    async def get_json(self, url: str, **_kwargs: object) -> Any:
        self.queries.append(parse_qs(urlsplit(url).query)["url"][0])
        raise RequestError(url, self.failure)


class TestNegativeCache:
    URLS: ClassVar[dict[str, list[str]]] = {"dmm": [pics("zzzz99998", n) for n in (1, 2, 3)]}

    @pytest.mark.asyncio
    async def test_confirmed_missing_is_not_queried_again(
        self, resource_store: ResourceStore, sources: SourcesStore
    ) -> None:
        fake = FakeWeb(snapshots=set())
        assert await run(resource_store, fake, self.URLS) == []
        assert len(fake.queries) == ast.ARCHIVE_STILL_MAX_MISSES
        row = await sources.latest_resource_fetch(ast.archive_key(pics("zzzz99998", 1)))
        assert row is not None and row["outcome"] == rc.OUTCOME_ARCHIVE_MISSING
        assert row["detail"] == {"original_url": pics("zzzz99998", 1)}

        again = FakeWeb(snapshots=set())
        assert await run(resource_store, again, self.URLS) == []
        assert again.queries == []  # 冷却期内: 一个可用性查询都不发

    @pytest.mark.asyncio
    async def test_cooldown_over_queries_again(self, resource_store: ResourceStore, sources: SourcesStore) -> None:
        """核对间隔为 0 (不节流) 或已过: 照常再查."""
        await run(resource_store, FakeWeb(snapshots=set()), self.URLS)
        again = FakeWeb(snapshots=set())
        paths = await resource_store.acquire_extrafanart(
            self.URLS, ["dmm"], web_of(again), recheck_hours=0, size_policy=SizePolicy(), archive_fallback=True
        )
        assert paths == []
        assert len(again.queries) == ast.ARCHIVE_STILL_MAX_MISSES

    @pytest.mark.asyncio
    async def test_snapshot_found_later_replaces_the_miss(
        self, resource_store: ResourceStore, sources: SourcesStore
    ) -> None:
        """冷却过后查到了快照并下到: 同一资源键的 ``ok`` 行取代 ``archive_missing``, 之后命中缓存."""
        await run(resource_store, FakeWeb(snapshots=set()), self.URLS)
        found = FakeWeb()
        paths = await resource_store.acquire_extrafanart(
            self.URLS, ["dmm"], web_of(found), recheck_hours=0, size_policy=SizePolicy(), archive_fallback=True
        )
        assert len(paths) == 3
        row = await sources.latest_resource_fetch(ast.archive_key(pics("zzzz99998", 1)))
        assert row is not None and row["outcome"] == rc.OUTCOME_OK

    @pytest.mark.asyncio
    @pytest.mark.parametrize(
        "failure",
        [
            RequestFailure(kind=FailureKind.TIMEOUT, message="timed out"),
            RequestFailure(kind=FailureKind.HTTP_STATUS, status=503, message="HTTP 503"),
            RequestFailure(kind=FailureKind.HTTP_STATUS, status=429, message="HTTP 429"),
        ],
        ids=["timeout", "5xx", "429"],
    )
    async def test_failed_query_is_not_cached(
        self, resource_store: ResourceStore, sources: SourcesStore, failure: RequestFailure
    ) -> None:
        fake = FailingQueryWeb(failure)
        assert await run(resource_store, fake, self.URLS) == []
        assert fake.queries  # 确实查过
        for n in (1, 2, 3):
            assert await sources.latest_resource_fetch(ast.archive_key(pics("zzzz99998", n))) is None

    @pytest.mark.asyncio
    async def test_gate_cooldown_is_not_cached(self, resource_store: ResourceStore, sources: SourcesStore) -> None:
        fake = FakeWeb(snapshots=set())
        archive._gate_for(HttpClient(web=web_of(fake))).cool_down(60.0)
        assert await run(resource_store, fake, self.URLS) == []
        assert fake.queries == []
        assert await sources.latest_resource_fetch(ast.archive_key(pics("zzzz99998", 1))) is None

    @pytest.mark.asyncio
    async def test_without_sources_store_no_negative_cache(self, resource_store: ResourceStore) -> None:
        """没启用来源库: 没有负缓存, 每次照常查 (不出错)."""
        await run(resource_store, FakeWeb(snapshots=set()), self.URLS)
        again = FakeWeb(snapshots=set())
        await run(resource_store, again, self.URLS)
        assert len(again.queries) == ast.ARCHIVE_STILL_MAX_MISSES


class TestAbortLogging:
    """M2: 网络类失败记警告放弃; 其余异常是缺陷, 带堆栈记 (exception 级) 后同样放弃兜底, 不抛出."""

    @staticmethod
    async def _run_with(resource_store: ResourceStore, monkeypatch: pytest.MonkeyPatch, exc: Exception):
        from structlog.testing import capture_logs

        async def boom(*_a: object, **_k: object) -> None:
            raise exc

        monkeypatch.setattr(ast, "find_snapshot_200", boom)
        with capture_logs() as logs:
            paths = await run(resource_store, FakeWeb(), {"dmm": [pics("rbk00012", 1)]})
        return paths, logs

    @pytest.mark.asyncio
    @pytest.mark.parametrize(
        "exc",
        [
            RequestError("u", RequestFailure(kind=FailureKind.HTTP_STATUS, status=503, message="HTTP 503")),
            TimeoutError(),
        ],
    )
    async def test_network_failures_warn_only(
        self, resource_store: ResourceStore, monkeypatch: pytest.MonkeyPatch, exc: Exception
    ) -> None:
        paths, logs = await self._run_with(resource_store, monkeypatch, exc)
        assert paths == []
        aborted = [r for r in logs if r["event"] == "extrafanart web archive fallback aborted"]
        assert [r["log_level"] for r in aborted] == ["warning"]
        assert not any(r["log_level"] == "error" for r in logs)

    @pytest.mark.asyncio
    async def test_unexpected_exception_is_logged_with_traceback(
        self, resource_store: ResourceStore, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        paths, logs = await self._run_with(resource_store, monkeypatch, KeyError("bug"))
        assert paths == []  # 仍放弃兜底, 不抛出
        crashed = [r for r in logs if r["event"] == "extrafanart web archive fallback crashed"]
        assert len(crashed) == 1 and crashed[0]["log_level"] == "error" and crashed[0]["exc_info"] is True


class TestLatestSnapshotNot200:
    """M3: 最近一份快照是 302 (或接口超时) 不能当成「没有」写负缓存; 取 CDX 里按状态码过滤后的最近一份 200."""

    def test_real_shapes(self) -> None:
        all_rows = json.loads((FIXTURES / "cdx_all_rbk00012_jp1.json").read_text(encoding="utf-8"))
        assert all_rows[-1][1] == "302" and any(r[1] == "200" for r in all_rows[1:])  # 最近一份是 302, 更早有 200
        timeout = json.loads((FIXTURES / "available_error_timeout.json").read_text(encoding="utf-8"))
        assert timeout["archived_snapshots"] == {} and timeout["error"]["code"] == "timeout"  # 与「没有」同形

    @pytest.mark.asyncio
    async def test_earlier_200_found_when_newest_is_302(self, resource_store: ResourceStore) -> None:
        class MixedWeb(FakeWeb):
            async def get_json(self, url: str, **_kwargs: object) -> Any:
                self.queries.append(parse_qs(urlsplit(url).query)["url"][0])
                return json.loads((FIXTURES / "cdx_last200_rbk00012_jp1.json").read_text(encoding="utf-8"))

        fake = MixedWeb()
        paths = await run(resource_store, fake, {"dmm": [pics("rbk00012", 1)]})
        assert len(paths) == 1
        assert fake.raw_requests == [f"https://web.archive.org/web/{TIMESTAMP}id_/{pics('rbk00012', 1)}"]

    @pytest.mark.asyncio
    async def test_empty_cdx_answer_is_a_confirmed_miss(self, resource_store: ResourceStore) -> None:
        http = HttpClient(web=web_of(FakeWeb(snapshots=set())))
        assert await ast.find_snapshot_200(http, pics("zzzz99999", 1)) is None

    @pytest.mark.asyncio
    async def test_unparseable_answer_raises_instead_of_missing(self) -> None:
        class OddWeb(FakeWeb):
            async def get_json(self, url: str, **_kwargs: object) -> Any:
                return {"error": {"code": "timeout"}}

        with pytest.raises(SourceError):
            await ast.find_snapshot_200(HttpClient(web=web_of(OddWeb())), pics("rbk00012", 1))


class TestSyntheticKeysSkipGenericRequests:
    """LOW6: 存档副本的资源键 (``web.archive.org/web/id_/<原址>``) 是合成地址, 通用的核对与还原入口不对它发请求."""

    async def _archived_key(self, store: ResourceStore) -> str:
        fake = FakeWeb()
        assert len(await run(store, fake, {"dmm": [pics("rbk00012", 1)]})) == 1
        return ast.archive_key(pics("rbk00012", 1))

    def test_is_archive_key_matches_archive_key(self) -> None:
        from amane.media.stills_round import is_archive_key

        assert is_archive_key(ast.archive_key(pics("rbk00012", 1)))
        assert not is_archive_key(pics("rbk00012", 1))
        assert not is_archive_key("https://web.archive.org/web/20231123224225id_/" + pics("rbk00012", 1))

    @pytest.mark.asyncio
    async def test_cached_recheck_sends_no_head_request(self, resource_store: ResourceStore) -> None:
        key = await self._archived_key(resource_store)

        class HeadSpy(FakeWeb):
            heads: ClassVar[list[str]] = []

            async def head_info(self, url: str, **_kwargs: object) -> None:
                self.heads.append(url)

        spy = HeadSpy()
        path = await resource_store.acquire(key, web_of(spy), kind="fanart", recheck_hours=0)  # 0: 每次都核对
        assert path is not None
        assert spy.heads == [] and spy.raw_requests == [] and spy.dmm_requests == []

    @pytest.mark.asyncio
    async def test_restore_original_skips_it(self, resource_store: ResourceStore) -> None:
        key = await self._archived_key(resource_store)
        record = await resource_store.get_by_url(key)
        assert record is not None
        spy = FakeWeb()
        assert await resource_store.restore_original(record, web_of(spy)) is None
        assert spy.raw_requests == [] and spy.dmm_requests == []

    def test_snapshot_downloader_unsupported_method_raises_clear_error(self) -> None:
        downloader = ast.SnapshotDownloader(web_of(FakeWeb()), HttpClient(web=web_of(FakeWeb())), "https://x/raw")
        with pytest.raises(NotImplementedError, match="head_info"):
            downloader.head_info  # noqa: B018
        assert not hasattr(downloader, "_private")  # 下划线开头的探测仍是 AttributeError


class TestCooldownWaits:
    """全部出口 / 门冷却时在预算内等最早恢复的出口再继续 (DVAJ-033: 四个出口连续 429 后整段放弃, kept 4/20)."""

    @staticmethod
    def _recovering_sleep(monkeypatch: pytest.MonkeyPatch, fake: FakeWeb) -> list[float]:
        slept: list[float] = []

        async def sleep(seconds: float) -> None:
            slept.append(seconds)
            archive._gate_for(HttpClient(web=web_of(fake)))._cooldown_until = 0.0  # 睡过了: 冷却结束

        monkeypatch.setattr(archive, "_sleep", sleep)
        return slept

    @pytest.mark.asyncio
    async def test_waits_for_recovery_then_carries_on_with_the_rest(
        self, resource_store: ResourceStore, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        # 第 1 张下载连续两次 429 (重试后仍 429 -> 门冷却 60 秒), 以前整段放弃; 现在等冷却结束再继续, 三张都下到
        fake = FakeWeb(raw_status=[429, 429], retry_after=[1.0, 60.0])
        slept = self._recovering_sleep(monkeypatch, fake)
        report = ExtrafanartReport()
        urls = {"dmm": [pics("rbk00012", n) for n in (1, 2, 3)]}

        paths = await resource_store.acquire_extrafanart(
            urls, ["dmm"], web_of(fake), size_policy=SizePolicy(), archive_fallback=True, report=report
        )

        assert len(paths) == 3
        assert any(s >= 30.0 for s in slept)  # 真的等了冷却
        assert report.archive_ran and report.archive_stop is None and report.archive_unfinished == 0

    @pytest.mark.asyncio
    async def test_stops_when_recovery_is_later_than_the_budget_and_reports_the_rest(
        self, resource_store: ResourceStore, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        fake = FakeWeb()
        gate = archive._gate_for(HttpClient(web=web_of(fake)))
        original_download = fake.download

        async def download(url: str, dest: Path, **kw: Any) -> bool:
            ok = await original_download(url, dest, **kw)
            if url.startswith("https://web.archive.org/"):
                gate.cool_down(ast.ARCHIVE_STILL_BUDGET + 600)  # 第一张下完之后门进入长冷却 (最早恢复晚于预算)
            return ok

        fake.download = download  # type: ignore[method-assign]
        report = ExtrafanartReport()
        urls = {"dmm": [pics("rbk00012", n) for n in (1, 2, 3)]}

        paths = await resource_store.acquire_extrafanart(
            urls, ["dmm"], web_of(fake), size_policy=SizePolicy(), archive_fallback=True, report=report
        )

        assert len(paths) == 1  # 已下的保留
        assert report.archive_stop == ast.STOP_RATE_LIMITED
        assert report.archive_unfinished == 2  # 没处理的两张记成可补抓

    @pytest.mark.asyncio
    async def test_a_single_wait_longer_than_the_cap_stops_instead_of_holding_the_slot(
        self, resource_store: ResourceStore, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        fake = FakeWeb()
        gate = archive._gate_for(HttpClient(web=web_of(fake)))
        original_download = fake.download
        slept: list[float] = []

        async def sleep(seconds: float) -> None:
            slept.append(seconds)

        monkeypatch.setattr(archive, "_sleep", sleep)

        async def download(url: str, dest: Path, **kw: Any) -> bool:
            ok = await original_download(url, dest, **kw)
            if url.startswith("https://web.archive.org/"):
                gate.cool_down(ast.ARCHIVE_WAIT_MAX + 30)  # 预算内能恢复, 但单次要等得比上限久
            return ok

        fake.download = download  # type: ignore[method-assign]
        report = ExtrafanartReport()
        urls = {"dmm": [pics("rbk00012", n) for n in (1, 2, 3)]}

        paths = await resource_store.acquire_extrafanart(
            urls, ["dmm"], web_of(fake), size_policy=SizePolicy(), archive_fallback=True, report=report
        )

        assert len(paths) == 1
        assert slept == []  # 没有睡这一觉
        assert report.archive_stop == ast.STOP_RATE_LIMITED
        assert report.archive_unfinished == 2

    @pytest.mark.asyncio
    async def test_budget_running_out_stops_and_reports(
        self, resource_store: ResourceStore, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        async def slow(_http: HttpClient, _original: str) -> None:
            await asyncio.sleep(5)

        monkeypatch.setattr(ast, "find_snapshot_200", slow)
        monkeypatch.setattr(ast, "ARCHIVE_STILL_BUDGET", 0.05)
        report = ExtrafanartReport()
        urls = {"dmm": [pics("rbk00012", n) for n in (1, 2)]}

        paths = await resource_store.acquire_extrafanart(
            urls, ["dmm"], web_of(FakeWeb()), size_policy=SizePolicy(), archive_fallback=True, report=report
        )

        assert paths == []
        assert report.archive_stop == ast.STOP_BUDGET
        assert report.archive_unfinished == 2

    @pytest.mark.asyncio
    async def test_other_errors_do_not_wait(self, resource_store: ResourceStore) -> None:
        fake = FakeWeb()

        async def boom(url: str, **_kw: object) -> object:
            raise SourceError(FailureReason.NETWORK, detail=url)

        fake.get_json = boom  # type: ignore[method-assign]
        report = ExtrafanartReport()

        paths = await resource_store.acquire_extrafanart(
            {"dmm": [pics("rbk00012", 1)]}, ["dmm"], web_of(fake), archive_fallback=True, report=report
        )

        assert paths == []
        assert report.archive_stop == ast.STOP_FAILED and report.archive_unfinished == 1


class TestTurns:
    """按部放行与只算自己时间的总时限: 多部片同时兜底时请求交错进串行的门, 总时限按墙钟算会全耗在排队上 (实测 369 部里 196 部一张没取到)."""

    @staticmethod
    async def fallback(store: ResourceStore, fake: FakeWeb, cid: str, report: ExtrafanartReport) -> list[Path]:
        urls = {"dmm": [pics(cid, n) for n in (1, 2)]}
        return await store.acquire_extrafanart(
            urls, ["dmm"], web_of(fake), size_policy=SizePolicy(), archive_fallback=True, report=report
        )

    @pytest.mark.parametrize(("exits", "capacity"), [(None, 1), (3, 3)], ids=["no-pool", "three-exits"])
    def test_capacity_follows_exit_count(
        self, monkeypatch: pytest.MonkeyPatch, exits: int | None, capacity: int
    ) -> None:
        plan = None if exits is None else (None, type("Plan", (), {"exits": list(range(exits))})(), "web.archive.org")
        monkeypatch.setattr(ast, "pooled_plan", lambda _http, _url: plan)
        assert ast._admission_capacity(HttpClient(web=web_of(FakeWeb()))) == capacity

    @pytest.mark.asyncio
    async def test_queueing_at_the_gate_does_not_use_up_the_budget(
        self, resource_store: ResourceStore, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        budget = 2.0  # 自己取两张图要落在这里面: 0.1 秒在慢的 CI 机器上不够, 会只取到一张
        monkeypatch.setattr(ast, "ARCHIVE_STILL_BUDGET", budget)
        fake = FakeWeb()
        gate = archive._gate_for(HttpClient(web=web_of(fake)))
        held = asyncio.Event()

        async def other_source() -> None:  # 别的存档请求占着门, 比总时限长
            held.set()
            await asyncio.sleep(budget + 0.2)

        blocker = asyncio.create_task(gate.run(0.0, other_source))
        await held.wait()
        report = ExtrafanartReport()

        paths = await self.fallback(resource_store, fake, "rbk00012", report)
        await blocker

        assert len(paths) == 2
        assert report.archive_stop is None and report.archive_unfinished == 0

    @pytest.mark.asyncio
    async def test_films_take_turns_and_waiting_for_a_turn_does_not_use_up_the_budget(
        self, resource_store: ResourceStore, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        # 名额先被别的片占住, 占得比预算久; 轮到之后一部自己只用约 0.1 秒, 离预算还有近 2 秒, CI 机器再慢也不误判
        budget = 2.0
        monkeypatch.setattr(ast, "ARCHIVE_STILL_BUDGET", budget)
        fake = FakeWeb()
        answer = fake.get_json

        async def slow_answer(url: str, **kw: object) -> Any:
            await asyncio.sleep(0.05)
            return await answer(url, **kw)

        fake.get_json = slow_answer  # type: ignore[method-assign]
        reports = [ExtrafanartReport(), ExtrafanartReport()]

        turn = ast._ADMISSIONS[web_of(fake)] = asyncio.Semaphore(1)
        await turn.acquire()
        films_done = asyncio.gather(
            *(
                self.fallback(resource_store, fake, cid, report)
                for cid, report in zip(("aaa00001", "bbb00002"), reports, strict=True)
            )
        )
        try:
            await asyncio.sleep(budget + 0.2)
            assert fake.queries == []  # 没轮到就没开始查
        finally:
            turn.release()
        got = await films_done

        assert [len(paths) for paths in got] == [2, 2]
        assert all(r.archive_stop is None for r in reports)
        films = [urlsplit(q).path.split("/")[3] for q in fake.queries]
        assert films in (["aaa00001"] * 2 + ["bbb00002"] * 2, ["bbb00002"] * 2 + ["aaa00001"] * 2)  # 一部做完才放下一部

    @pytest.mark.asyncio
    async def test_cached_stills_do_not_wait_for_a_turn(self, resource_store: ResourceStore) -> None:
        fake = FakeWeb()
        assert len(await self.fallback(resource_store, fake, "rbk00012", ExtrafanartReport())) == 2
        asked = len(fake.queries)
        turn = ast._ADMISSIONS[web_of(fake)]
        await turn.acquire()  # 别的片正占着名额
        try:
            paths = await asyncio.wait_for(self.fallback(resource_store, fake, "rbk00012", ExtrafanartReport()), 2)
        finally:
            turn.release()

        assert len(paths) == 2 and len(fake.queries) == asked

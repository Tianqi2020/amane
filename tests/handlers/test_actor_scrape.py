"""ACTOR_SCRAPE handler 单元测试."""

from __future__ import annotations

import asyncio
from collections.abc import Iterable
from pathlib import Path
from typing import TYPE_CHECKING, cast
from unittest.mock import AsyncMock

import pytest
from structlog.testing import capture_logs

from amane.config import ActorScrapingConfig, HotSettings, MediaServerConfig
from amane.crawlers.actor import ActorFetcher, ActorMetadata
from amane.crawlers.block import FailureReason
from amane.db.models import FacetKind, Task, TaskStatus, TaskType
from amane.enums import ActorField, ActorGender, SiteName
from amane.handlers.actor_scrape import ActorScrapeHandler
from amane.handlers.models import ActorPushPayload, ActorScrapePayload, CacheKind
from amane.media import ResourceStore
from amane.media.resource_store import RESOURCE_URL_PREFIX
from amane.net.errors import SourceError
from amane.observability.models import SiteOutcomeKind
from amane.observability.recorder import Recorder

if TYPE_CHECKING:
    from amane.db.repository import Repository
    from amane.net.http import WebClient


class _FakeActorCrawler:
    def __init__(self, hits: dict[str, ActorMetadata | None]):
        self._hits = hits
        self.calls: list[str] = []

    async def fetch(self, name: str) -> ActorMetadata | None:
        self.calls.append(name)
        return self._hits.get(name)


class _FakeFactory:
    def __init__(self, crawlers: dict[str, ActorFetcher]):
        self._crawlers = crawlers

    async def get_actor_crawlers(self, names: Iterable[str]) -> dict[str, ActorFetcher]:
        return {n: self._crawlers[n] for n in names if n in self._crawlers}


class _LoggedActorCrawler:
    """记录开始与结束并让出事件循环, 用于观察站与站之间是否重叠."""

    def __init__(self, site: str, log: list[str], meta: ActorMetadata | None):
        self._site = site
        self._log = log
        self._meta = meta

    async def fetch(self, name: str) -> ActorMetadata | None:
        self._log.append(f"start:{self._site}")
        await asyncio.sleep(0)
        self._log.append(f"end:{self._site}")
        return self._meta


class _ScriptedActorCrawler:
    """除指定查找名外一律抛 SourceError."""

    def __init__(self, hit_name: str, meta: ActorMetadata, reason: FailureReason):
        self._hit_name = hit_name
        self._meta = meta
        self._reason = reason
        self.calls: list[str] = []

    async def fetch(self, name: str) -> ActorMetadata | None:
        self.calls.append(name)
        if name == self._hit_name:
            return self._meta
        raise SourceError(self._reason, detail="scripted")


@pytest.fixture
def hot() -> HotSettings:
    return HotSettings(
        actor_scraping=ActorScrapingConfig(
            profile_sites=[SiteName.MINNANO],
            image_sites=[SiteName.GFRIENDS],
            download_images=False,
        )
    )


async def _actor_id(repo: Repository, name: str, *, gender: ActorGender = ActorGender.FEMALE) -> int:
    await repo.upsert_metadata(number=f"AS-{name}", actors=[name])
    actors, _ = await repo.list_facets(FacetKind.ACTOR)
    actor_id = next(a.id for a in actors if a.name == name)
    assert actor_id is not None
    actor = await repo.get_actor(actor_id)
    assert actor is not None
    if actor.gender != gender:
        actor.gender = gender
        await repo.save_actor(actor)
    return actor_id


@pytest.mark.asyncio(loop_scope="function")
async def test_actor_scrape_prefers_fetched_values_and_fills_empty(repo: Repository, hot: HotSettings) -> None:
    """本次结果覆盖库内已填值; 库内空位照填."""
    actor_id = await _actor_id(repo, "Alice")

    existing = await repo.get_actor(actor_id)
    assert existing is not None
    existing.birthday = "1999-06-01"  # 与来源的生日差不到一年 (单一来源差一年以上不覆盖)
    await repo.save_actor(existing)

    minnano = _FakeActorCrawler(
        {
            "Alice": ActorMetadata(
                name="Alice",
                birthday="2000-03-01",
                height=160,
                aliases=["ありす"],
                overview="デビュー from minnano",
            )
        }
    )
    gfriends = _FakeActorCrawler({"Alice": ActorMetadata(name="Alice", image_urls=["https://img.example/a.jpg"])})
    factory = _FakeFactory({"minnano": minnano, "gfriends": gfriends})
    handler = ActorScrapeHandler(repo, factory, AsyncMock(), hot, web_client=None)

    result = await handler.handle(ActorScrapePayload(actor_id=actor_id))
    assert result.success
    assert result.result is not None
    assert result.result.image_count == 1
    assert "minnano" not in result.result.failed_sites
    assert "gfriends" not in result.result.failed_sites

    saved = await repo.get_actor(actor_id)
    assert saved is not None
    assert saved.birthday == "2000-03-01"
    assert saved.height == 160
    assert saved.overview == "デビュー from minnano"
    assert saved.name == "Alice"
    assert await repo.get_actor_aliases(actor_id) == ["ありす"]
    assert saved.image_urls == ["https://img.example/a.jpg"]


@pytest.mark.asyncio(loop_scope="function")
async def test_actor_scrape_keeps_images_when_run_yields_none(repo: Repository, hot: HotSettings) -> None:
    """本次抓取无图时保留库内头像 (有图即替换由纯函数表覆盖)."""
    actor_id = await _actor_id(repo, "Imaged")
    actor = await repo.get_actor(actor_id)
    assert actor is not None
    actor.image_urls = ["https://img.example/old.jpg"]
    await repo.save_actor(actor)

    factory = _FakeFactory(
        {"minnano": _FakeActorCrawler({"Imaged": ActorMetadata(name="Imaged")}), "gfriends": _FakeActorCrawler({})}
    )
    handler = ActorScrapeHandler(repo, factory, AsyncMock(), hot, web_client=None)

    result = await handler.handle(ActorScrapePayload(actor_id=actor_id))
    assert result.success
    saved = await repo.get_actor(actor_id)
    assert saved is not None
    assert saved.image_urls == ["https://img.example/old.jpg"]


@pytest.mark.asyncio(loop_scope="function")
async def test_actor_scrape_skips_locked_aliases(repo: Repository, hot: HotSettings) -> None:
    """别名已锁: 站点别名不写入, 库内行原样保留, 其余字段照常写回."""
    actor_id = await _actor_id(repo, "FrozenAlias")
    actor = await repo.get_actor(actor_id)
    assert actor is not None
    await repo.save_actor(actor, aliases=["手填别名"])
    await repo.set_actor_locks(actor_id, [ActorField.ALIASES])

    minnano = _FakeActorCrawler(
        {"FrozenAlias": ActorMetadata(name="FrozenAlias", aliases=["站点别名"], overview="デビュー bio")}
    )
    factory = _FakeFactory({"minnano": minnano, "gfriends": _FakeActorCrawler({})})
    handler = ActorScrapeHandler(repo, factory, AsyncMock(), hot, web_client=None)

    result = await handler.handle(ActorScrapePayload(actor_id=actor_id))
    assert result.success
    saved = await repo.get_actor(actor_id)
    assert saved is not None
    assert saved.overview == "デビュー bio"  # 锁定别名不影响其余字段写回
    # #354 的回归点: 站点别名与既有别名行都不写回.
    assert await repo.get_actor_aliases(actor_id) == ["手填别名"]


@pytest.mark.asyncio(loop_scope="function")
async def test_actor_scrape_respects_locked_fields(repo: Repository, hot: HotSettings) -> None:
    """锁定字段不被填 / 不被并集; 下载与任务结果同以过滤后集合为准."""
    actor_id = await _actor_id(repo, "LockedActor")
    actor = await repo.get_actor(actor_id)
    assert actor is not None
    actor.birthday = "1990-01-01"
    await repo.save_actor(actor)
    await repo.set_actor_locks(actor_id, [ActorField.BIRTHDAY, ActorField.IMAGE_URLS])

    minnano = _FakeActorCrawler({"LockedActor": ActorMetadata(name="LockedActor", birthday="2000-01-01", height=160)})
    gfriends = _FakeActorCrawler(
        {"LockedActor": ActorMetadata(name="LockedActor", image_urls=["https://img.example/a.jpg"])}
    )
    factory = _FakeFactory({"minnano": minnano, "gfriends": gfriends})
    hot.actor_scraping.download_images = True
    resource_store = AsyncMock()
    handler = ActorScrapeHandler(repo, factory, resource_store, hot, web_client=cast("WebClient", AsyncMock()))

    result = await handler.handle(ActorScrapePayload(actor_id=actor_id, use_cache=set()))

    assert result.success
    assert result.result is not None
    saved = await repo.get_actor(actor_id)
    assert saved is not None
    assert saved.birthday == "1990-01-01"  # 锁定字段压住本次的新值
    assert saved.height == 160  # 未锁定字段取本次结果
    assert saved.image_urls == []  # 锁定 image_urls 不被并集
    assert result.result.image_count == 0
    assert "birthday" not in result.result.field_sources
    assert "image_urls" not in result.result.field_sources
    assert result.result.field_sources == saved.field_sources
    # 注定丢弃的新图不下载.
    resource_store.acquire.assert_not_awaited()


@pytest.mark.asyncio(loop_scope="function")
async def test_actor_scrape_internal_avatar_needs_no_request(
    repo: Repository, resource_store: ResourceStore, hot: HotSettings
) -> None:
    """主图为内部 URL 时 download_images 直接解析本地文件, 不触发任何请求."""
    hot.actor_scraping.download_images = True
    actor_id = await _actor_id(repo, "Cropped")

    async def producer(dest: Path) -> bool:
        dest.write_bytes(b"avatar-bytes")
        return True

    res = await resource_store.acquire_derived("https://img.example/orig.jpg", "crop", "box:0,0,10,10", producer)
    assert res is not None
    internal = f"{RESOURCE_URL_PREFIX}/{ResourceStore.url_hash(res.url)}"
    actor = await repo.get_actor(actor_id)
    assert actor is not None
    actor.image_urls = [internal]
    await repo.save_actor(actor)

    class _ExplodingClient:
        async def download(self, url: str, dest: Path, **kwargs: object) -> bool:
            raise AssertionError("内部 URL 不应触网")

    factory = _FakeFactory(
        {
            "minnano": _FakeActorCrawler({"Cropped": ActorMetadata(name="Cropped")}),
            "gfriends": _FakeActorCrawler({"Cropped": ActorMetadata(name="Cropped")}),
        }
    )
    handler = ActorScrapeHandler(repo, factory, resource_store, hot, web_client=cast("WebClient", _ExplodingClient()))

    result = await handler.handle(ActorScrapePayload(actor_id=actor_id, use_cache=set()))

    assert result.success
    saved = await repo.get_actor(actor_id)
    assert saved is not None
    assert saved.image_urls == [internal]  # 内部 URL 保持主图位置


@pytest.mark.asyncio(loop_scope="function")
async def test_actor_scrape_tries_lookup_aliases(repo: Repository, hot: HotSettings) -> None:
    actor_id = await _actor_id(repo, "Canonical")
    actor = await repo.get_actor(actor_id)
    assert actor is not None
    await repo.save_actor(actor, aliases=["古名"])

    crawler = _FakeActorCrawler(
        {
            "Canonical": None,
            "古名": ActorMetadata(name="古名", birthplace="Tokyo"),
        }
    )
    factory = _FakeFactory({"minnano": crawler, "gfriends": _FakeActorCrawler({})})
    handler = ActorScrapeHandler(repo, factory, AsyncMock(), hot, web_client=None)

    result = await handler.handle(ActorScrapePayload(actor_id=actor_id))
    assert result.success
    assert crawler.calls == ["Canonical", "古名"]
    saved = await repo.get_actor(actor_id)
    assert saved is not None
    assert saved.birthplace == "Tokyo"
    assert saved.name == "Canonical"
    assert await repo.get_actor_aliases(actor_id) == ["古名"]


@pytest.mark.asyncio(loop_scope="function")
async def test_actor_scrape_folds_site_display_name_into_aliases(repo: Repository, hot: HotSettings) -> None:
    """已认定规范名时, 站点显示名与其它写法进别名行, 不改 name.

    页面主名 筧純 不是展示名, 要有别的独立来源佐证 (这里是叫展示名、列着 筧純 的 wikipedia 页), 否则整条不用 (Q181).
    """
    hot.actor_scraping.profile_sites = [SiteName.MINNANO, SiteName.WIKIPEDIA]
    hot.actor_scraping.image_sites = []
    actor_id = await _actor_id(repo, "鷲尾めい")
    minnano = _FakeActorCrawler({"鷲尾めい": ActorMetadata(name="筧純", aliases=["鷲尾芽衣", "筧ジュン", "鷲尾めい"])})
    wikipedia = _FakeActorCrawler({"鷲尾めい": ActorMetadata(name="鷲尾めい", aliases=["筧純"])})
    factory = _FakeFactory({"minnano": minnano, "wikipedia": wikipedia})
    handler = ActorScrapeHandler(repo, factory, AsyncMock(), hot, web_client=None)

    result = await handler.handle(ActorScrapePayload(actor_id=actor_id))
    assert result.success
    saved = await repo.get_actor(actor_id)
    assert saved is not None
    assert saved.name == "鷲尾めい"
    assert await repo.get_actor_aliases(actor_id) == ["筧純", "鷲尾芽衣", "筧ジュン"]


@pytest.mark.asyncio(loop_scope="function")
async def test_actor_scrape_missing_actor(repo: Repository, hot: HotSettings) -> None:
    handler = ActorScrapeHandler(repo, _FakeFactory({}), AsyncMock(), hot)
    result = await handler.handle(ActorScrapePayload(actor_id=99999))
    # 排队期间被合并 / 删除的演员: 记跳过, 不记失败 (Q202).
    assert result.success
    assert result.result is not None
    assert result.result.skipped is not None
    assert "不存在" in result.result.skipped


@pytest.mark.asyncio(loop_scope="function")
async def test_actor_scrape_reuses_raw_when_metadata_cache_enabled(repo: Repository, hot: HotSettings) -> None:
    hot.actor_scraping.cache_max_age_days = 0  # 这条测的是缓存复用, 不是快照时效 (没有取得时间的快照按过期算)
    actor_id = await _actor_id(repo, "Cached")
    actor = await repo.get_actor(actor_id)
    assert actor is not None
    actor.raw = {
        "minnano": {
            "name": "Cached",
            "birthday": "1991-02-03",
            "height": 155,
            "overview": "デビュー from raw",
        },
        "gfriends": {
            "name": "Cached",
            "image_urls": ["https://img.example/cached.jpg"],
        },
    }
    await repo.save_actor(actor)

    minnano = _FakeActorCrawler({})
    gfriends = _FakeActorCrawler({})
    factory = _FakeFactory({"minnano": minnano, "gfriends": gfriends})
    handler = ActorScrapeHandler(repo, factory, AsyncMock(), hot, web_client=None)

    result = await handler.handle(
        ActorScrapePayload(actor_id=actor_id, use_cache={CacheKind.metadata, CacheKind.trans})
    )
    assert result.success
    assert minnano.calls == []
    assert gfriends.calls == []
    saved = await repo.get_actor(actor_id)
    assert saved is not None
    assert saved.birthday == "1991-02-03"
    assert saved.height == 155
    assert saved.overview == "デビュー from raw"
    assert saved.image_urls == ["https://img.example/cached.jpg"]


@pytest.mark.asyncio(loop_scope="function")
async def test_actor_scrape_bypasses_raw_when_use_cache_empty(repo: Repository, hot: HotSettings) -> None:
    """强制刷新: 全站重爬, 站点快照按本次结果覆盖, 未参与站点的快照保留."""
    actor_id = await _actor_id(repo, "Forced")
    actor = await repo.get_actor(actor_id)
    assert actor is not None
    actor.birthday = "2000-09-01"
    actor.raw = {
        "minnano": {"name": "Forced", "birthday": "1980-03-01", "overview": "stale"},
        "wikipedia": {"name": "Forced", "overview": "kept"},
    }
    await repo.save_actor(actor)

    minnano = _FakeActorCrawler(
        {"Forced": ActorMetadata(name="Forced", birthday="2001-03-01", overview="デビュー fresh")}
    )
    gfriends = _FakeActorCrawler({"Forced": ActorMetadata(name="Forced", image_urls=["https://img.example/new.jpg"])})
    factory = _FakeFactory({"minnano": minnano, "gfriends": gfriends})
    handler = ActorScrapeHandler(repo, factory, AsyncMock(), hot, web_client=None)

    result = await handler.handle(ActorScrapePayload(actor_id=actor_id, use_cache=set()))
    assert result.success
    assert minnano.calls == ["Forced"]
    assert gfriends.calls == ["Forced"]
    saved = await repo.get_actor(actor_id)
    assert saved is not None
    assert saved.birthday == "2001-03-01"
    assert saved.overview == "デビュー fresh"
    assert saved.image_urls == ["https://img.example/new.jpg"]
    assert saved.raw["minnano"]["birthday"] == "2001-03-01"
    assert saved.raw["minnano"]["overview"] == "デビュー fresh"
    # 本次没查的站: 旧快照原样保留, 只多一个「旧数据」标记.
    assert saved.raw["wikipedia"] == {"name": "Forced", "overview": "kept", "_stale": saved.raw["wikipedia"]["_stale"]}
    assert saved.raw["wikipedia"]["_stale"]["reason"] == "not_fetched"


@pytest.mark.asyncio(loop_scope="function")
async def test_actor_scrape_keeps_stored_values_when_all_sites_miss(repo: Repository, hot: HotSettings) -> None:
    """站点参与但全部未命中: 库内标量, 头像与旧快照都保留 (整轮空结果不得清库)."""
    actor_id = await _actor_id(repo, "Missed")
    actor = await repo.get_actor(actor_id)
    assert actor is not None
    actor.overview = "库内简介"
    actor.image_urls = ["https://img.example/old.jpg"]
    actor.raw = {"minnano": {"name": "Missed", "overview": "旧快照"}}
    await repo.save_actor(actor)

    factory = _FakeFactory({"minnano": _FakeActorCrawler({}), "gfriends": _FakeActorCrawler({})})
    handler = ActorScrapeHandler(repo, factory, AsyncMock(), hot, web_client=None)

    result = await handler.handle(ActorScrapePayload(actor_id=actor_id, use_cache=set()))
    assert result.success
    assert result.result is not None
    assert set(result.result.failed_sites) == {"minnano", "gfriends"}
    saved = await repo.get_actor(actor_id)
    assert saved is not None
    assert saved.overview == "库内简介"
    assert saved.image_urls == ["https://img.example/old.jpg"]
    # 旧快照原样保留, 只多一个「最近失败」标记 (数据三层: 外部原始数据不因这次没取到而丢).
    snap = dict(saved.raw["minnano"])
    assert snap.pop("_stale")["at"]
    assert snap == {"name": "Missed", "overview": "旧快照"}


class _UnconfiguredCrawler(_FakeActorCrawler):
    def not_configured_reason(self) -> str | None:
        return "没有设置 API token"


@pytest.mark.asyncio(loop_scope="function")
async def test_actor_scrape_skips_unconfigured_site_without_failure(
    repo: Repository, hot: HotSettings, tmp_path: Path
) -> None:
    """缺必需设置的站 (theporndb 没 token): 不调用、不算失败、不进 sites_queried (Q203)."""
    hot.actor_scraping.profile_sites = [SiteName.MINNANO, SiteName.THEPORNDB]
    hot.actor_scraping.image_sites = []
    actor_id = await _actor_id(repo, "Unconf", gender=ActorGender.FEMALE)
    actor = await repo.get_actor(actor_id)
    assert actor is not None
    actor.raw = {"theporndb": {"name": "Unconf", "overview": "设 token 时取到的"}}
    await repo.save_actor(actor)
    unconfigured = _UnconfiguredCrawler({})
    factory = _FakeFactory({"minnano": _FakeActorCrawler({}), "theporndb": unconfigured})
    handler = ActorScrapeHandler(repo, factory, AsyncMock(), hot, web_client=None)
    task = Task(id=92, type=TaskType.ACTOR_SCRAPE, status=TaskStatus.RUNNING, payload={"actor_id": actor_id})
    rec = Recorder.begin(tmp_path, task, hot)
    try:
        result = await handler.handle(ActorScrapePayload(actor_id=actor_id, use_cache=set()))
        assert rec.summary.sites_queried == ["minnano"]
        assert rec.summary.eligible_sites == ["minnano", "theporndb"]
    finally:
        rec.close()
    assert result.success and result.result is not None
    assert unconfigured.calls == []
    assert result.result.failed_sites == ["minnano"]
    # 没设置的站这次没发请求: 旧快照原样保留, 不打「没取到」标记.
    assert "theporndb" not in result.result.stale_sites
    saved = await repo.get_actor(actor_id)
    assert saved is not None
    assert saved.raw["theporndb"] == {"name": "Unconf", "overview": "设 token 时取到的"}


@pytest.mark.asyncio(loop_scope="function")
async def test_actor_scrape_invalid_raw_falls_through_to_fetch(repo: Repository, hot: HotSettings) -> None:
    actor_id = await _actor_id(repo, "BadRaw")
    actor = await repo.get_actor(actor_id)
    assert actor is not None
    actor.raw = {"minnano": {"height": "not-an-int"}}
    await repo.save_actor(actor)

    minnano = _FakeActorCrawler({"BadRaw": ActorMetadata(name="BadRaw", height=170)})
    factory = _FakeFactory({"minnano": minnano, "gfriends": _FakeActorCrawler({})})
    handler = ActorScrapeHandler(repo, factory, AsyncMock(), hot, web_client=None)

    result = await handler.handle(ActorScrapePayload(actor_id=actor_id, use_cache={CacheKind.metadata}))
    assert result.success
    assert minnano.calls == ["BadRaw"]
    saved = await repo.get_actor(actor_id)
    assert saved is not None
    assert saved.height == 170


@pytest.mark.asyncio(loop_scope="function")
async def test_actor_scrape_male_skips_female_only_sites_and_raw(repo: Repository, hot: HotSettings) -> None:
    hot.actor_scraping.cache_max_age_days = 0  # 这条测的是缓存复用, 不是快照时效 (没有取得时间的快照按过期算)
    hot.actor_scraping.profile_sites = [SiteName.MINNANO, SiteName.WIKIPEDIA]
    hot.actor_scraping.image_sites = [SiteName.GFRIENDS]
    actor_id = await _actor_id(repo, "MaleActor", gender=ActorGender.MALE)
    actor = await repo.get_actor(actor_id)
    assert actor is not None
    actor.raw = {
        "minnano": {"name": "MaleActor", "birthday": "1988-01-01", "overview": "wrong woman"},
        "wikipedia": {"name": "MaleActor", "overview": "from wiki raw"},
    }
    await repo.save_actor(actor)

    minnano = _FakeActorCrawler({"MaleActor": ActorMetadata(name="MaleActor", overview="minnano hit")})
    wiki = _FakeActorCrawler({})
    gfriends = _FakeActorCrawler({"MaleActor": ActorMetadata(name="MaleActor", image_urls=["https://x/y.jpg"])})
    factory = _FakeFactory({"minnano": minnano, "wikipedia": wiki, "gfriends": gfriends})
    handler = ActorScrapeHandler(repo, factory, AsyncMock(), hot, web_client=None)

    result = await handler.handle(ActorScrapePayload(actor_id=actor_id, use_cache={CacheKind.metadata}))
    assert result.success
    assert minnano.calls == []
    assert gfriends.calls == []
    assert wiki.calls == []  # cache hit on wikipedia only
    saved = await repo.get_actor(actor_id)
    assert saved is not None
    assert saved.overview == "from wiki raw"
    assert saved.birthday is None  # minnano raw not applied
    assert saved.raw["minnano"]["birthday"] == "1988-01-01"  # 被裁站点的快照保留
    assert saved.image_urls == []


@pytest.mark.asyncio(loop_scope="function")
async def test_actor_scrape_learned_male_keeps_gated_sites_unqueried(repo: Repository, hot: HotSettings) -> None:
    """第一段学到男性: 只覆盖女性的站不再请求, 其 raw 快照也不参与本次合并."""
    hot.actor_scraping.profile_sites = [SiteName.MINNANO, SiteName.WIKIPEDIA]
    hot.actor_scraping.image_sites = [SiteName.GFRIENDS]
    actor_id = await _actor_id(repo, "Unk", gender=ActorGender.UNKNOWN)
    actor = await repo.get_actor(actor_id)
    assert actor is not None
    actor.raw = {
        "minnano": {"name": "Unk", "birthday": "1990-01-01"},
        "gfriends": {"name": "Unk", "image_urls": ["https://x/y.jpg"]},
    }
    await repo.save_actor(actor)

    minnano = _FakeActorCrawler({"Unk": ActorMetadata(name="Unk", birthday="1990-01-01")})
    wiki = _FakeActorCrawler({"Unk": ActorMetadata(name="Unk", gender=ActorGender.MALE, overview="wiki")})
    gfriends = _FakeActorCrawler({"Unk": ActorMetadata(name="Unk", image_urls=["https://x/y.jpg"])})
    factory = _FakeFactory({"minnano": minnano, "wikipedia": wiki, "gfriends": gfriends})
    handler = ActorScrapeHandler(repo, factory, AsyncMock(), hot, web_client=None)

    result = await handler.handle(ActorScrapePayload(actor_id=actor_id, use_cache={CacheKind.metadata}))
    assert result.success
    assert minnano.calls == []
    assert gfriends.calls == []
    assert wiki.calls == ["Unk"]
    saved = await repo.get_actor(actor_id)
    assert saved is not None
    assert saved.gender == ActorGender.MALE
    assert saved.overview == "wiki"
    assert saved.birthday is None
    assert saved.image_urls == []
    # 未参与站点的快照原样保留, 但其中的字段不进本次结果.
    minnano_raw = {k: v for k, v in saved.raw["minnano"].items() if k != "_stale"}
    assert minnano_raw == {"name": "Unk", "birthday": "1990-01-01"}
    gfriends_raw = {k: v for k, v in saved.raw["gfriends"].items() if k != "_stale"}
    assert gfriends_raw == {"name": "Unk", "image_urls": ["https://x/y.jpg"]}


@pytest.mark.asyncio(loop_scope="function")
async def test_actor_scrape_unknown_gender_still_queries_female_sites(repo: Repository, hot: HotSettings) -> None:
    """性别未知且第一段也没学到性别 (台账 Q109): 女优站照常查, 查不到也不算错."""
    hot.actor_scraping.profile_sites = [SiteName.AVBASE, SiteName.MINNANO]
    hot.actor_scraping.image_sites = [SiteName.GFRIENDS]
    actor_id = await _actor_id(repo, "NoGender", gender=ActorGender.UNKNOWN)

    avbase = _FakeActorCrawler({"NoGender": ActorMetadata(name="NoGender", note="ニューハーフ")})
    minnano = _FakeActorCrawler({"NoGender": ActorMetadata(name="NoGender", birthday="1985-04-03")})
    gfriends = _FakeActorCrawler({})
    factory = _FakeFactory({"avbase": avbase, "minnano": minnano, "gfriends": gfriends})
    handler = ActorScrapeHandler(repo, factory, AsyncMock(), hot, web_client=None)

    result = await handler.handle(ActorScrapePayload(actor_id=actor_id, use_cache=set()))
    assert result.success
    assert minnano.calls == ["NoGender"]
    assert gfriends.calls == ["NoGender"]
    saved = await repo.get_actor(actor_id)
    assert saved is not None
    # 没有作品番号可核对身份: 结果不自动写入, 只在 raw 留快照并标记待审.
    assert saved.birthday is None
    assert saved.gender == ActorGender.UNKNOWN
    assert saved.raw["minnano"]["identity_unchecked"] is True
    assert saved.raw["minnano"]["birthday"] == "1985-04-03"
    assert saved.raw["avbase"]["note"] == "ニューハーフ"


@pytest.mark.asyncio(loop_scope="function")
async def test_actor_scrape_blind_release_with_matching_films_backfills_female(
    repo: Repository, hot: HotSettings
) -> None:
    """性别没学到而放行的女优站, 页面作品与库里影片核对通过: 回填女性, 依据 (来源站) 记在 field_sources."""
    hot.actor_scraping.profile_sites = [SiteName.AVBASE, SiteName.SOUGOUWIKI]
    hot.actor_scraping.image_sites = []
    actor_id = await _actor_id(repo, "NoGenderB", gender=ActorGender.UNKNOWN)
    avbase = _FakeActorCrawler({"NoGenderB": ActorMetadata(name="NoGenderB")})
    sougou = _FakeActorCrawler(
        {"NoGenderB": ActorMetadata(name="NoGenderB", film_numbers=["AS-NOGENDERB"], current_name="NoGenderB")}
    )
    factory = _FakeFactory({"avbase": avbase, "sougouwiki": sougou})
    handler = ActorScrapeHandler(repo, factory, AsyncMock(), hot, web_client=None)

    result = await handler.handle(ActorScrapePayload(actor_id=actor_id, use_cache=set()))

    assert result.success
    saved = await repo.get_actor(actor_id)
    assert saved is not None
    assert saved.gender == ActorGender.FEMALE
    assert saved.field_sources["gender"] == "sougouwiki"
    assert saved.raw["sougouwiki"]["film_numbers"] == ["AS-NOGENDERB"]
    assert saved.raw["sougouwiki"]["identity_unchecked"] is False


@pytest.mark.asyncio(loop_scope="function")
async def test_actor_scrape_blind_release_marks_summary(repo: Repository, hot: HotSettings, tmp_path: Path) -> None:
    hot.actor_scraping.profile_sites = [SiteName.AVBASE, SiteName.MINNANO]
    hot.actor_scraping.image_sites = []
    actor_id = await _actor_id(repo, "NoGenderC", gender=ActorGender.UNKNOWN)
    factory = _FakeFactory(
        {
            "avbase": _FakeActorCrawler({}),
            "minnano": _FakeActorCrawler({"NoGenderC": ActorMetadata(name="NoGenderC", height=150)}),
        }
    )
    handler = ActorScrapeHandler(repo, factory, AsyncMock(), hot, web_client=None)
    task = Task(id=91, type=TaskType.ACTOR_SCRAPE, status=TaskStatus.RUNNING, payload={"actor_id": actor_id})
    rec = Recorder.begin(tmp_path, task, hot)
    try:
        await handler.handle(ActorScrapePayload(actor_id=actor_id, use_cache=set()))
        assert rec.summary.identity_unchecked_sites == ["minnano"]
    finally:
        rec.close()
    saved = await repo.get_actor(actor_id)
    assert saved is not None and saved.height is None


@pytest.mark.asyncio(loop_scope="function")
async def test_actor_scrape_writes_task_summary(repo: Repository, hot: HotSettings, tmp_path: Path) -> None:
    """演员刮削补写 summary: 站点结果 (含失败原因) 进同一结构化导出."""
    actor_id = await _actor_id(repo, "Summarized")
    hot.actor_scraping.profile_sites = [SiteName.MINNANO]
    hot.actor_scraping.image_sites = [SiteName.GFRIENDS]

    minnano = _FakeActorCrawler({"Summarized": ActorMetadata(name="Summarized")})
    gfriends = _FakeActorCrawler({})  # 命中但无头像 → 失败
    handler = ActorScrapeHandler(repo, _FakeFactory({"minnano": minnano, "gfriends": gfriends}), AsyncMock(), hot)

    task = Task(id=71, type=TaskType.ACTOR_SCRAPE, status=TaskStatus.RUNNING, payload={"actor_id": actor_id})
    rec = Recorder.begin(tmp_path, task, hot)
    try:
        result = await handler.handle(ActorScrapePayload(actor_id=actor_id, use_cache=set()))
        assert result.success
        assert rec.summary.sites_queried == ["minnano", "gfriends"]
        assert rec.summary.outcomes["minnano"].outcome == SiteOutcomeKind.OK
        assert rec.summary.outcomes["gfriends"].outcome == SiteOutcomeKind.FAILED
        assert rec.summary.outcomes["gfriends"].reason == FailureReason.NO_USABLE_METADATA
    finally:
        rec.close()


class _RaisingActorCrawler:
    def __init__(self, exc: BaseException) -> None:
        self._exc = exc
        self.calls: list[str] = []

    async def fetch(self, name: str) -> ActorMetadata | None:
        self.calls.append(name)
        raise self._exc


@pytest.mark.asyncio(loop_scope="function")
async def test_actor_scrape_source_error_records_reason(repo: Repository, hot: HotSettings, tmp_path: Path) -> None:
    actor_id = await _actor_id(repo, "Blocked")
    hot.actor_scraping.profile_sites = [SiteName.MINNANO]
    hot.actor_scraping.image_sites = []
    crawler = _RaisingActorCrawler(SourceError(FailureReason.IP_BANNED, http_status=403, detail="banned"))
    handler = ActorScrapeHandler(repo, _FakeFactory({"minnano": crawler}), AsyncMock(), hot)

    task = Task(id=72, type=TaskType.ACTOR_SCRAPE, status=TaskStatus.RUNNING, payload={"actor_id": actor_id})
    rec = Recorder.begin(tmp_path, task, hot)
    try:
        result = await handler.handle(ActorScrapePayload(actor_id=actor_id, use_cache=set()))
        assert result.success
        assert rec.summary.outcomes["minnano"].reason == FailureReason.IP_BANNED
        assert rec.summary.outcomes["minnano"].http_status == 403
        assert crawler.calls  # tried at least one lookup name
    finally:
        rec.close()


@pytest.mark.asyncio(loop_scope="function")
async def test_actor_scrape_unexpected_records_unexpected(repo: Repository, hot: HotSettings, tmp_path: Path) -> None:
    actor_id = await _actor_id(repo, "Buggy")
    hot.actor_scraping.profile_sites = [SiteName.MINNANO]
    hot.actor_scraping.image_sites = []
    handler = ActorScrapeHandler(
        repo, _FakeFactory({"minnano": _RaisingActorCrawler(RuntimeError("boom"))}), AsyncMock(), hot
    )

    task = Task(id=73, type=TaskType.ACTOR_SCRAPE, status=TaskStatus.RUNNING, payload={"actor_id": actor_id})
    rec = Recorder.begin(tmp_path, task, hot)
    try:
        result = await handler.handle(ActorScrapePayload(actor_id=actor_id, use_cache=set()))
        assert result.success
        assert rec.summary.outcomes["minnano"].reason == FailureReason.UNEXPECTED
    finally:
        rec.close()


@pytest.mark.asyncio(loop_scope="function")
async def test_actor_scrape_fetches_sites_concurrently(repo: Repository, hot: HotSettings) -> None:
    """站与站并发: 串行实现下日志必然是 start/end 成对, 不会交错."""
    hot.actor_scraping.profile_sites = [SiteName.MINNANO, SiteName.WIKIPEDIA]
    hot.actor_scraping.image_sites = []
    actor_id = await _actor_id(repo, "Parallel")

    log: list[str] = []
    factory = _FakeFactory(
        {
            "minnano": _LoggedActorCrawler("minnano", log, ActorMetadata(height=160)),
            "wikipedia": _LoggedActorCrawler("wikipedia", log, ActorMetadata(overview="bio")),
        }
    )
    handler = ActorScrapeHandler(repo, factory, AsyncMock(), hot, web_client=None)

    result = await handler.handle(ActorScrapePayload(actor_id=actor_id))

    assert result.success
    assert log == ["start:minnano", "start:wikipedia", "end:minnano", "end:wikipedia"]
    saved = await repo.get_actor(actor_id)
    assert saved is not None
    assert saved.height == 160
    assert saved.overview == "bio"


@pytest.mark.asyncio(loop_scope="function")
async def test_actor_scrape_second_phase_after_gender_learned(
    repo: Repository, hot: HotSettings, tmp_path: Path
) -> None:
    """性别 unknown 时被裁的站等第一段学到 female 后才查, 不与该段同时进行."""
    hot.actor_scraping.profile_sites = [SiteName.WIKIPEDIA, SiteName.MINNANO]
    hot.actor_scraping.image_sites = []
    actor_id = await _actor_id(repo, "Learned", gender=ActorGender.UNKNOWN)

    log: list[str] = []
    factory = _FakeFactory(
        {
            "wikipedia": _LoggedActorCrawler(
                "wikipedia", log, ActorMetadata(gender=ActorGender.FEMALE, overview="bio")
            ),
            "minnano": _LoggedActorCrawler("minnano", log, ActorMetadata(birthday="1990-05-06", height=158)),
        }
    )
    handler = ActorScrapeHandler(repo, factory, AsyncMock(), hot, web_client=None)

    task = Task(id=82, type=TaskType.ACTOR_SCRAPE, status=TaskStatus.RUNNING, payload={"actor_id": actor_id})
    rec = Recorder.begin(tmp_path, task, hot)
    try:
        result = await handler.handle(ActorScrapePayload(actor_id=actor_id))
        assert result.success
        # 第二段发起前同步调度顺序, 否则任务的站点明细缺第二段.
        assert rec.summary.sites_queried == ["wikipedia", "minnano"]
        assert result.result is not None
        assert [row.site for row in result.result.outcomes] == ["wikipedia", "minnano"]
    finally:
        rec.close()

    assert log == ["start:wikipedia", "end:wikipedia", "start:minnano", "end:minnano"]
    saved = await repo.get_actor(actor_id)
    assert saved is not None
    assert saved.gender == ActorGender.FEMALE
    assert saved.overview == "bio"
    assert saved.birthday == "1990-05-06"
    assert saved.height == 158


@pytest.mark.asyncio(loop_scope="function")
async def test_actor_scrape_second_phase_reuses_raw_snapshot(repo: Repository, hot: HotSettings) -> None:
    """暂缓站随学到的性别进入第二段时读 raw 快照, 不发请求."""
    hot.actor_scraping.cache_max_age_days = 0  # 这条测的是缓存复用, 不是快照时效 (没有取得时间的快照按过期算)
    hot.actor_scraping.profile_sites = [SiteName.WIKIPEDIA, SiteName.MINNANO]
    hot.actor_scraping.image_sites = [SiteName.GFRIENDS]
    actor_id = await _actor_id(repo, "Cached", gender=ActorGender.UNKNOWN)
    actor = await repo.get_actor(actor_id)
    assert actor is not None
    actor.raw = {
        "minnano": {"name": "Cached", "birthday": "1991-02-03"},
        "gfriends": {"name": "Cached", "image_urls": ["https://img.example/cached.jpg"]},
    }
    await repo.save_actor(actor)

    minnano = _FakeActorCrawler({})
    gfriends = _FakeActorCrawler({})
    factory = _FakeFactory(
        {
            "wikipedia": _FakeActorCrawler({"Cached": ActorMetadata(gender=ActorGender.FEMALE, overview="bio")}),
            "minnano": minnano,
            "gfriends": gfriends,
        }
    )
    handler = ActorScrapeHandler(repo, factory, AsyncMock(), hot, web_client=None)

    result = await handler.handle(ActorScrapePayload(actor_id=actor_id, use_cache={CacheKind.metadata}))

    assert result.success
    assert minnano.calls == []
    assert gfriends.calls == []
    saved = await repo.get_actor(actor_id)
    assert saved is not None
    assert saved.gender == ActorGender.FEMALE
    assert saved.birthday == "1991-02-03"
    assert saved.image_urls == ["https://img.example/cached.jpg"]


@pytest.mark.asyncio(loop_scope="function")
@pytest.mark.parametrize(
    ("desc", "hit_name", "reason", "expected_calls", "expected_height", "expected_outcome", "expected_reason"),
    [
        (
            "查找名未命中 (not_found) 继续下一个名",
            "古名2",
            FailureReason.NOT_FOUND,
            ["Canon", "古名1", "古名2"],
            170,
            SiteOutcomeKind.OK,
            None,
        ),
        (
            "站点无元数据 (no_usable_metadata) 同样继续下一个名",
            "古名2",
            FailureReason.NO_USABLE_METADATA,
            ["Canon", "古名1", "古名2"],
            170,
            SiteOutcomeKind.OK,
            None,
        ),
        (
            "站点级故障 (ip_banned) 立即中止本站, 不逐名重试",
            "古名2",
            FailureReason.IP_BANNED,
            ["Canon"],
            None,
            SiteOutcomeKind.FAILED,
            FailureReason.IP_BANNED,
        ),
        (
            "全部查找名都未命中时上报最后一个失败",
            "__never__",
            FailureReason.NOT_FOUND,
            ["Canon", "古名1", "古名2"],
            None,
            SiteOutcomeKind.FAILED,
            FailureReason.NOT_FOUND,
        ),
    ],
    ids=["lookup_miss_continues", "empty_result_continues", "site_failure_aborts", "all_names_miss"],
)
async def test_actor_scrape_lookup_name_retry_policy(
    repo: Repository,
    hot: HotSettings,
    tmp_path: Path,
    desc: str,
    hit_name: str,
    reason: FailureReason,
    expected_calls: list[str],
    expected_height: int | None,
    expected_outcome: SiteOutcomeKind,
    expected_reason: FailureReason | None,
) -> None:
    hot.actor_scraping.profile_sites = [SiteName.MINNANO]
    hot.actor_scraping.image_sites = []
    actor_id = await _actor_id(repo, "Canon")
    actor = await repo.get_actor(actor_id)
    assert actor is not None
    await repo.save_actor(actor, aliases=["古名1", "古名2"])

    crawler = _ScriptedActorCrawler(hit_name, ActorMetadata(name=hit_name, height=170), reason)
    handler = ActorScrapeHandler(repo, _FakeFactory({"minnano": crawler}), AsyncMock(), hot, web_client=None)

    task = Task(id=81, type=TaskType.ACTOR_SCRAPE, status=TaskStatus.RUNNING, payload={"actor_id": actor_id})
    rec = Recorder.begin(tmp_path, task, hot)
    try:
        result = await handler.handle(ActorScrapePayload(actor_id=actor_id, use_cache=set()))
        assert result.success
        assert crawler.calls == expected_calls
        assert rec.summary.outcomes["minnano"].outcome is expected_outcome
        assert rec.summary.outcomes["minnano"].reason == expected_reason
    finally:
        rec.close()

    saved = await repo.get_actor(actor_id)
    assert saved is not None
    assert saved.height == expected_height


@pytest.mark.asyncio(loop_scope="function")
async def test_actor_scrape_reports_determinate_progress(repo: Repository, hot: HotSettings) -> None:
    """分母取暂缓站的上限并恒定, current 单调且终态满格; 学到的性别使暂缓站仍不可用时不查."""
    hot.actor_scraping.profile_sites = [SiteName.WIKIPEDIA, SiteName.MINNANO]
    hot.actor_scraping.image_sites = [SiteName.GFRIENDS]
    actor_id = await _actor_id(repo, "Progressed", gender=ActorGender.UNKNOWN)

    minnano = _FakeActorCrawler({"Progressed": ActorMetadata(birthday="1990-01-01")})
    gfriends = _FakeActorCrawler({"Progressed": ActorMetadata(image_urls=["https://x/y.jpg"])})
    factory = _FakeFactory(
        {
            "wikipedia": _FakeActorCrawler({"Progressed": ActorMetadata(gender=ActorGender.MALE, overview="bio")}),
            "minnano": minnano,
            "gfriends": gfriends,
        }
    )
    handler = ActorScrapeHandler(repo, factory, AsyncMock(), hot, web_client=None)
    events: list[tuple[int, int, str]] = []

    async def capture(current: int, total: int, message: str = "") -> None:
        events.append((current, total, message))

    handler.set_progress_callback(capture)
    result = await handler.handle(ActorScrapePayload(actor_id=actor_id, use_cache=set()))

    assert result.success
    assert minnano.calls == []
    assert gfriends.calls == []
    # 分母 = 第一段 1 站 + 暂缓 2 站 + 图片与保存 2 步; 只按已查站计数会得到 3.
    assert {total for _, total, _ in events} == {5}
    assert events[-1] == (5, 5, "saved")
    assert [current for current, _, _ in events] == sorted(current for current, _, _ in events)


@pytest.mark.asyncio(loop_scope="function")
async def test_actor_scrape_enqueues_media_server_push(repo: Repository, hot: HotSettings) -> None:
    """刮削成功后按开关与配置产生一个低优先级后继."""
    hot.actor_scraping.auto_push = True
    hot.media_server = MediaServerConfig(url="http://media.local:8096", api_key="key")
    actor_id = await _actor_id(repo, "Pushed")
    factory = _FakeFactory(
        {
            "minnano": _FakeActorCrawler({"Pushed": ActorMetadata(name="Pushed", overview="bio")}),
            "gfriends": _FakeActorCrawler({}),
        }
    )
    handler = ActorScrapeHandler(repo, factory, AsyncMock(), hot, web_client=None)

    result = await handler.handle(ActorScrapePayload(actor_id=actor_id))

    assert result.success
    assert len(result.followups) == 1
    followup = result.followups[0]
    assert followup.key == f"actor-push:{actor_id}"
    assert followup.task_type is TaskType.ACTOR_PUSH
    assert followup.priority == -1
    assert ActorPushPayload.model_validate(followup.payload).actor_ids == [actor_id]


@pytest.mark.asyncio(loop_scope="function")
async def test_actor_scrape_skips_push_when_unconfigured(repo: Repository, hot: HotSettings) -> None:
    """开了开关但没有媒体服务器配置时不留下必失败的后继."""
    hot.actor_scraping.auto_push = True
    actor_id = await _actor_id(repo, "Unconfigured")
    factory = _FakeFactory(
        {
            "minnano": _FakeActorCrawler({"Unconfigured": ActorMetadata(name="Unconfigured", overview="bio")}),
            "gfriends": _FakeActorCrawler({}),
        }
    )
    handler = ActorScrapeHandler(repo, factory, AsyncMock(), hot, web_client=None)

    result = await handler.handle(ActorScrapePayload(actor_id=actor_id))

    assert result.success
    assert result.followups == []


@pytest.mark.asyncio(loop_scope="function")
async def test_download_images_switch_decides_avatar_download(repo: Repository, hot: HotSettings) -> None:
    """actor_scraping.download_images: 开则刮完预下载头像, 关则不请求资源存储 (image_urls 仍写入演员)."""
    acquired: dict[bool, int] = {}
    for enabled in (True, False):
        hot.actor_scraping.download_images = enabled
        actor_id = await _actor_id(repo, f"Avatar{enabled}")
        name = f"Avatar{enabled}"
        factory = _FakeFactory(
            {
                "minnano": _FakeActorCrawler({name: ActorMetadata(name=name, overview="bio")}),
                "gfriends": _FakeActorCrawler(
                    {name: ActorMetadata(name=name, image_urls=["https://img.example/a.jpg"])}
                ),
            }
        )
        resource_store = AsyncMock()
        handler = ActorScrapeHandler(repo, factory, resource_store, hot, web_client=cast("WebClient", AsyncMock()))

        result = await handler.handle(ActorScrapePayload(actor_id=actor_id, use_cache=set()))

        assert result.success
        saved = await repo.get_actor(actor_id)
        assert saved is not None and saved.image_urls == ["https://img.example/a.jpg"]
        acquired[enabled] = resource_store.acquire.await_count
    assert acquired[True] > 0
    assert acquired[False] == 0


@pytest.mark.asyncio(loop_scope="function")
async def test_auto_push_switch_decides_push_followup(repo: Repository, hot: HotSettings) -> None:
    """actor_scraping.auto_push: 媒体服务器已配置时, 开则产生推送后继, 关则不产生."""
    hot.media_server = MediaServerConfig(url="http://media.local:8096", api_key="key")
    followups: dict[bool, list[TaskType]] = {}
    for enabled in (True, False):
        hot.actor_scraping.auto_push = enabled
        name = f"Push{enabled}"
        actor_id = await _actor_id(repo, name)
        factory = _FakeFactory(
            {
                "minnano": _FakeActorCrawler({name: ActorMetadata(name=name, overview="bio")}),
                "gfriends": _FakeActorCrawler({}),
            }
        )
        handler = ActorScrapeHandler(repo, factory, AsyncMock(), hot, web_client=None)

        result = await handler.handle(ActorScrapePayload(actor_id=actor_id))

        assert result.success
        followups[enabled] = [f.task_type for f in result.followups]
    assert followups == {True: [TaskType.ACTOR_PUSH], False: []}


@pytest.mark.asyncio(loop_scope="function")
async def test_actor_scrape_blind_release_without_library_films_is_held(repo: Repository, hot: HotSettings) -> None:
    """库里该演员没有影片可对 (核对不了): 即使页面给了番号也按未经身份核对处理, 不回填性别."""
    hot.actor_scraping.profile_sites = [SiteName.AVBASE, SiteName.SOUGOUWIKI]
    hot.actor_scraping.image_sites = []
    actor_id = await _actor_id(repo, "NoFilmsD", gender=ActorGender.UNKNOWN)
    async with repo._write_session() as session:
        from sqlalchemy import delete

        from amane.db.models import MetadataActor

        await session.exec(delete(MetadataActor))  # type: ignore[call-overload]
        await session.commit()
    factory = _FakeFactory(
        {
            "avbase": _FakeActorCrawler({}),
            "sougouwiki": _FakeActorCrawler(
                {"NoFilmsD": ActorMetadata(name="NoFilmsD", film_numbers=["XX-1"], overview="x")}
            ),
        }
    )
    handler = ActorScrapeHandler(repo, factory, AsyncMock(), hot, web_client=None)
    await handler.handle(ActorScrapePayload(actor_id=actor_id, use_cache=set()))
    saved = await repo.get_actor(actor_id)
    assert saved is not None
    assert saved.gender == ActorGender.UNKNOWN
    assert saved.raw["sougouwiki"]["identity_unchecked"] is True


@pytest.mark.asyncio(loop_scope="function")
async def test_actor_stale_failure_snapshot_is_retried_in_cache_mode(repo: Repository, hot: HotSettings) -> None:
    """因失败标旧的快照, 缓存模式也先重新请求一次: 请求不到退回旧快照 (保留内容、更新标记时间); 请求到了取代并清掉标记."""
    actor_id = await _actor_id(repo, "Retry")
    actor = await repo.get_actor(actor_id)
    assert actor is not None
    old_at = "2026-01-01T00:00:00+00:00"
    actor.raw = {"minnano": {"name": "Retry", "overview": "旧", "_stale": {"at": old_at, "reason": "login_required"}}}
    await repo.save_actor(actor)

    minnano = _FakeActorCrawler({})
    handler = ActorScrapeHandler(repo, _FakeFactory({"minnano": minnano}), AsyncMock(), hot, web_client=None)
    result = await handler.handle(ActorScrapePayload(actor_id=actor_id, use_cache={CacheKind.metadata}))
    assert result.success
    assert minnano.calls == ["Retry"]  # 缓存模式也重新请求了
    saved = await repo.get_actor(actor_id)
    assert saved is not None
    snap = saved.raw["minnano"]
    assert snap["overview"] == "旧"
    assert snap["_stale"]["at"] > old_at
    assert result.result is not None
    assert "minnano" in result.result.stale_sites

    # 刚试过: 失败原因的冷却期内缓存模式不再请求 (login_required 24 小时); 把 tried_at 拨到两天前才重试.
    calls = len(minnano.calls)
    await handler.handle(ActorScrapePayload(actor_id=actor_id, use_cache={CacheKind.metadata}))
    assert len(minnano.calls) == calls
    saved = await repo.get_actor(actor_id)
    assert saved is not None
    saved.raw = {
        **saved.raw,
        "minnano": {**saved.raw["minnano"], "_stale": {**saved.raw["minnano"]["_stale"], "tried_at": old_at}},
    }
    await repo.save_actor(saved)
    minnano._hits = {"Retry": ActorMetadata(name="Retry", overview="新")}
    result = await handler.handle(ActorScrapePayload(actor_id=actor_id, use_cache={CacheKind.metadata}))
    assert result.success
    saved = await repo.get_actor(actor_id)
    assert saved is not None
    assert saved.raw["minnano"]["overview"] == "新"
    assert "_stale" not in saved.raw["minnano"]


@pytest.mark.asyncio
async def test_actor_site_with_identity_marked_cooling_snapshot_is_skipped() -> None:
    """演员快照万一带了 _identity 又在失败冷却期内 (retry_decision -> skip): 不请求, 也不把旧快照当缓存用."""
    from datetime import UTC, datetime

    from amane.aggregate.stale import identity_mark
    from amane.handlers.actor_scrape import _fetch_site

    class Never:
        calls = 0

        async def fetch(self, name):
            Never.calls += 1
            raise AssertionError("不应请求")

    now = datetime.now(UTC).isoformat()
    snap = {
        "name": "旧名",
        "overview": "可能是另一个人",
        "_identity": identity_mark("excluded", now),
        "_stale": {"reason": "timeout", "at": now, "tried_at": now},
    }
    found, hit = await _fetch_site(SiteName.MINNANO, Never(), ["旧名"], {"minnano": snap})  # type: ignore[arg-type]
    assert found is None and hit is False
    assert Never.calls == 0


@pytest.mark.asyncio(loop_scope="function")
async def test_a_partly_failed_actor_scrape_warns_with_site_and_reason(repo: Repository, hot: HotSettings) -> None:
    """Q492: 部分站点失败、任务照样完成时, 日志里有一条 WARNING 写站点和原因."""
    actor_id = await _actor_id(repo, "Alice")
    minnano = _FakeActorCrawler({"Alice": ActorMetadata(name="Alice", height=160)})
    gfriends = _ScriptedActorCrawler("nobody", ActorMetadata(name="nobody"), FailureReason.TIMEOUT)
    factory = _FakeFactory({"minnano": minnano, "gfriends": gfriends})
    handler = ActorScrapeHandler(repo, factory, AsyncMock(), hot, web_client=None)

    with capture_logs() as logs:
        result = await handler.handle(ActorScrapePayload(actor_id=actor_id))

    assert result.success and result.result is not None
    assert result.result.failed_sites == ["gfriends"]
    (warned,) = [e for e in logs if e["event"] == "actor scrape completed with failures"]
    assert warned["log_level"] == "warning"
    assert list(warned["sites"]) == ["gfriends"]

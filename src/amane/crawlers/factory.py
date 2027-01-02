from __future__ import annotations

from collections.abc import Awaitable, Callable, Mapping, Sequence
from pathlib import Path
from typing import TYPE_CHECKING

import structlog

from ..crawlers.models import FetchOptions, MediaMetadata, SearchQuery
from ..enums import SiteName
from ..net.connectivity import ConnectivityOutcome, SkipReason, probe_get
from ..plugins.api import FilmSourceProvider, PluginContext
from ..plugins.manager import PluginManager
from ..plugins.models import PluginConfig, SourceDescriptor
from .actor import ActorFetcher, AvLeagueActorCrawler, GFriendsActorCrawler, actor_registry
from .base import Crawler
from .registry import registry
from .series import SeriesCatalogSource
from .sites import DmmCrawler, LocalNfoCrawler, MGStageCrawler, MinnanoFilmCrawler, R18DevCrawler, WaybackDmmCrawler

if TYPE_CHECKING:
    from collections.abc import Iterable

    from ..aggregate import CrawlerLike
    from ..config import SiteConfig
    from ..parsing.generated_tags import NfoTagRules
    from .actor import ActorCrawler
    from .connectivity import ConnectivityProbe
    from .http import HttpClient
    from .minnano_reuse import MinnanoReuse
    from .r18dev import R18Database

logger = structlog.get_logger()


def _profile_urls(cls: type[Crawler] | type[ActorCrawler]) -> list[str]:  # (fork)
    profile = cls.profile()
    return [profile.base_url, *profile.urls]


class _PluginProviderAdapter(FilmSourceProvider):
    """Validate plugin fetch results as MediaMetadata; errors bubble to invoke_source."""

    def __init__(
        self,
        provider: FilmSourceProvider,
        *,
        http_client: HttpClient,
        descriptor: SourceDescriptor | None = None,
    ) -> None:
        self._provider = provider
        self._http = http_client
        self._descriptor = descriptor

    async def fetch(self, query: SearchQuery, options: FetchOptions | None = None) -> MediaMetadata | None:
        # 插件一个 ``fetch`` 里检索与取详情页混在一起, 适配器分不出哪一次是详情页; D1 = a (只存影片详情页, 搜索页不存) 下宁可不截,
        # 插件来源的观测只有快照与尝试, 没有原文页.
        result = await self._provider.fetch(query, options)
        if result is None or isinstance(result, MediaMetadata):
            return result
        return MediaMetadata.model_validate(result)

    async def check_connectivity(self) -> ConnectivityOutcome:
        """插件可自定探测入口; 未声明 (``None``) 时按 descriptor 的首个 URL 探测."""
        outcome = await self._provider.check_connectivity()
        if outcome is not None:
            return outcome
        urls = self._descriptor.urls if self._descriptor is not None else ()
        if not urls:
            return ConnectivityOutcome.skipped(SkipReason.NO_URL)
        return await probe_get(self._http.web_client, urls[0])


if TYPE_CHECKING:
    # 结构性协议没有运行期检查: 在此静态断言适配器满足工厂下游声明的协议.
    _adapter_crawler_like: type[CrawlerLike] = _PluginProviderAdapter
    _adapter_connectivity_probe: type[ConnectivityProbe] = _PluginProviderAdapter


class CrawlerFactory:
    """延迟创建并缓存爬虫. 全部共用一个 HttpClient.

    SiteConfig 在构造期注入; 热重载时工厂与缓存实例一并重建.
    R18Database 为会话级, 不随热重载重建.
    """

    def __init__(
        self,
        http_client: HttpClient,
        site_configs: Mapping[str | SiteName, SiteConfig] | None = None,
        r18_db: R18Database | None = None,
        *,
        data_dir: Path | None = None,
        gfriends_repo: str | None = None,
        plugin_manager: PluginManager | None = None,
        plugin_configs: dict[str, PluginConfig] | None = None,
        nfo_tag_rules: Sequence[NfoTagRules] = (),
        minnano_reuse: MinnanoReuse | None = None,  # (fork) minnano 已抓过的演员页不再重抓
        catalog_mono_cids: Callable[[str], Awaitable[list[str]]] | None = None,  # (fork) 系列清单的 DMM DVD 编号
    ):
        self._http = http_client
        self._site_configs: dict[str, SiteConfig] = {str(k): v for k, v in (site_configs or {}).items()}
        self._r18_db = r18_db
        self._data_dir = data_dir
        self._gfriends_repo = gfriends_repo
        self._plugin_manager = plugin_manager
        self._plugin_configs = plugin_configs or {}
        self._nfo_tag_rules = nfo_tag_rules  # (fork)
        self._minnano_reuse = minnano_reuse
        self._catalog_mono_cids = catalog_mono_cids
        self._instances: dict[str, Crawler | FilmSourceProvider] = {}
        self._actor_instances: dict[str, ActorCrawler] = {}

    @property  # (fork)
    def r18_db(self) -> R18Database | None:
        """r18dev 本地库 (未配置为 None); 给查重取人名读音."""
        return self._r18_db

    async def get(self, name: str) -> Crawler | FilmSourceProvider | None:
        """内置来源与插件来源共用一份实例缓存; 分派只在此处, 下游只依赖结构性协议."""
        cached = self._instances.get(name)
        if cached is not None:
            return cached

        cls = registry.get(name)
        if cls is not None:
            site_config = self._site_configs.get(name)
            profile = cls.profile()  # (fork)
            client = self._http.for_source(
                name,
                site_config,
                _profile_urls(cls),
                profile.login_probe,
                needs_browser=profile.needs_browser,
                solver_only=profile.solver_only,
            )
            # R18DevCrawler 额外注入只读 DB.
            if cls is R18DevCrawler:
                instance: Crawler = R18DevCrawler(
                    client=client, config=site_config, db=self._r18_db, data_dir=self._data_dir
                )
            elif cls is DmmCrawler:
                # 检索结果里没有实体版时按 r18 镜像的 dvd_id 对应关系找通販页 (Q105).
                instance = DmmCrawler(
                    client=client, config=site_config, r18_db=self._r18_db, catalog_mono_cids=self._catalog_mono_cids
                )
            elif cls is WaybackDmmCrawler:  # (fork) 存档网址的 cid 先按 r18 镜像的对应关系取
                instance = WaybackDmmCrawler(client=client, config=site_config, r18_db=self._r18_db)
            elif cls is LocalNfoCrawler:
                instance = LocalNfoCrawler(client=client, config=site_config, tag_rules=self._nfo_tag_rules)
            elif cls is MinnanoFilmCrawler:  # (fork)
                instance = MinnanoFilmCrawler(client=client, config=site_config, reuse=self._minnano_reuse)
            else:
                instance = cls(client=client, config=site_config)
            self._instances[name] = instance
            return instance

        manager = self._plugin_manager
        if manager is None or not manager.has_film_plugin(name):
            logger.error("crawler not registered", name=name)
            return None
        return await self._get_plugin(manager, name)

    async def _get_plugin(self, manager: PluginManager, name: str) -> FilmSourceProvider | None:
        # 插件禁用返回 None; data_dir 缺失抛 RuntimeError.
        config = self._plugin_configs.get(name, PluginConfig())
        if not config.enabled:
            logger.info("source plugin disabled", source=name)
            return None
        if self._data_dir is None:
            raise RuntimeError("data_dir is required for source plugins")
        plugin_dir = self._data_dir / "plugins" / name
        plugin_dir.mkdir(parents=True, exist_ok=True)
        provider = manager.build_plugin_provider(
            name,
            context=PluginContext(
                source_id=name,
                http_client=self._http,
                web_client=self._http.web_client,
                data_dir=plugin_dir,
            ),
            config=config,
        )
        adapter = _PluginProviderAdapter(
            provider,
            http_client=self._http,
            descriptor=manager.descriptor(name),
        )
        self._instances[name] = adapter
        return adapter

    async def get_series_source(self) -> SeriesCatalogSource:
        """系列补全的来源; 复用内置 DMM 爬虫实例 (同一份限速、代理与站点配置)."""
        dmm = await self.get(SiteName.DMM)
        if not isinstance(dmm, DmmCrawler):
            raise RuntimeError("DMM 爬虫不可用")
        mgstage = await self.get(SiteName.MGSTAGE)  # (fork) 系列一览也并入 MGStage 的
        return SeriesCatalogSource(dmm, self._r18_db, mgstage if isinstance(mgstage, MGStageCrawler) else None)

    async def get_crawlers(self, names: Iterable[str]) -> dict[str, CrawlerLike]:
        result: dict[str, CrawlerLike] = {}
        for name in names:
            try:
                crawler = await self.get(name)
            except Exception:
                logger.exception("crawler construction failed", name=name)
                crawler = None
            if crawler is not None:
                result[name] = crawler
        return result

    async def get_actor(self, name: str) -> ActorCrawler | None:
        if name in self._actor_instances:
            return self._actor_instances[name]

        cls = actor_registry.get(name)
        if cls is None:
            logger.error("actor crawler not registered", name=name)
            return None

        site_config = self._site_configs.get(name)
        # 与影片爬虫同一套: profile 声明的已知过盾 (needs_browser) 与登录探测一并带上, 遇盾升级浏览器后端、
        # 年龄确认 / 登录 cookie 的处理都复用 HttpClient, 演员路径不另写一套.
        profile = cls.profile()  # (fork)
        client = self._http.for_source(
            name,
            site_config,
            _profile_urls(cls),
            profile.login_probe,
            needs_browser=profile.needs_browser,
            solver_only=profile.solver_only,
        )
        if cls is GFriendsActorCrawler:
            instance: ActorCrawler = GFriendsActorCrawler(
                client=client,
                config=site_config,
                data_dir=self._data_dir,
                repo_url=self._gfriends_repo,
            )
        elif cls is AvLeagueActorCrawler:  # (fork) 演员名单存在数据目录
            instance = AvLeagueActorCrawler(client, site_config, data_dir=self._data_dir)
        else:
            instance = cls(client=client, config=site_config)
        self._actor_instances[name] = instance
        return instance

    async def get_actor_crawlers(self, names: Iterable[str]) -> dict[str, ActorFetcher]:
        result: dict[str, ActorFetcher] = {}
        for name in names:
            crawler = await self.get_actor(name)
            if crawler is not None:
                result[name] = crawler
        return result

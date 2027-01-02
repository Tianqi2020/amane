"""经 ``app.state.runtime`` / ``RuntimeDep`` 注入. ``apply_rebuild()`` 在 HotSettings 变更时重建依赖热配置的对象."""

import asyncio
import contextvars
import logging
from contextlib import nullcontext, suppress
from dataclasses import dataclass, field
from datetime import UTC, datetime
from functools import partial
from pathlib import Path
from typing import TYPE_CHECKING, Any

import httpx2 as httpx
import structlog

from .. import failures  # (fork)
from ..account_keys import split_account_key  # (fork) 多账号
from ..aggregate import tunables  # (fork)
from ..aggregate.reconcile import FieldValue
from ..cloud115.jobs.service import JobService  # (fork)
from ..cloud115.repack.service import RepackService  # (fork)
from ..concurrency.detached import LingeringWrites, SharedReads  # (fork)
from ..concurrency.single_run import SingleRun  # (fork)
from ..config import NfoConfig, R18Config, RatingConfig, VideoInfoConfig
from ..config.manager import TranslationProvider  # (fork, Q586)
from ..crawlers import actor_registry, registry
from ..crawlers.base import CrawlerProfile
from ..crawlers.factory import CrawlerFactory
from ..crawlers.http import HttpClient
from ..crawlers.minnano_reuse import MinnanoReuse  # (fork)
from ..crawlers.r18dev import R18Database
from ..crawlers.r18dev.readings import R18ReadingSource
from ..crawlers.solver_gate import SolverClearanceGate  # (fork)
from ..db.models import TaskType
from ..downloads.service import DownloadService  # (fork)
from ..enums import MetadataField, SiteName
from ..forum.hub import ForumHub  # (fork)
from ..handlers import (
    ActorDupMergeHandler,
    ActorOverviewTranslateHandler,
    ActorPushHandler,
    ActorScrapeHandler,
    CleanupHandler,
    Cloud115ApplyHandler,  # (fork)
    Cloud115ScanHandler,  # (fork)
    CompilationSyncHandler,  # (fork)
    DeleteHandler,
    DiscardDataPackHandler,
    DiscardHandler,
    DiscardMovieNfoHandler,
    DiscardRestoreHandler,
    FacetDedupHandler,
    FacetNamesSyncHandler,
    FileMarksHandler,  # (fork)
    ForumSearchHandler,  # (fork)
    GenreCanonicalizeHandler,
    JavlibrarySyncHandler,  # (fork)
    JavlibraryWantHandler,  # (fork)
    LegacyCleanupHandler,
    LegacyCleanupStore,
    LibraryTaskLocks,
    LineageBackfillHandler,
    NameLocalizeHandler,  # (fork)
    NfoFieldSyncHandler,
    NfoTagRepairHandler,
    OrganizeHandler,
    OutputsCheckHandler,
    OutputsStaleCheckHandler,
    PerformerFlagRecomputeHandler,  # (fork)
    PerformerFlagSyncHandler,  # (fork)
    PosterUpscaleHandler,
    R18ImportHandler,
    R18RollbackHandler,  # (fork)
    RecomputeHandler,
    RefreshHandler,
    RescrapeHandler,
    ReviewRejudgeHandler,  # (fork)
    ScanInvalidHandler,
    ScrapeHandler,
    SemanticBenchmarkHandler,
    SemanticIndexHandler,
    SeriesKindClassifier,
    SeriesRefreshHandler,
    SourceGapScanHandler,
    SourcesBackfillHandler,
    SourcesPagesCheckHandler,
    TagTranslateLeftoverHandler,
    TagTranslationRepairHandler,
    TestModeUndoHandler,
    TranscodeReplaceHandler,  # (fork)
    UpscaleHandler,
    VideoInfoBackfillHandler,
    backfill_run,  # (fork)
)
from ..handlers.duration_review import check_durations
from ..handlers.facet_rule_rerun import FacetRuleRerun  # (fork)
from ..handlers.performer_flag_sync import PENDING_FILENAME  # (fork)
from ..handlers.recompute_pool import WorkerEntry  # (fork)
from ..handlers.series_cover_rescue import SeriesCoverRescue  # (fork)
from ..javlibrary_sync.evidence import DeletedArchive  # (fork)
from ..library import InventoryStore
from ..library.journal import get_journal
from ..lineage.cast_backfill import CastBackfill  # (fork)
from ..lineage.store import LineageStore
from ..llm import TranslationCache, TranslationCoalescer, build_translator
from ..llm.adjudicator import ClaudeCliAdjudicator, LLMAdjudicator, build_adjudicator
from ..llm.availability import translation_gate
from ..llm.claude_cli import build_cli_client
from ..llm.facet_dedup import build_facet_grouper
from ..llm.fallback import FallbackEvent  # (fork)
from ..llm.genre_judge import build_genre_judge
from ..llm.router import ModelRouter, uses_cli
from ..llm.rulings import RulingStore
from ..llm.series_kind import build_series_kind_judge
from ..media.series_catalog_cache import SERIES_CATALOG_DIRNAME, SeriesCatalogImageCache
from ..media.watermarks import user_watermark_dir
from ..net.anon_wall import anon_walls
from ..net.backends import (  # (fork)
    clearance_download_sites,
    fresh_session_scopes,
    loopback_proxy_skip_scopes,
    persisted_clearance_scopes,
    solver_warmup_urls,
)
from ..net.browser import BrowserPool
from ..net.bucket_stats import BUCKET_STATS_KEY, BucketStats  # (fork) 限速桶统计
from ..net.clearance_store import CLEARANCE_FILE, ClearanceStore  # (fork)
from ..net.cookie_import import registered_domain
from ..net.corner_window import CornerWindowBackend, CornerWindowSettings
from ..net.host_exclusive import HostExclusive
from ..net.http import RateLimiters, WebClient, site_proxy_overrides
from ..net.limiter_book import LIMITER_BOOK_KEY, LimiterBook  # (fork)
from ..net.login_window import LoginWindowManager
from ..net.proxied_egress import site_domains  # (fork) 经代理的站点域名不按本机解析判内网
from ..net.proxy_pool import ExitHealth  # (fork) 代理池
from ..net.rate_headers import RATE_HEADERS_KEY, RateHeaderTracker, apply_rate_settings  # (fork) 按响应头限速
from ..net.site_session import SessionStore, SettingsChanged
from ..net.surfshark_exits import build_exit_router  # (fork) 代理池与 Surfshark 节点
from ..observability import (
    get_task_id,  # (fork)
    note_interrupted,
)
from ..observability.logging import apply_debug_modules
from ..playback import PlaybackFactory, PlaybackState
from ..plugins.manager import PluginManager
from ..plugins.packaging import install_plugin_path, install_plugin_zip, uninstall_plugin_tree
from ..scheduler.orphan_sweep import request_on_groups  # (fork)
from ..scheduler.outputs_stale_auto import OutputsStaleAuto  # (fork)
from ..scheduler.post_batch_dedup import PostBatchDedup, settled_hooks  # (fork)
from ..scheduler.worker import MAIN_LOOP_STOP_TIMEOUT, REQUEUE_ON_SHUTDOWN, AsyncWorker
from ..semantic import SemanticService
from ..sources import RawPageStore, SourcesStore
from ..sources.purge import SourcesPurger
from ..transcode.replace import ReplaceBoard  # (fork)
from .alerts import AlertBoard, corner_pending_listener, refresh_dependency_alerts
from .data_usage_last import LastResources  # (fork)
from .task_log_usage import TaskLogUsageCache  # (fork)

if TYPE_CHECKING:
    from collections.abc import Callable, Sequence

    from ..agent import AgentService
    from ..api.models.cloud115 import Cloud115Status  # (fork)
    from ..api.ui_session import UiSessionService  # (fork)
    from ..api.unattended import UnattendedService  # (fork)
    from ..compilation.sound.service import SoundService
    from ..config import BrowserConfig, ConfigManager, HotSettings, SiteConfig
    from ..config.manager import SiteAccount  # (fork)
    from ..connections.checks import ConnectionChecker
    from ..db.embeddings import EmbeddingStore
    from ..db.repository import Repository
    from ..dependencies.service import DependencyService
    from ..events import EventBus
    from ..handlers.actor_retry import ActorRetryScheduler
    from ..handlers.budget_retry import BudgetRetryScheduler
    from ..handlers.cooldown_retry import CooldownRetryScheduler
    from ..handlers.hot_source import HotSource
    from ..handlers.protocol import TaskHandler
    from ..handlers.rescue_backoff import RescueBackoffScheduler
    from ..handlers.review_retry import ReviewRetryService
    from ..llm import Translator
    from ..llm.adjudicator import ConflictAdjudicator
    from ..llm.local_service import LocalServiceManager
    from ..llm.service_guard import TranslationServiceGuard
    from ..media import ResourceStore
    from ..release import ReleaseChecker
    from ..scheduler.feeds import FeedService
    from ..scheduler.service import WatcherService
    from ..transcode.service import TranscodeService
    from .data_usage.models import DataUsagePart
    from .data_usage.scan import SharedScan
    from .proxy_failure_cache import ProxyFailureCache

logger = structlog.get_logger()


PROXY_DOWNLOAD_CONCURRENCY = 16
"""``GET /resources/proxy`` 的并发上限. 每个请求都起一次出站下载, 该端点由用户点击触发, 需要端点级上限."""

REBUILD_INERT_SECTIONS = {"logging", "test_mode", "library_defaults", "sources", "backup"}
"""改动即时生效 (见 ``_apply_instant_settings``) 或只被 API 层读取的热配置分区: 只改它们不重建 worker 与网络栈."""


@dataclass
class NetworkStack:
    """limiters → web_client → http_client → factory 的一次构造结果."""

    web_client: WebClient
    http_client: HttpClient
    factory: CrawlerFactory
    browser: BrowserPool
    sessions: SessionStore
    exit_health: ExitHealth  # (fork) 代理池的冷却记录, 会话级


def bind_hot_readers(repo: Repository, config: ConfigManager) -> None:
    """(fork) 规则判定要读的设置接到仓库与纯函数模块上 (每次现读热配置). 启动时排规则重跑、起 worker 之前就要挂好."""
    repo.set_repost_gap(lambda: config.hot.actor_scraping.repost_gap_days)
    repo.set_period_gap(lambda: config.hot.actor_scraping.name_period_gap_days)
    repo.set_actor_rules(lambda: config.hot.actor_scraping)
    tunables.bind(lambda: config.hot)  # 纯函数模块里的可调数值


def build_network_stack(
    hot: HotSettings,
    r18_db: R18Database | None = None,
    *,
    data_dir: Path | None = None,
    plugin_manager: PluginManager | None = None,
    browser: BrowserPool | None = None,
    sessions: SessionStore | None = None,
    exit_health: ExitHealth | None = None,  # (fork) 代理池: 热重载时传入同一实例, 冷却记录跨重建保留
    repo: Repository | None = None,  # (fork) minnano 兜底来源复用已抓过的演员页 (找演员与演员页网址); 不传 = 不复用
    on_corner_pending: Callable[[str, bool], None] | None = None,  # (fork) 角落小窗等确认开窗 -> 告警栏
) -> NetworkStack:
    """bootstrap 与热重载共用. r18_db 为会话级只读引擎, 热重载时复用同一实例, 不随配置重建.

    ``browser`` 由热重载传入未变化的浏览器池以保留已解决的会话; 复用时就地同步新的 HTTP 通道
    (solver 经它出站). 不传则按当前配置构造.
    """
    site_urls: dict[str, list[str]] = {}
    site_asset_domains: dict[str, set[str]] = {}
    referer_hosts: set[str] = set()
    login_names: dict[str, frozenset[str]] = {}
    site_config = hot.scraping.site_config

    def _register_site(site: str, profile: CrawlerProfile) -> None:
        # 双料站的影片与演员爬虫可以有不同入口 (theporndb 影片走 REST 主机、演员走 GraphQL 主机),
        # 两者都要限速, 因此合并而不是覆盖.
        urls = [*site_urls.get(site, []), *profile.urls, profile.base_url]
        site_urls[site] = list(dict.fromkeys(urls))
        if profile.login_probe is not None and profile.login_probe.login_cookie_names:
            login_names[site] = frozenset({*login_names.get(site, ()), *profile.login_probe.login_cookie_names})
        if profile.asset_domains:
            site_asset_domains.setdefault(site, set()).update(profile.asset_domains)
        if not profile.same_origin_referer:
            return
        # 用户配置的镜像域同样纳入, 否则图片仍按裸请求发出.
        configured = site_config.get(site)
        for raw in (configured.base_url if configured else None, *urls):
            host = httpx.URL(raw).host if raw else None
            if host is not None:
                referer_hosts.add(host)

    for site in registry.sites():
        crawler_cls = registry.get(site)
        if crawler_cls:
            _register_site(site, crawler_cls.profile())
    for name in actor_registry.sites():
        crawler_cls = actor_registry.get(name)
        if crawler_cls:
            _register_site(str(SiteName(name)), crawler_cls.profile())

    plugin_rates: dict[str, float | None] = {}
    if plugin_manager is not None:
        for descriptor in plugin_manager.descriptors():
            if descriptor.id not in site_urls:
                site_urls[descriptor.id] = list(descriptor.urls)
                plugin_rates[descriptor.id] = descriptor.rate_limit

    if exit_health is None:
        exit_health = ExitHealth()
    limiters = RateLimiters.from_config(
        hot.network.rate_limits,
        hot.scraping.site_config,
        site_urls,
        source_rates=plugin_rates,
        default_rate=hot.network.default_rate_limit,
        book=exit_health.extra(LIMITER_BOOK_KEY, LimiterBook),  # (fork) 跨设置重建共用同一份限速
    )
    # 站点会话 (回写的 cookie、登录熔断) 跨热重载保留; 不传时是一份不持久化的临时仓库 (观测脚本等).
    if sessions is None:
        sessions = SessionStore()
    sessions.sync(
        site_config,
        {site: _session_domains(urls, site_config.get(site)) for site, urls in site_urls.items()},
        login_names,
    )
    # (fork) 代理池: 不配置出口时为 None, WebClient 完全走原路径
    proxy_overrides = site_proxy_overrides(hot.scraping.site_config, site_urls, site_asset_domains)
    exit_router = build_exit_router(hot, site_urls, site_asset_domains, exit_health, limiters, proxy_overrides)
    sessions.exit_wait = exit_router.account_wait if exit_router is not None else None  # (fork) 多账号
    web_client = WebClient(
        proxy=hot.network.proxy,
        proxy_overrides=proxy_overrides,
        timeout=hot.network.timeout,
        max_retries=hot.network.max_retries,
        max_clients=hot.network.max_clients,
        limiters=limiters,
        same_origin_referer_hosts=frozenset(referer_hosts),
        sessions=sessions,
        tls_insecure_hosts=hot.network.tls_insecure_hosts,
        exit_router=exit_router,  # (fork)
        bucket_stats=exit_health.extra(BUCKET_STATS_KEY, BucketStats),  # (fork) 会话级, 跨热重载保留
        rate_headers=apply_rate_settings(exit_health.extra(RATE_HEADERS_KEY, RateHeaderTracker), hot.network),  # (fork)
        host_gate_actor_first=hot.network.host_gate_actor_first,
        gate_scope=exit_health,  # (fork) 主机门跨设置重建共用
        host_exclusive=exit_health.extra("host_exclusive", HostExclusive),  # (fork)
        challenge_rotations=hot.network.challenge_rotations,  # (fork)
        fingerprint_state=(data_dir / "fingerprints.json") if data_dir is not None else None,  # (fork)
        site_domains=site_domains(site_urls, site_asset_domains),  # (fork) 经代理时不按本机解析判内网的站点域名
    )
    if browser is None:
        corner: CornerWindowBackend | None = None
        if data_dir is not None and hot.network.browser.corner_window.enabled:
            # (fork) 角落小窗过盾 (JavLibrary 等): 用该站「登录窗口」的同一份浏览器资料 ``<data>/browser-profiles/<站>``
            corner = CornerWindowBackend(
                settings=CornerWindowSettings.from_config(hot.network.browser.corner_window),
                profile_dir_for=lambda site, base=data_dir: base / "browser-profiles" / site,
                on_pending=on_corner_pending,
            )
        browser = BrowserPool(
            default_backends=hot.network.browser.backend,
            solver_url=hot.network.browser.solver_url,
            proxy=hot.network.proxy,
            web_client=web_client,
            timeout_ms=hot.network.browser.timeout,
            bsk_path=hot.network.browser.bsk_path,
            solver_concurrency=hot.network.browser.solver_concurrency,
            solver_reuse_clearance=hot.network.browser.solver_reuse_clearance,
            solver_reuse_proxy=hot.network.browser.solver_reuse_proxy,
            challenge_reprobe_s=hot.network.browser.challenge_reprobe_minutes * 60.0,
            failure_pause_threshold=hot.network.browser.failure_pause_threshold,  # (fork, Q229)
            failure_pause_s=hot.network.browser.failure_pause_minutes * 60.0,  # (fork, Q229)
            failure_pause_max_s=hot.network.browser.failure_pause_max_minutes * 60.0,  # (fork)
            corner=corner,
            solver_fresh_session_scopes=fresh_session_scopes(),  # (fork)
            solver_loopback_proxy_skip_scopes=loopback_proxy_skip_scopes(),  # (fork)
            solver_warmup_urls=solver_warmup_urls(),  # (fork)
            clearance_store=ClearanceStore(data_dir / CLEARANCE_FILE, persisted_clearance_scopes())  # (fork)
            if data_dir is not None
            else None,
        )
    else:
        browser.rebind_web_client(web_client)
    http_client = HttpClient(
        web=web_client,
        browser=browser,
        browser_timeout=hot.network.browser.timeout,
        browser_required=browser.challenged_scopes,
        sessions=sessions,
    )
    web_client.clearance_gate = _clearance_gate(browser, http_client, hot)  # (fork)
    factory = CrawlerFactory(
        http_client,
        site_configs=hot.scraping.site_config,
        r18_db=r18_db,
        data_dir=data_dir,
        gfriends_repo=hot.actor_scraping.gfriends_repo,
        plugin_manager=plugin_manager,
        plugin_configs=hot.plugins,
        nfo_tag_rules=[hot.nfo.tags, NfoConfig().tags],
        catalog_mono_cids=(lambda n: repo.catalog_mono_content_ids(n)) if repo is not None else None,  # (fork)
        minnano_reuse=(  # (fork)
            MinnanoReuse(repo, days=hot.scraping.minnano_film_page_reuse_days)
            if repo is not None and hot.scraping.minnano_film_page_reuse_days > 0
            else None
        ),
    )

    return NetworkStack(
        web_client=web_client,
        http_client=http_client,
        factory=factory,
        browser=browser,
        sessions=sessions,
        exit_health=exit_health,  # (fork)
    )


def _clearance_gate(browser: BrowserPool, http_client: HttpClient, hot: HotSettings) -> SolverClearanceGate:
    """(fork) 图片也在质询后面的站: 下载走它取页面的那一路, 见 ``crawlers/solver_gate.py``."""
    configs = {str(site): config for site, config in hot.scraping.site_config.items()}
    sites = clearance_download_sites()
    urls = dict(sites.values())

    def view(scope: str) -> HttpClient:
        return http_client.for_source(scope, configs.get(scope), [urls[scope]], solver_only=True)

    return SolverClearanceGate(browser, sites, view)


def make_cookie_persister(
    config: ConfigManager,
) -> Callable[
    [str, dict[str, str], dict[str, float], tuple[dict[str, str], dict[str, float]] | None],
    tuple[dict[str, str], dict[str, float]] | None,
]:
    """会话 cookie 写回设置: 走 ``ConfigManager.update`` (校验、写 config.toml、换入热配置), 不触发重建.

    cookie 值是密钥字段, 经设置接口返回时照常遮蔽; 本函数与日志都不输出值. 写前核对设置里该站的 cookie 与 ``expected``
    (会话上次与设置对齐的内容) 一致, 不一致说明用户刚改过, 放弃写回 (``SettingsChanged``); 写后返回设置里实际存的值.
    站点默认的限速 / 并发值是否写进 toml 由 ``ConfigManager`` 按站点默认值判断, 这里整条目带回即可.
    """

    def persist(
        key: str,
        cookie: dict[str, str],
        expires: dict[str, float],
        expected: tuple[dict[str, str], dict[str, float]] | None,
    ) -> tuple[dict[str, str], dict[str, float]] | None:
        site, account = split_account_key(key)  # (fork) 多账号站的其他账号写回它自己那一项

        def saved() -> SiteConfig | SiteAccount | None:
            entry = config.hot.scraping.site_config.get(site)
            return entry.accounts.get(account) if entry is not None and account is not None else entry

        whole, current = config.hot.scraping.site_config.get(site), saved()
        if whole is None or current is None:
            return None
        if (
            expected is not None
            and (
                {k: str(v) for k, v in current.cookie.items()},
                dict(current.cookie_expires),
            )
            != expected
        ):
            raise SettingsChanged
        entry = {**whole.model_dump(mode="json")}
        (entry if account is None else entry["accounts"][account]).update(cookie=cookie, cookie_expires=expires)
        config.update({"scraping": {"site_config": {site: entry}}})
        stored = saved()
        if stored is None:
            return None
        return {k: str(v) for k, v in stored.cookie.items()}, dict(stored.cookie_expires)

    return persist


def _session_domains(urls: list[str], cfg: SiteConfig | None) -> frozenset[str]:
    """站点的注册域 (入口地址与配置的 ``base_url``): Set-Cookie 只回写给这些域上的请求."""
    hosts = [httpx.URL(u).host for u in (*urls, cfg.base_url if cfg else None) if u]
    return frozenset(registered_domain(h) for h in hosts if h)


def build_r18_db(r18: R18Config) -> R18Database | None:
    """从 r18 配置构建只读引擎. dsn 未配置或建连失败时返回 None (数据源静默禁用).

    引擎构造是同步的 (create_async_engine 仅初始化连接池, 不立即连接), 故可在 _rebuild() 内调用.
    """
    if not r18.enabled:
        return None
    try:
        return R18Database(
            r18.read_url(),
            # (fork) 读库超时、换库重试与连不上暂停
            connect_timeout=r18.connect_timeout,
            swap_retries=r18.swap_retries,
            breaker_failures=r18.breaker_failures,
            breaker_pause_minutes=r18.breaker_pause_minutes,
        )
    except Exception:
        structlog.get_logger().warning("r18 read engine not created", exc_info=True)
        return None


@dataclass(eq=False)
class R18Handle:
    """r18 引擎的所有权标记. 引擎对象本身仍以 ``R18Database`` 注入 factory / crawler."""

    engine: R18Database
    closed: bool = False


class LiveHotSource:
    """处理器在任务中途重取设置用的实时来源 (``handlers.hot_source.HotSource``).

    ``hot()`` 是配置管理器当前的热配置; 翻译器按其构造参数的指纹缓存, 参数没变就复用同一个 (译文缓存与并发合并
    本来就跨重建共享, 限速状态随之连续), 变了才新建; ``web_client()`` 是当前网络栈的那个, 由 ``AppRuntime._rebuild`` 更新.
    旧翻译器没有显式释放路径: 正在用它的任务自然用完, 之后随引用消失回收; 退役 worker 排空时只释放 r18 句柄与浏览器池.
    """

    def __init__(
        self,
        config: ConfigManager,
        *,
        translation_cache: TranslationCache | None = None,
        translation_coalescer: TranslationCoalescer | None = None,
        web_client: WebClient | None = None,
        ruling_store: RulingStore | None = None,  # (fork) 翻译换备用时记进 ``llm_calls``
    ) -> None:
        self._ruling_store = ruling_store
        self._config = config
        self._cache = translation_cache
        self._coalescer = translation_coalescer
        self._web_client = web_client
        self._translator_key: str | None = None
        self._translator: Translator | None = None

    def hot(self) -> HotSettings:
        return self._config.hot

    def translator(self) -> Translator | None:
        hot = self._config.hot
        # translate_fields 只决定翻哪些字段 (处理器每次现读), 不参与翻译器构造.
        key = f"{hot.llm.model_dump_json(exclude={'translate_fields'})}|{hot.network.proxy}"
        if hot.llm.provider == TranslationProvider.CLAUDE_CLI:  # (fork, Q586) 订阅方式另看 CLI 设置
            nfo = hot.nfo_import
            key += f"|{nfo.cli_path}|{nfo.cli_max_concurrency}|{nfo.cli_timeout}|{nfo.cli_workdir}"
        if key != self._translator_key:
            self._translator = build_hot_translator(hot, self._cache, self._coalescer, self._ruling_store)
            self._translator_key = key
        return self._translator

    def web_client(self) -> WebClient | None:
        return self._web_client

    def set_web_client(self, web_client: WebClient | None) -> None:
        self._web_client = web_client


def build_hot_translator(
    hot: HotSettings,
    cache: TranslationCache | None,
    coalescer: TranslationCoalescer | None,
    ruling_store: RulingStore | None = None,
) -> Translator | None:
    """未启用 / 缺密钥时为 None; 代理沿用 network.proxy; 缓存与并发合并状态是会话级, 由调用方传入同一实例.

    (fork) 换过备用型号的调用记进 ``ruling_store`` 的 ``llm_calls``."""

    async def log_fallback(event: FallbackEvent) -> None:
        if ruling_store is not None:
            with failures.watch("llm_call_log", "型号记录没写下"):
                await ruling_store.log_call(event, get_task_id())

    return build_translator(
        enabled=hot.llm.enabled,
        api_type=hot.llm.api_type,
        api_key=hot.llm.api_key,
        base_url=hot.llm.base_url,
        model=hot.llm.model,
        rate_limit=hot.llm.rate_limit,
        max_concurrency=hot.llm.max_concurrency,
        timeout=hot.llm.timeout,
        proxy=hot.network.proxy,
        system_prompt=hot.llm.system_prompt,
        field_prompts={MetadataField(field): prompt for field, prompt in hot.llm.field_prompts.items()},
        cache=cache,
        coalescer=coalescer,
        english_model=hot.llm.english_model,  # (fork)
        fallback_model=hot.llm.fallback_model,  # (fork)
        on_fallback=log_fallback,  # (fork)
        cli_client=build_cli_client(hot.nfo_import) if hot.llm.provider == TranslationProvider.CLAUDE_CLI else None,
        cli_model=hot.llm.cli_model,  # (fork, Q586)
    )


@dataclass(eq=False)
class RetiringWorker:
    """已退役、正在排空的 worker 及其使用的 r18 句柄与浏览器池."""

    worker: AsyncWorker
    r18: R18Handle | None
    browser: BrowserPool | None


def unavailable_sites_of(
    sessions: SessionStore | None, browser: BrowserPool | None, exit_health: ExitHealth | None = None
) -> set[str]:
    """现在发不出请求的站 (账号停用 / 登录熔断 / 请求预算用完 / 浏览器通道失败暂停 / 匿名登录墙冷却中 / 使用 Surfshark 节点时整站暂停): 只补抓这些站的刮削任务留在队列里等它们恢复.

    启动时建的 worker 与设置变更后重建的 worker 共用这一个构造, 免得重启后到改设置前总闸不生效.
    """
    held = set(anon_walls().blocking_sites())
    if exit_health is not None:
        held |= exit_health.paused_sites()
    if sessions is None:
        return held
    return held | {
        site
        for site, session in sessions.sessions().items()
        # (fork) 多账号: 有一个账号能用就不算; 浏览器只给主账号用, 它暂停时别的账号照常
        if not (usable := sessions.open_accounts(site))
        or (usable == [session] and browser is not None and browser.paused(site))
    }


@dataclass
class AppRuntime:
    repo: Repository
    config: ConfigManager
    worker: AsyncWorker
    web_client: WebClient
    http_client: HttpClient
    factory: CrawlerFactory
    event_bus: EventBus
    release_checker: ReleaseChecker
    resource_store: ResourceStore
    proxy_failure_cache: ProxyFailureCache
    proxy_downloads: asyncio.Semaphore = field(default_factory=lambda: asyncio.Semaphore(PROXY_DOWNLOAD_CONCURRENCY))
    watcher_service: WatcherService | None = None
    feed_service: FeedService | None = None
    safe_dirs: list[Path] | None = field(default_factory=list)
    api_token: str | None = None
    image_token: str | None = None
    translation_cache: TranslationCache | None = None
    translation_coalescer: TranslationCoalescer | None = None
    ruling_store: RulingStore | None = None
    """大模型裁决答复的留存 (``llm_rulings.db``); 会话级, 热重载时复用同一实例."""
    raw_page_store: RawPageStore | None = None
    """详情页原文库 (``raw-pages.db``); 会话级, 热重载时复用同一实例."""
    sources_store: SourcesStore | None = None
    """第一层来源库 (``sources.db``): 站点快照观测、页面观测、失败尝试; 会话级."""
    sources_purger: SourcesPurger | None = None
    """第一层来源库的保留期清理 / 还原 / 回收包到期; 会话级."""
    lineage_store: LineageStore | None = None
    """第二层 (``lineage.db``): 字段来源与身份判定记录; 会话级."""
    hot_source: LiveHotSource | None = None
    """注入各处理器: 任务中途重取最新设置与翻译器; 缺省按本运行时的配置建一个."""
    r18_db: R18Database | None = None
    agent_service: AgentService | None = None
    plugin_manager: PluginManager | None = None
    playback_factory: PlaybackFactory | None = None
    playback_state: PlaybackState = field(default_factory=PlaybackState)
    library_locks: LibraryTaskLocks = field(default_factory=LibraryTaskLocks)
    replace_board: ReplaceBoard = field(default_factory=ReplaceBoard)
    """(fork) 视频转码: 换文件时还没停下的读写, 处理器重建也不丢."""
    ui_sessions: UiSessionService = field(kw_only=True)
    """(fork, Q501) 界面专属凭据; 会话级."""
    unattended: UnattendedService = field(kw_only=True)
    """(fork, Q505) 无人模式; 会话级."""
    inventory_store: InventoryStore = field(default_factory=InventoryStore)
    data_usage_scans: dict[tuple[bool, DataUsagePart | None], SharedScan] = field(default_factory=dict, repr=False)
    """(fork) 数据管理页进行中的扫描, 键是 ``(include_libraries, part)`` (``app/data_usage/scan.py::shared_data_usage``)."""
    data_usage_last: LastResources = field(default_factory=LastResources, repr=False)
    """(fork) 数据占用页资源那一块的上一次结果."""
    task_log_usage: TaskLogUsageCache = field(default_factory=TaskLogUsageCache, repr=False)
    """(fork) 数据管理页记住的已结束任务日志大小."""
    lingering: LingeringWrites = field(default_factory=LingeringWrites, repr=False)
    """(fork) 请求先返回后还在写盘的线程: 关闭时让它们停下并等一等."""
    library_reads: SharedReads = field(default_factory=SharedReads, repr=False)
    """(fork) 数据管理页读媒体库 (多半在网络盘上) 的线程: 超时放下, 同一路径不重复起."""
    deleted_archive: DeletedArchive = field(default_factory=DeletedArchive)
    """(fork) JavLibrary 差异页读删除归档的缓存 (``javlibrary_sync/evidence.py``)."""
    legacy_cleanup_store: LegacyCleanupStore = field(default_factory=LegacyCleanupStore)
    """清除旧文件的预览存放 (进程内存): 接口产出预览, 任务按标识取用."""
    semantic: SemanticService | None = None
    browser: BrowserPool | None = None
    r18_handle: R18Handle | None = None
    sessions: SessionStore | None = None
    """站点会话仓库 (回写的 cookie、登录熔断); 会话级, 热重载时复用同一实例."""
    exit_health: ExitHealth | None = None
    """(fork) 代理池出口的冷却 / 不可达记录; 会话级, 热重载时复用同一实例 (见 ``net/proxy_pool.py``)."""
    login_windows: LoginWindowManager = field(default_factory=LoginWindowManager)
    """站点「登录窗口」(程序自己的浏览器窗口); 进程级, 关闭时一并关掉."""
    forum: ForumHub | None = None
    """(fork) 论坛下载的进程内共用件 (浏览器配置目录的锁、登录状态记录、启动器); 论坛的登录窗口也经 ``login_windows`` (站点键 ``forum:x999x``)."""
    cloud115_repack: RepackService | None = None
    """(fork) 115 后台重新打包 (``cloud115/repack/service.py``); 进程级, 热重载不重建."""
    cloud115_jobs: JobService | None = None
    """(fork) 与 115 传输: 弃置包上传与取回 (``cloud115/jobs/service.py``); 进程级, 热重载不重建."""
    cloud115_status: SingleRun[Cloud115Status] = field(default_factory=lambda: SingleRun("cloud115 status"))
    """(fork) 115 页的状态汇总要读好几遍索引: 同时来的请求合成一份算."""
    transcode: TranscodeService | None = None
    """(fork) 视频转码 (``transcode/service.py``); 进程级, 热重载不重建."""
    sound: SoundService | None = None
    """(fork) 合集识别的声纹 (``compilation/sound/service.py``); 进程级, 热重载不重建."""
    dependencies: DependencyService | None = None
    """(fork) 外部程序的检查与更新 (``dependencies/service.py``); 进程级, 热重载不重建."""
    recompute_worker: WorkerEntry | None = None
    """(fork) 离线重算子进程入口 (``app/recompute_worker.py::worker_main``), 由 bootstrap 注入, 热重载重建处理器时传回."""
    started_at: datetime = field(default_factory=lambda: datetime.now(UTC))
    """(fork) 程序这次启动的时刻 (规则自动重跑据此判断失败的能不能补排); 重建 worker 时沿用."""
    alerts: AlertBoard = field(default_factory=AlertBoard)
    """系统告警栏 (站点登录失效、缺可选依赖), 界面经 ``GET /api/system/alerts`` 显示."""
    llm_service: LocalServiceManager | None = None
    """本机翻译服务 (Ollama) 的启停与日志; 界面操作, 以及翻译连不上 / 模型不存在时由看守拉起 (``translation_guard``, 只在已交给软件管理时)."""
    review_retry: ReviewRetryService | None = None
    """审核页「重试」的执行与进度; 首次使用时由 ``get_review_retry`` 创建 (接口层与冷却后自动重裁共用这一个)."""
    rescue_backoff: RescueBackoffScheduler | None = None
    """兜底失败按退避自动重试 (``handlers/rescue_backoff.py``); 启动编排里挂上, 关闭时停."""
    budget_retry: BudgetRetryScheduler | None = None
    """请求预算用完被跳过的站, 预算恢复后自动补抓 (``handlers/budget_retry.py``)."""
    actor_retry: ActorRetryScheduler | None = None
    """演员站点请求失败后按理由定期重排 (``handlers/actor_retry.py``); 启动编排里挂上, 关闭时停."""
    translation_guard: TranslationServiceGuard | None = None
    """翻译后端看守 (``llm/service_guard.py``); 启动编排里挂上, 关闭时停."""
    connection_checker: ConnectionChecker | None = None
    """每 30 分钟的登录检查 (``connections/checks.py``): 结果只记进状态页, 启动编排里挂上, 关闭时停."""
    cooldown_retry: CooldownRetryScheduler | None = None
    """额度冷却结束后自动重裁因额度失败的旧 NFO 审核条目 (``handlers/cooldown_retry.py``); 启动编排里挂上, 关闭时停."""
    resume_pending: bool = False
    resume_scope: frozenset[int] = frozenset()
    """启动清扫后排队的刮削 / 整理 / 演员刮削 / 刷新的 id 集合: 待决定的恢复只处理它们."""
    resume_lock: asyncio.Lock = field(default_factory=asyncio.Lock, repr=False)
    """启动时发现上次没做完的任务且策略为 ask: worker 暂停等用户决定. 决定 (或普通恢复 worker) 后清除."""

    _r18_config: R18Config | None = field(default=None, repr=False)
    _rating_config: RatingConfig | None = field(default=None, repr=False)
    _rating_task: asyncio.Task[None] | None = field(default=None, repr=False)
    _video_info_config: VideoInfoConfig | None = field(default=None, repr=False)
    _duration_task: asyncio.Task[None] | None = field(default=None, repr=False)
    _browser_key: tuple[BrowserConfig, str | None] | None = field(default=None, repr=False)
    _rebuild_lock: asyncio.Lock = field(default_factory=asyncio.Lock, repr=False)
    _retiring: list[RetiringWorker] = field(default_factory=list, repr=False)
    _retire_tasks: set[asyncio.Task[None]] = field(default_factory=set, repr=False)
    _closing: bool = field(default=False, repr=False)
    _stopped: bool = field(default=False, repr=False)
    # 上次重建所依据的热配置指纹 (不含即时生效的分区); ``apply_rebuild(skip_if_unchanged=True)`` 据此跳过无关改动.
    _rebuilt_hot_key: str | None = field(default=None, repr=False)

    @property
    def running_task_count(self) -> int:
        """正在执行的任务数: 当前 worker 加上仍在排空的退役 worker."""
        return self.worker.active_count + sum(entry.worker.active_count for entry in self._retiring)

    def __post_init__(self) -> None:
        self._rebuilt_hot_key = self._hot_key()
        if self.hot_source is None:
            self.hot_source = LiveHotSource(
                self.config,
                translation_cache=self.translation_cache,
                translation_coalescer=self.translation_coalescer,
                web_client=self.web_client,
                ruling_store=self.ruling_store,  # (fork)
            )
        if self._r18_config is None:
            self._r18_config = self.config.hot.r18.model_copy(deep=True)
        if self._rating_config is None:
            self._rating_config = self.config.hot.rating.model_copy(deep=True)
        if self._video_info_config is None:
            self._video_info_config = self.config.hot.video_info.model_copy(deep=True)
        if self.r18_handle is None and self.r18_db is not None:
            self.r18_handle = R18Handle(self.r18_db)
        self._browser_key = self._current_browser_key()
        if self.semantic is None:
            self.semantic = SemanticService(
                self.repo, self.resource_store, self.config.cold.data_dir, self.config.hot.semantic
            )
        self.repo.set_media_hook(self.semantic)
        # 新建演员 (审核重试、手动改演员等) 也排演员刮削; 每次现读热配置, 开关与影片刮削后继同一个.
        self.repo.set_actor_scrape_gate(lambda: self.config.hot.actor_scraping.auto_scrape)
        self.repo.set_performer_flag_gate(lambda: self.config.hot.performer_flag.enabled)  # (fork)
        bind_hot_readers(self.repo, self.config)  # (fork) 启动时 bootstrap 已挂过一次
        self.repo.set_performer_flag_pending(self.config.cold.data_dir / PENDING_FILENAME)  # (fork)
        backfill_run.configure(self.config.cold.data_dir)  # (fork) 读回上次没停的缺项补问
        self._bind_semantic_bridge()

    def _bind_semantic_bridge(self) -> None:
        """Agent 的语义工具只经 bridge 获取检索能力, 不直接依赖运行时. 热重载替换服务后须重新绑定."""
        if self.agent_service is not None and self.semantic is not None:
            self.agent_service.bridge.semantic_search = self.semantic.search

    @property
    def embeddings(self) -> EmbeddingStore | None:
        """sidecar 向量库; 生命周期与应用实例一致, 热重载复用同一实例."""
        return self.repo.embeddings

    def _current_browser_key(self) -> tuple[BrowserConfig, str | None]:
        """浏览器池的生命周期键: 任一变化都需要换新引擎 (代理与超时参与启动与单次渲染)."""
        network = self.config.hot.network
        return (network.browser.model_copy(deep=True), network.proxy)

    def _hot_key(self) -> str:
        """重建所依赖的热配置指纹: 去掉改动即时生效、与 worker / 处理器 / 网络栈无关的分区."""
        exclude: dict[str, Any] = dict.fromkeys(REBUILD_INERT_SECTIONS, True)
        exclude["worker"] = {
            "held_types": True,
            "start_interval_exempt_types": True,
            "type_concurrency": True,
            "offline_scrape_concurrency": True,  # (fork)
        }  # worker 每次认领时现读, 不必重建
        exclude["discard"] = {"preset_reasons": True}  # (fork) 只是界面上的备选词
        return self.config.hot.model_dump_json(exclude=exclude)

    def current_adjudicator(self) -> ConflictAdjudicator | None:
        """当前 worker 的刮削处理器所用的裁决器 (随热配置重建而更新); 未启用或缺密钥时为 None."""
        handler = self.worker.handler(TaskType.SCRAPE)
        return handler.adjudicator if isinstance(handler, ScrapeHandler) else None

    def current_cooldown_until(self) -> datetime | None:
        """当前 Claude CLI 裁决器的额度冷却结束时刻 (没有 CLI 裁决器或没在冷却时为 None)."""
        adjudicator = self.current_adjudicator()
        if isinstance(adjudicator, ClaudeCliAdjudicator | LLMAdjudicator):
            return adjudicator.cooldown_until  # (fork) 统一走接口而单项任务走本机 CLI 时也要看冷却
        return None

    def get_review_retry(self) -> ReviewRetryService:
        """审核页「重试」用的服务 (首次使用时创建, 之后复用同一个: 忙碌标记与进度按整个应用算)."""
        if self.review_retry is None:
            from ..handlers.review_retry import ReviewRetryService

            self.review_retry = ReviewRetryService(self.repo)
        return self.review_retry

    def start_rescue_backoff(self) -> None:
        """挂上并启动兜底失败的退避重试 (幂等)."""
        if self.rescue_backoff is None:
            from ..handlers.rescue_backoff import RescueBackoffScheduler

            self.rescue_backoff = RescueBackoffScheduler(
                self.repo,
                lambda: self.config.hot,
                lambda: self.worker.is_paused,
                get_sessions=lambda: self.sessions,
                challenge_ready=lambda site: not (self.browser is not None and self.browser.paused(site)),  # (fork)
            )
        self.rescue_backoff.start()

    def _unavailable_sites(self) -> set[str]:
        return unavailable_sites_of(self.sessions, self.browser, self.exit_health)

    def start_budget_retry(self) -> None:
        """挂上并启动「预算用完被跳过的站」的自动补抓 (幂等)."""
        if self.budget_retry is None:
            from ..handlers.budget_retry import BudgetRetryScheduler

            self.budget_retry = BudgetRetryScheduler(
                self.repo,
                lambda: self.config.hot,
                lambda: self.sessions,
                lambda: self.lineage_store,
                lambda: self.worker.is_paused,
                lambda site: not (self.browser is not None and self.browser.paused(site)),
            )
        self.budget_retry.start()

    def start_actor_retry(self) -> None:
        """挂上并启动演员站点失败后的定期重排 (幂等)."""
        if self.actor_retry is None:
            from ..handlers.actor_retry import ActorRetryScheduler

            self.actor_retry = ActorRetryScheduler(
                self.repo,
                lambda: self.config.hot,
                lambda: self.worker.is_paused,
                get_crawlers=lambda: self.factory,
                unavailable_sites=self._unavailable_sites,
                get_images=lambda: (self.resource_store, self.web_client),
            )
        self.actor_retry.start()

    def start_translation_guard(self) -> None:
        """挂上并启动翻译后端看守 (幂等): 翻译连不上 / 模型不存在时等条件满足再重试, 服务没起就由软件起 (``llm/service_guard.py``)."""
        if self.translation_guard is None and self.llm_service is not None:
            from ..llm.local_service import ManagerTranslationBackend
            from ..llm.service_guard import TranslationServiceGuard

            self.translation_guard = TranslationServiceGuard(ManagerTranslationBackend(self.llm_service))
        if self.translation_guard is not None:
            self.translation_guard.start()

    def start_connection_checker(self) -> None:
        """挂上并启动每 30 分钟一次的站点登录检查 (幂等)."""
        if self.connection_checker is None:
            from ..connections.checks import ConnectionChecker

            self.connection_checker = ConnectionChecker(self)
        self.connection_checker.start()

    def start_cooldown_retry(self) -> None:
        """挂上并启动冷却后自动重裁 (幂等)."""
        if self.cooldown_retry is None:
            from ..handlers.cooldown_retry import CooldownRetryScheduler

            self.cooldown_retry = CooldownRetryScheduler(
                self.repo,
                self.get_review_retry,
                self.current_cooldown_until,
                lambda: self.current_adjudicator() is not None,
                lambda: self.worker.is_paused,
            )
        self.cooldown_retry.start()

    async def translate_value(
        self, field: MetadataField, value: FieldValue, number: str = ""
    ) -> tuple[FieldValue, bool]:
        """审核页重试选定的取值按当前翻译配置翻译 (与刮削同一条路径); 第二项为 True 表示有翻译器却没翻成."""
        handler = self.worker.handler(TaskType.SCRAPE)
        if not isinstance(handler, ScrapeHandler):
            return value, True
        return await handler.translate_value(field, value, number)

    def _apply_instant_settings(self) -> None:
        hot = self.config.hot
        logging.getLogger("amane").setLevel(hot.logging.level)
        apply_debug_modules(hot.logging.debug_modules)
        anon_walls().configure(hot.scraping.anon_wall_threshold, hot.scraping.anon_wall_cooldown_minutes)
        get_journal().set_active(hot.test_mode.enabled)

    def _rebuild(self) -> None:
        """重建依赖热配置的对象. 调用方必须持有 ``_rebuild_lock`` (见 ``apply_rebuild``).

        r18 只读引擎随 hot.r18 变更而重建; 引擎与浏览器池的旧实例由退役流程在引用它们的 worker 排空后释放.
        rebuild 是同步的, 不能 await.
        """
        hot = self.config.hot
        paused = self.worker.is_paused
        claim_gate = self.worker.claim_gate  # (fork)

        # 日志级别即时生效, 无需重建
        self._apply_instant_settings()
        self._rebuilt_hot_key = self._hot_key()

        refresh_dependency_alerts(hot, self.alerts)

        # r18 配置变更时重建只读引擎与新句柄; 旧句柄随退役 worker 释放
        if hot.r18 != self._r18_config:
            self.r18_db = build_r18_db(hot.r18)
            self.r18_handle = R18Handle(self.r18_db) if self.r18_db is not None else None
            self._r18_config = hot.r18.model_copy(deep=True)

        # 浏览器池只在其生命周期键变化时重建; 复用同一实例保留已解决的挑战会话
        browser_key = self._current_browser_key()
        reused_browser = None if browser_key != self._browser_key else self.browser
        self._browser_key = browser_key

        stack = build_network_stack(
            hot,
            r18_db=self.r18_db,
            data_dir=self.config.cold.data_dir,
            plugin_manager=self.plugin_manager,
            browser=reused_browser,
            sessions=self.sessions,
            exit_health=self.exit_health,  # (fork) 代理池: 重建时也要传, 否则冷却记录被清空
            repo=self.repo,  # (fork) minnano 复用: 重建时也要传, 否则热重载后兜底来源退回每次搜索
            on_corner_pending=corner_pending_listener(self.alerts),  # (fork)
        )
        self.web_client = stack.web_client
        assert self.hot_source is not None
        self.hot_source.set_web_client(self.web_client)
        self.http_client = stack.http_client
        self.factory = stack.factory
        self.browser = stack.browser
        if self.feed_service is not None:
            self.feed_service.set_web_client(self.web_client)

        # 仅在语义检索配置变化时重建服务; 未变化时保留已加载的模型与索引缓存.
        if self.semantic is None or self.semantic.config != hot.semantic:
            previous = self.semantic
            self.semantic = SemanticService(self.repo, self.resource_store, self.config.cold.data_dir, hot.semantic)
            if previous is not None:
                # 配置已变更但模型未变: 交接已装载的索引, 避免下一次检索同步重装整份索引.
                self.semantic.handoff(previous)
                previous.close()
            self.repo.set_media_hook(self.semantic)
            self._bind_semantic_bridge()

        # 使用新处理器与并发数重建 worker
        facet_rule_rerun = FacetRuleRerun(  # (fork) 状态全在库里, 重建不丢
            self.repo,
            lambda: self.lineage_store,
            started_at=self.started_at,
            get_sources=lambda: self.sources_store,
            get_hot=lambda: self.config.hot,
        )
        post_batch_dedup = PostBatchDedup(self.repo, lambda: self.config.hot, facet_rule_rerun.underway)  # (fork)
        self.worker = AsyncWorker(
            repo=self.repo,
            handlers=build_handlers(
                self.repo,
                self.factory,
                self.web_client,
                self.resource_store,
                hot,
                self.safe_dirs,
                self.translation_cache,
                self.translation_coalescer,
                self.config.cold.data_dir,
                self.plugin_manager,
                library_locks=self.library_locks,
                replace_board=self.replace_board,  # (fork)
                inventory_store=self.inventory_store,
                legacy_cleanup_store=self.legacy_cleanup_store,
                semantic=self.semantic,
                ruling_store=self.ruling_store,
                hot_source=self.hot_source,
                sources_store=self.sources_store,
                raw_page_store=self.raw_page_store,
                forum=self.forum,
                recompute_worker=self.recompute_worker,  # (fork)
                cloud115_repack=self.cloud115_repack,  # (fork)
                rehold_data_pack=data_pack_rehold(self.config),  # (fork)
            ),
            concurrency=hot.worker.concurrency,
            external_active=self._retiring_active_count,
            max_parked=hot.worker.effective_max_parked,  # (fork) 工作位软让位
            poll_interval=hot.worker.poll_interval,
            start_interval=hot.worker.start_interval,
            shutdown_timeout=hot.worker.shutdown_timeout,
            event_bus=self.event_bus,
            log_dir=self.config.cold.log_dir,
            get_hot=lambda: self.config.hot,
            on_groups_settled=settled_hooks(  # (fork) 先后与启动时相同 (app/bootstrap.py)
                ("规则重跑", facet_rule_rerun.on_groups),
                ("自动查重", post_batch_dedup.on_groups),
                ("NFO 过期检查", OutputsStaleAuto(self.repo, facet_rule_rerun.underway).on_groups),
                ("空条目清理", request_on_groups),
            ),
            on_groups_closing=post_batch_dedup.defer,  # (fork)
            extra_held_types=translation_gate().held_task_types,  # (fork) 翻译后端在等条件时纯翻译任务留队
            unavailable_sites=self._unavailable_sites,  # (fork) 只补抓这些站的刮削任务留队等站点恢复
        )
        self.worker.set_paused(paused)
        self.worker.claim_gate = claim_gate  # (fork) 正在清除数据时换上的 worker 一样不认领
        # 入队 / 取消等写入改变分组计数时, 经新 worker 的节流通知前端.
        self.repo.set_group_notifier(self.worker.notify_groups)

        if self.agent_service is not None:
            self.agent_service.rebuild(hot.agent)

        previous_playback = self.playback_factory
        # 新的 Factory 构造时丢弃解析结果缓存 (配置改动可能更换凭据); token 表与探测缓存仍在
        # ``playback_state`` 里, 只有插件集合变化才 reset().
        current_playback = PlaybackFactory(
            plugin_manager=self.plugin_manager,
            plugin_configs=hot.plugins,
            http_client=self.http_client,
            web_client=self.web_client,
            data_dir=self.config.cold.data_dir,
            proxy=hot.network.proxy,
            state=self.playback_state,
        )
        if previous_playback is not None and set(previous_playback.playback_source_ids()) != set(
            current_playback.playback_source_ids()
        ):
            # 插件集合变化 (安装 / 卸载 / 重载 / 启停): 已签发的 token 与探测缓存必须失效.
            self.playback_state.reset()
        self.playback_factory = current_playback

    async def apply_rebuild(self, *, skip_if_unchanged: bool = False) -> bool:
        """串行化 rebuild 与 worker 替换; 旧资源由退役流程在 worker 排空后释放.

        ``skip_if_unchanged``: 热配置里与 worker / 处理器 / 网络栈有关的部分没变 (只改了日志级别、
        测试模式开关这类即时生效的分区, 或提交了相同的值) 时不重建, 只应用即时生效的设置.
        每次重建都会让旧 worker 带着在跑的任务退役、新 worker 再认领一批, 无关改动不该付这个代价.
        返回是否真的重建了.
        """
        async with self._rebuild_lock:
            self._ensure_open()
            if skip_if_unchanged and self._hot_key() == self._rebuilt_hot_key:
                self._apply_instant_settings()
                return False
            await self._apply_rebuild_unlocked()
            return True

    async def reload_plugins(self) -> PluginManager:
        """Rediscover drop-ins under ``plugins/sources`` and rebuild the scrape stack."""
        async with self._rebuild_lock:
            self._ensure_open()
            self._replace_plugin_manager(PluginManager.discover(self.config.cold.data_dir))
            await self._apply_rebuild_unlocked()
            return self._require_plugin_manager()

    async def install_plugin_archive(self, payload: bytes) -> PluginManager:
        """Install a zip of ``plugin.py`` into ``plugins/sources`` and rebuild."""
        async with self._rebuild_lock:
            self._ensure_open()
            plugin_id = install_plugin_zip(self.config.cold.data_dir, payload)
            self._replace_plugin_manager(PluginManager.discover(self.config.cold.data_dir))
            await self._apply_rebuild_unlocked()
            logger.info("source plugin installed", plugin_id=plugin_id)
            return self._require_plugin_manager()

    async def install_plugin_from_path(self, source: Path) -> PluginManager:
        """Copy a server path (directory or zip) into ``plugins/sources`` and rebuild."""
        async with self._rebuild_lock:
            self._ensure_open()
            plugin_id = install_plugin_path(self.config.cold.data_dir, source)
            self._replace_plugin_manager(PluginManager.discover(self.config.cold.data_dir))
            await self._apply_rebuild_unlocked()
            logger.info("source plugin installed", plugin_id=plugin_id)
            return self._require_plugin_manager()

    async def uninstall_plugin_tree(self, plugin_id: str) -> None:
        """Remove ``plugins/sources/<plugin_id>`` and rediscover sources."""
        async with self._rebuild_lock:
            self._ensure_open()
            manager = self._require_plugin_manager()
            if manager.get(plugin_id) is None:
                raise KeyError(plugin_id)
            uninstall_plugin_tree(self.config.cold.data_dir, plugin_id)
            self._replace_plugin_manager(PluginManager.discover(self.config.cold.data_dir))
            await self._apply_rebuild_unlocked()

    async def _apply_rebuild_unlocked(self) -> None:
        """必须持有 ``_rebuild_lock``."""
        old_playback = self.playback_factory
        old_worker = self.worker
        old_r18 = self.r18_handle
        old_browser = self.browser

        def swap() -> None:
            self._rebuild()
            self._schedule_rating_recompute()
            old_worker.retire()
            self.worker.start()
            self._retire_worker(old_worker, old_r18, old_browser)

        # (fork) 这里建的执行器和后台循环一直活到下次重建: 不带走触发重建的那次请求的上下文 (用户发起标记、请求号等)
        contextvars.Context().run(swap)
        if self._retiring:
            logger.warning("workers retiring", count=len(self._retiring))
        if old_playback is not None:
            await old_playback.aclose()

    def _schedule_rating_recompute(self) -> None:
        """``rating`` 段变化时在后台重算全库综合评分; 新一轮取代尚未结束的上一轮, 避免旧配置的结果后写入."""
        rating = self.config.hot.rating
        if rating == self._rating_config:
            return
        self._rating_config = rating.model_copy(deep=True)
        if self._rating_task is not None:
            self._rating_task.cancel()
        self._rating_task = asyncio.create_task(self._recompute_ratings(self._rating_config))

    async def _recompute_ratings(self, rating: RatingConfig) -> None:
        try:
            with failures.watch(
                "rating_recompute",
                "改评分设置后的重算没做成",
                threshold=1,
                hint="点「再试一次」; 改动设置或重启后也会再算",
                retry=partial(self._recompute_ratings, rating),
            ):
                changed = await self.repo.recompute_ratings(rating)
        except Exception:
            logger.warning("rating recompute failed", exc_info=True)
        else:
            logger.info("ratings recomputed", changed=changed)

    def schedule_duration_recheck(self) -> bool:
        """``video_info`` 段 (片长核对容差) 变化时在后台按新容差重判全库片长不符: 只用库里已存的时长与标称片长, 不重刮、不读盘.

        新一轮取代尚未结束的上一轮; 返回是否排了新一轮. 没变时什么也不做.
        """
        video_info = self.config.hot.video_info
        if video_info == self._video_info_config:
            return False
        self._video_info_config = video_info.model_copy(deep=True)
        if self._duration_task is not None:
            self._duration_task.cancel()
        self._duration_task = asyncio.create_task(self._recheck_durations(self._video_info_config))
        return True

    async def _recheck_durations(self, config: VideoInfoConfig) -> None:
        try:
            with failures.watch(
                "duration_recheck",
                "改容差后的片长重核没做成",
                threshold=1,
                hint="点「再试一次」; 改动设置或重启后也会再核",
                retry=partial(self._recheck_durations, config),
            ):
                summary = await check_durations(self.repo, config)
        except Exception:
            logger.warning("duration recheck failed", exc_info=True)
        else:
            logger.info(
                "durations rechecked",
                checked=summary.checked,
                created=summary.created,
                refreshed=summary.refreshed,
                cleared=summary.cleared,
            )

    async def wait_duration_recheck(self) -> None:
        """等待进行中的片长重判结束; 已被取代而取消的一轮不视为错误."""
        task = self._duration_task
        if task is not None:
            with suppress(asyncio.CancelledError):
                await task

    async def wait_rating_recompute(self) -> None:
        """等待进行中的全库评分重算结束; 已被取代而取消的一轮不视为错误."""
        task = self._rating_task
        if task is not None:
            with suppress(asyncio.CancelledError):
                await task

    def _retiring_active_count(self) -> int:
        """退役 worker 仍在跑的任务数: 计入当前 worker 的并发上限, 重建期间总在跑数不超过 concurrency."""
        return sum(entry.worker.occupied_count for entry in self._retiring)  # (fork) 让位中的不占名额

    def _retire_worker(self, worker: AsyncWorker, r18: R18Handle | None, browser: BrowserPool | None) -> None:
        entry = RetiringWorker(worker=worker, r18=r18, browser=browser)
        self._retiring.append(entry)
        task = asyncio.create_task(self._drain_and_close(entry))
        self._retire_tasks.add(task)

    async def _drain_and_close(self, entry: RetiringWorker) -> None:
        """等退役 worker 排空后释放其 r18 句柄与浏览器池; 不获取 ``_rebuild_lock``."""
        try:
            # 此前退役的 worker 里仍在跑的任务, 可能在步骤开始时取过当时的网络栈 (含当时的浏览器池): 浏览器池要等它们
            # 也排空才能关 (``HotSource.web_client``), 否则会关掉别人还在用的池.
            earlier = self._retiring[: self._retiring.index(entry)]
            await entry.worker.drain()
            self._retiring.remove(entry)
            for older in earlier:
                await older.worker.drain()
            if entry.r18 is not None:
                await self._release_r18(entry.r18)
            if entry.browser is not None:
                await self._release_browser(entry.browser)
        except Exception:
            logger.exception("retiring worker cleanup failed")
        finally:
            self._retire_tasks.discard(asyncio.current_task())
        logger.info("worker retired", active_count=entry.worker.active_count)

    async def _release_r18(self, handle: R18Handle) -> None:
        """句柄不再被当前或任何退役 worker 使用时关闭; 判定与置位在同一同步段."""
        if handle.closed or handle is self.r18_handle:
            return
        if any(entry.r18 is handle for entry in self._retiring):
            return
        handle.closed = True
        await handle.engine.close()

    async def _release_browser(self, browser: BrowserPool) -> None:
        """池不再被当前或任何退役 worker 使用时关闭."""
        if browser is self.browser:
            return
        if any(entry.browser is browser for entry in self._retiring):
            return
        await browser.close()

    async def cancel_task(self, task_id: int, error: str | None = None) -> bool:
        """当前 worker 与退役 worker 都能命中; ``error`` (fork) 为系统取消的落库文案, 缺省「已由用户取消」."""
        if await self.worker.cancel_task(task_id, error):
            return True
        for entry in list(self._retiring):
            if await entry.worker.cancel_task(task_id, error):
                return True
        return False

    async def stop_workers(self, *, closing: bool = True) -> None:
        """关闭编排: 停全部 worker 的认领, 限时处置活跃任务, 单次清扫. 幂等."""
        async with self._rebuild_lock:
            if self._stopped:
                return
            if closing:
                self._closing = True
                await self.lingering.aclose()  # (fork) 正在清回收目录的线程停在两个文件之间
            if self.dependencies is not None:  # (fork) 先停: 试运行新版时会让 115 的传输停下
                await self.dependencies.aclose()
            if self.sound is not None:  # (fork) 先停: 正在读视频
                await self.sound.aclose()
            if self.transcode is not None:  # (fork) 先停: ffmpeg 占着显卡, 编好的各段留着
                await self.transcode.aclose()
            if self.cloud115_repack is not None:  # (fork) 先停: 它自己连着 115, 做了一半的留着进度
                await self.cloud115_repack.aclose()
            if self.cloud115_jobs is not None:  # (fork)
                await self.cloud115_jobs.aclose()
            workers = [self.worker, *(entry.worker for entry in self._retiring)]
            self._retire_worker(self.worker, self.r18_handle, self.browser)
            for worker in workers:
                worker.retire()
            for worker in workers:
                try:
                    await asyncio.wait_for(worker.wait_stopped(), timeout=MAIN_LOOP_STOP_TIMEOUT)
                except TimeoutError:
                    logger.warning("worker main loop stuck, cancelling", timeout=MAIN_LOOP_STOP_TIMEOUT)
                    worker.cancel_main_loop()
                    await worker.wait_stopped()
            for worker in workers:
                await worker.shutdown_active()
            if self.translation_guard is not None:
                await self.translation_guard.aclose()
            if self.actor_retry is not None:
                await self.actor_retry.aclose()
            if self.connection_checker is not None:
                await self.connection_checker.aclose()
            if self.cooldown_retry is not None:
                await self.cooldown_retry.aclose()
            if self.rescue_backoff is not None:
                await self.rescue_backoff.aclose()
            if self.budget_retry is not None:
                await self.budget_retry.aclose()
            if self.review_retry is not None:
                await self.review_retry.aclose()
            # 刮削类放回队列, 下次启动自动重跑 (uvicorn --reload 的重载也走这里); 其余标失败.
            swept: list[tuple[int, bool]] = []  # (fork, Q491)
            stopped = "Task marked as failed due to application restart"
            requeued, failed = await self.repo.recover_interrupted_tasks(
                REQUEUE_ON_SHUTDOWN, error=stopped, swept=swept
            )
            await asyncio.to_thread(note_interrupted, self.config.cold.log_dir, swept, stopped)
            for task in list(self._retire_tasks):
                with suppress(Exception):
                    await task
            if self._rating_task is not None:
                self._rating_task.cancel()
                await self.wait_rating_recompute()
            if self._duration_task is not None:
                self._duration_task.cancel()
                await self.wait_duration_recheck()
            if self.r18_handle is not None and not self.r18_handle.closed:
                self.r18_handle.closed = True
                with suppress(Exception):
                    await self.r18_handle.engine.close()
            with suppress(Exception):
                await self.login_windows.close()
            self._stopped = True
            logger.info("workers stopped", requeued=requeued, marked_failed=failed)

    def _ensure_open(self) -> None:
        if self._closing:
            raise RuntimeError("运行时正在关闭")

    def _replace_plugin_manager(self, discovered: PluginManager) -> None:
        discovered.validate_hot_settings(self.config.hot, require_available=False)
        self.plugin_manager = discovered
        for failure in discovered.failures:
            logger.warning(
                "source plugin unavailable",
                plugin=failure.name,
                path=failure.value,
                error=failure.error,
            )

    def _require_plugin_manager(self) -> PluginManager:
        manager = self.plugin_manager
        if manager is None:
            raise RuntimeError("来源插件目录未初始化")
        return manager


def _hold_task_type(config: ConfigManager, task_type: TaskType) -> None:
    """(fork) 把任务类型放进 ``worker.held_types`` (已在则不动)."""
    held = list(config.hot.worker.held_types)
    if task_type not in held:
        config.update({"worker": {"held_types": [str(t) for t in [*held, task_type]]}})


def data_pack_rehold(config: ConfigManager) -> Callable[[], None]:
    """(fork) ``build_handlers`` 的 ``rehold_data_pack``: 启动与热重建都用它, 补写 .data 放行一次只管一个任务."""
    return partial(_hold_task_type, config, TaskType.DISCARD_DATA_PACK)


def build_handlers(
    repo: Repository,
    factory: CrawlerFactory,
    web_client: WebClient,
    resource_store: ResourceStore,
    hot: HotSettings,
    safe_dirs: Sequence[Path] | None = (),
    translation_cache: TranslationCache | None = None,
    translation_coalescer: TranslationCoalescer | None = None,
    state_dir: Path | None = None,
    plugin_manager: PluginManager | None = None,
    *,
    semantic: SemanticService,
    library_locks: LibraryTaskLocks | None = None,
    replace_board: ReplaceBoard | None = None,  # (fork)
    inventory_store: InventoryStore | None = None,
    legacy_cleanup_store: LegacyCleanupStore | None = None,
    hot_source: HotSource | None = None,
    ruling_store: RulingStore | None = None,
    sources_store: SourcesStore | None = None,
    raw_page_store: RawPageStore | None = None,
    forum: ForumHub | None = None,
    recompute_worker: WorkerEntry | None = None,  # (fork) 离线重算的子进程入口; 不给时只在本进程算
    cloud115_repack: RepackService | None = None,  # (fork)
    rehold_data_pack: Callable[[], None] | None = None,  # (fork) 补写弃置包任务开跑时重新挡上自己的类型
) -> dict[TaskType, TaskHandler[Any, Any]]:
    # 未启用/缺密钥时 translator 为 None, ScrapeHandler 跳过翻译.
    # 经 _rebuild() 热重载; 代理沿用 network.proxy.
    # 译文缓存与并发合并状态是会话级, 热重载时复用同一实例.
    translator = (
        hot_source.translator()
        if hot_source is not None
        else build_hot_translator(hot, translation_cache, translation_coalescer, ruling_store)
    )
    if library_locks is None:
        library_locks = LibraryTaskLocks()
    # 缺省自建只服务精简构造 (测试); 生产必须传入 AppRuntime 的那一份, 否则扫描写进的清单
    # 不在面板读取的存放里, 删除任务只会得到「清单不存在」.
    if inventory_store is None:
        inventory_store = InventoryStore()
    if legacy_cleanup_store is None:
        legacy_cleanup_store = LegacyCleanupStore()
    # 裁决与分类查重共用一个 CLI 客户端: 信号量 (cli_max_concurrency) 与限额冷却都按整个应用算.
    nfo = hot.nfo_import
    cli_client = build_cli_client(nfo) if uses_cli(nfo) else None
    # (fork) 各项大模型任务按自己的方式与型号发请求; 见过的型号、刚确认不可用的型号在路由里共用.
    models = ModelRouter(store=ruling_store, cli_client=cli_client)
    series_kinds = SeriesKindClassifier(
        repo, build_series_kind_judge(hot.nfo_import, proxy=hot.network.proxy, router=models), sources=sources_store
    )  # (fork) 系列刷新与补日文标题共用
    handlers: dict[TaskType, TaskHandler[Any, Any]] = {
        TaskType.REFRESH: RefreshHandler(
            repo,
            hot.watcher.media_extensions,
            inventory_store,
            video_info=hot.video_info,
            file_marks=hot.file_marks,  # (fork)
        ),
        TaskType.SCRAPE: ScrapeHandler(
            repo,
            factory,
            resource_store,
            hot,
            web_client,
            translator,
            plugin_manager.descriptors() if plugin_manager is not None else None,
            adjudicator=build_adjudicator(
                hot.nfo_import,
                proxy=hot.network.proxy,
                store=ruling_store,
                router=models,
                unmask_fallback=hot.unmask.fallback_model,
                unmask_min_fill=hot.unmask.min_fill_confidence,
            ),
            hot_source=hot_source,
        ),
        TaskType.ACTOR_SCRAPE: ActorScrapeHandler(
            repo,
            factory,
            resource_store,
            hot,
            web_client,
            reading_source=R18ReadingSource(lambda: factory.r18_db),  # (fork) 传 getter, 每次取当前库
        ),  # (fork) javdatabase 罗马字查找名
        TaskType.ACTOR_PUSH: ActorPushHandler(repo, resource_store, hot),
        TaskType.ACTOR_OVERVIEW_TRANSLATE: ActorOverviewTranslateHandler(repo, hot, translator, hot_source=hot_source),
        TaskType.ORGANIZE: OrganizeHandler(
            repo,
            hot,
            resource_store,
            web_client,
            safe_dirs,
            watermark_dir=user_watermark_dir(state_dir) if state_dir is not None else None,
            library_locks=library_locks,
            hot_source=hot_source,
            data_dir=state_dir,
        ),
        TaskType.SCAN_INVALID: ScanInvalidHandler(repo, hot, inventory_store),
        TaskType.DELETE: DeleteHandler(repo, inventory_store, hot, library_locks=library_locks),
        TaskType.LEGACY_CLEANUP: LegacyCleanupHandler(
            repo,
            legacy_cleanup_store,
            hot,
            data_dir=state_dir,
            library_locks=library_locks,
            hot_source=hot_source,
        ),
        TaskType.TEST_MODE_UNDO: TestModeUndoHandler(
            repo,
            data_dir=state_dir,  # (fork)
            library_locks=library_locks,
            discard_restore=DiscardRestoreHandler(
                repo, hot, library_locks=library_locks, resource_store=resource_store
            ),
        ),
        TaskType.DISCARD: DiscardHandler(repo, hot, library_locks=library_locks, resource_store=resource_store),
        TaskType.DISCARD_RESTORE: DiscardRestoreHandler(
            repo, hot, library_locks=library_locks, resource_store=resource_store
        ),
        TaskType.DISCARD_MOVIE_NFO: DiscardMovieNfoHandler(repo, hot, library_locks=library_locks),
        TaskType.DISCARD_DATA_PACK: DiscardDataPackHandler(
            repo, hot, resource_store=resource_store, library_locks=library_locks, rehold=rehold_data_pack
        ),  # (fork)
        TaskType.SOURCES_BACKFILL: SourcesBackfillHandler(
            repo,
            data_dir=state_dir,
            nfo_tag_rules=[hot.nfo.tags, NfoConfig().tags],
            factory=factory,
            hot_source=hot_source,
        ),
        TaskType.SOURCES_PAGES_CHECK: SourcesPagesCheckHandler(repo),  # (fork)
        TaskType.LINEAGE_BACKFILL: LineageBackfillHandler(  # (fork)
            repo, translation_cache, cast=CastBackfill(state_dir) if state_dir is not None else None
        ),
        TaskType.SOURCE_GAP_SCAN: SourceGapScanHandler(repo, hot, hot_source),  # (fork) 「暂时找不到」盘点
        TaskType.OUTPUTS_CHECK: OutputsCheckHandler(repo),
        TaskType.OUTPUTS_STALE_CHECK: OutputsStaleCheckHandler(
            repo,
            lambda: (hot_source.hot() if hot_source is not None else hot).nfo,
            lambda: (hot_source.hot() if hot_source is not None else hot).name_zh,
            lambda: (hot_source.hot() if hot_source is not None else hot).scraping.download_resources,
            lambda: (hot_source.hot() if hot_source is not None else hot).compilation.list_in_plot,
        ),  # (fork)
        TaskType.NAME_LOCALIZE: NameLocalizeHandler(  # (fork) 名称中文版
            repo, hot, translator, web_client, data_dir=state_dir, hot_source=hot_source
        ),
        TaskType.CLEANUP: CleanupHandler(
            repo=repo, resource_store=resource_store, video_info=hot.video_info, hot_source=hot_source
        ),
        TaskType.UPSCALE: UpscaleHandler(resource_store, hot, repo=repo, hot_source=hot_source),
        TaskType.POSTER_UPSCALE: PosterUpscaleHandler(
            repo,
            resource_store,
            hot,
            web_client=web_client,
            safe_dirs=safe_dirs,
            watermark_dir=user_watermark_dir(state_dir) if state_dir is not None else None,
            library_locks=library_locks,
            hot_source=hot_source,
        ),
        TaskType.RESCRAPE: RescrapeHandler(repo),
        TaskType.SEMANTIC_INDEX: SemanticIndexHandler(semantic),
        TaskType.SEMANTIC_BENCHMARK: SemanticBenchmarkHandler(semantic),
        TaskType.SERIES_REFRESH: SeriesRefreshHandler(
            repo,
            factory,
            SeriesCatalogImageCache(
                resource_store.data_dir / SERIES_CATALOG_DIRNAME,
                web_client,
                confirmed_placeholder=resource_store.ledger.confirmed_placeholder,
                more_covers=SeriesCoverRescue(
                    factory, hot_source.hot if hot_source is not None else lambda: hot, web_client
                ),
            ),
            series_kinds,
            pacing=lambda: (hot_source.hot() if hot_source is not None else hot).series_catalog,  # (fork)
        ),
        TaskType.FACET_DEDUP: FacetDedupHandler(
            repo,
            hot,
            grouper=build_facet_grouper(hot.nfo_import, proxy=hot.network.proxy, router=models),
            actor_factory=factory,
            reading_source=R18ReadingSource(factory.r18_db),
        ),
        TaskType.ACTOR_DUP_MERGE: ActorDupMergeHandler(repo, hot),
        TaskType.FACET_NAMES_SYNC: FacetNamesSyncHandler(
            repo, hot, r18_db=factory.r18_db, state_dir=state_dir, hot_source=hot_source
        ),
        TaskType.PERFORMER_FLAG_SYNC: PerformerFlagSyncHandler(  # (fork)
            repo, hot, web_client, data_dir=state_dir, hot_source=hot_source, r18_db=factory.r18_db
        ),
        TaskType.PERFORMER_FLAG_RECOMPUTE: PerformerFlagRecomputeHandler(  # (fork)
            repo, hot, data_dir=state_dir, hot_source=hot_source, r18_db=factory.r18_db
        ),
        TaskType.COMPILATION_SYNC: CompilationSyncHandler(  # (fork)
            repo,
            hot,
            factory,
            data_dir=state_dir,
            sources_store=sources_store,
            raw_page_store=raw_page_store,
            hot_source=hot_source,
            resource_store=resource_store,
            classifier=series_kinds,
        ),
        TaskType.REVIEW_REJUDGE: ReviewRejudgeHandler(  # (fork)
            repo, hot, hot_source=hot_source, resource_store=resource_store
        ),
        TaskType.JAVLIBRARY_SYNC: JavlibrarySyncHandler(  # (fork)
            repo, hot, factory, sources_store=sources_store, raw_page_store=raw_page_store, hot_source=hot_source
        ),
        TaskType.JAVLIBRARY_WANT: JavlibraryWantHandler(repo, hot, factory, hot_source=hot_source),  # (fork)
        TaskType.CLOUD115_SCAN: Cloud115ScanHandler(  # (fork) 115 网盘整理
            repo,
            hot,
            data_dir=state_dir if state_dir is not None else Path("./data"),
            hot_source=hot_source,
            quiet=cloud115_repack.hub.quiet if cloud115_repack is not None else nullcontext,
        ),
        TaskType.CLOUD115_APPLY: Cloud115ApplyHandler(  # (fork) 115 网盘整理
            repo,
            hot,
            data_dir=state_dir if state_dir is not None else Path("./data"),
            hot_source=hot_source,
            quiet=cloud115_repack.hub.quiet if cloud115_repack is not None else nullcontext,
        ),
        TaskType.TRANSCODE_REPLACE: TranscodeReplaceHandler(  # (fork) 视频转码
            repo,
            hot,
            library_locks=library_locks,
            replace_board=replace_board,
            hot_source=hot_source,
            resource_store=resource_store,
            safe_dirs=list(safe_dirs) if safe_dirs is not None else None,
            watermark_dir=user_watermark_dir(state_dir) if state_dir is not None else None,
        ),
        TaskType.FORUM_SEARCH: ForumSearchHandler(  # (fork)
            repo,
            hot,
            forum,
            data_dir=state_dir if state_dir is not None else Path("./data"),
            hot_source=hot_source,
            reconcile=DownloadService(
                repo, lambda: (hot_source.hot() if hot_source is not None else hot).forum
            ).reconcile,
        ),
        TaskType.TAG_TRANSLATION_REPAIR: TagTranslationRepairHandler(repo, hot, data_dir=state_dir),
        TaskType.NFO_TAG_REPAIR: NfoTagRepairHandler(repo, hot),
        TaskType.GENRE_CANONICALIZE: GenreCanonicalizeHandler(
            repo,
            hot,
            translator=translator,
            hot_source=hot_source,
            state_dir=state_dir,
            # 每次任务按当时的设置现建判定器 (改设置立即生效), 用完关闭它的连接.
            judge_factory=lambda current: build_genre_judge(
                current.nfo_import, proxy=current.network.proxy, router=models
            ),
        ),
        TaskType.TAG_TRANSLATE_LEFTOVER: TagTranslateLeftoverHandler(repo, hot, translator, data_dir=state_dir),
        TaskType.NFO_FIELD_SYNC: NfoFieldSyncHandler(repo, hot, safe_dirs=safe_dirs, library_locks=library_locks),
        TaskType.VIDEO_INFO_BACKFILL: VideoInfoBackfillHandler(repo, hot),
        TaskType.FILE_MARKS: FileMarksHandler(  # (fork)
            repo,
            hot,
            resource_store,
            web_client,
            safe_dirs=safe_dirs,
            watermark_dir=user_watermark_dir(state_dir) if state_dir is not None else None,
            library_locks=library_locks,
            hot_source=hot_source,
        ),
    }
    # state_dir 缺省回退 cwd/data (精简构造场景).
    scrape_handler = handlers[TaskType.SCRAPE]
    assert isinstance(scrape_handler, ScrapeHandler)
    # (fork) 离线重算复用刮削处理器 (同一套管线, 沙盒里只算不写); 评分设置每次现取
    handlers[TaskType.RECOMPUTE] = RecomputeHandler(
        repo,
        scrape_handler,
        lambda: (hot_source.hot() if hot_source is not None else hot).rating,
        lambda: (hot_source.hot() if hot_source is not None else hot).llm.max_concurrency,
        worker=(recompute_worker, state_dir)
        if recompute_worker is not None and state_dir is not None
        else None,  # (fork)
        cli_concurrency=lambda: (
            (hot_source.hot() if hot_source is not None else hot).nfo_import.cli_max_concurrency
        ),  # (fork)
        r18_db=factory.r18_db,  # (fork)
    )
    handlers[TaskType.R18_IMPORT] = R18ImportHandler(
        config=hot.r18,
        web_client=web_client,
        state_dir=state_dir if state_dir is not None else Path("./data"),
        hot_source=hot_source,
        repo=repo,  # (fork) 换库前比对本库影片
    )
    handlers[TaskType.R18_ROLLBACK] = R18RollbackHandler(  # (fork)
        config=hot.r18, web_client=web_client, state_dir=state_dir if state_dir is not None else Path("./data")
    )
    return handlers

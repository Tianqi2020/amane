import time
from abc import ABC, abstractmethod
from dataclasses import dataclass, field
from functools import cached_property
from typing import TYPE_CHECKING, Any, ClassVar, Protocol, runtime_checkable

import structlog

from ..enums import ActorGender, MetadataField
from ..net.anon_wall import ANON_WALL_DETAIL, anon_walls
from ..net.connectivity import ConnectivityOutcome
from ..net.cookie_import import live_cookies
from ..net.errors import FailureReason, SourceError, classify_block
from ..net.site_accounts import AccountPicker, run_with_account  # (fork) 多账号
from ..net.site_session import (
    ACCOUNT_SUSPENDED_DETAIL,
    BACKFILL_SHARE_DETAIL,
    BUDGET_EXHAUSTED_DETAIL,
    CIRCUIT_OPEN_DETAIL,
    last_send_seq,
)
from ..plugins.models import SourceCapability, SourceDescriptor, SourceTrait
from . import number_routing
from .editions import strip_edition_markers, tight_runtime
from .hint import release_years
from .http import HttpClient, capture_detail, capture_response, page_rewinder
from .login_form import LoginForm
from .login_probe import LoginProbe
from .parsing import is_listed_number
from .same_number import (
    Candidate,
    hint_supports,
    norm_text,
    path_clue,
    path_segments,
    report_undecided,
    select_by_evidence,
    year_clue,
)

if TYPE_CHECKING:
    from collections.abc import Awaitable, Callable

    from ..aggregate.engine import CrawlerLike
    from ..config import SiteConfig
    from ..enums import SiteName
    from .connectivity import ConnectivityProbe
    from .models import FetchOptions, MediaMetadata, SearchQuery


@runtime_checkable
class _HasClient(Protocol):  # (fork)
    client: HttpClient


def account_picker(crawler: object) -> AccountPicker | None:
    """(fork) 多账号站的账号选择 (``net/site_accounts.py``); 别的站与测试替身为 ``None``."""
    client = crawler.client if isinstance(crawler, _HasClient) else None
    return client.account_picker() if isinstance(client, HttpClient) else None


async def with_account[T](crawler: object, call: Callable[[], Awaitable[T]]) -> T:
    """(fork) 刮削入口: 多账号站选一个账号执行 ``call``, 必要时换账号重来一次; 别的站直接执行."""
    picker = account_picker(crawler)
    return await run_with_account(picker, call, before_retry=page_rewinder() if picker is not None else None)


def guard_site_access(client: HttpClient | None, url: str) -> bool:
    """发请求前的总闸: 账号停用 (outcome ``account_suspended``) → 登录熔断 (``login_required`` / ``circuit_open``) → 请求预算 (``rate_limited`` / ``budget_exhausted``).

    任何一种都是「没发请求」, 由引擎按冻结处理 (不算失败). 返回值是本次是否占了探测位 (账号停用到期后的探测, 或匿名登录墙冷却到期后的探测;
    调用方结束时无论成败都要 ``client.end_probe()``, 它会把两种探测位一并释放).
    """
    if client is None:
        return False
    detail, probe = client.access_gate()
    if detail is None and (site := anon_site(client)) is not None:
        anon_detail, anon_probe = anon_walls().gate_probe(site)
        if anon_detail is not None:
            if probe:
                client.end_probe()  # 账号停用的探测位也要还回去, 这次请求没发出
            raise SourceError(FailureReason.LOGIN_REQUIRED, url=url, detail=ANON_WALL_DETAIL)
        probe = probe or anon_probe  # 占了匿名登录墙探测位: 调用方 finally 里的 ``client.end_probe()`` 会一并释放
    if detail is None:
        return probe
    if detail == ACCOUNT_SUSPENDED_DETAIL:
        raise SourceError(FailureReason.ACCOUNT_SUSPENDED, url=url, detail=ACCOUNT_SUSPENDED_DETAIL)
    if detail in (BUDGET_EXHAUSTED_DETAIL, BACKFILL_SHARE_DETAIL):
        raise SourceError(FailureReason.RATE_LIMITED, url=url, detail=detail)
    raise SourceError(FailureReason.LOGIN_REQUIRED, url=url, detail=CIRCUIT_OPEN_DETAIL)


def anon_site(client: HttpClient | None) -> str | None:
    """没配登录 Cookie 的来源名 (匿名登录墙暂停只管这样的站); 配了 Cookie 的站归登录熔断管."""
    if client is None:
        return None
    name = client.source_name
    if not isinstance(name, str) or not name or not client.is_anonymous():
        return None
    return name


#: ``SourceError`` 上的标记: 这次登录墙出现在搜索页 (只有搜索页的登录墙计入匿名登录墙暂停; 无码详情页游客本来就是登录页).
WALL_PAGE_ATTR = "wall_page"


def login_wall_error(*, url: str, detail: str | None, page: str) -> SourceError:
    exc = SourceError(FailureReason.LOGIN_REQUIRED, url=url, detail=detail)
    setattr(exc, WALL_PAGE_ATTR, page)
    return exc


class BrokenDetailError(SourceError):
    """(fork) 搜索命中了但详情页没有番号 (半截页 / 认不出的出错页): 单独一条时是暂时失败, 同号有别的条目时跳过这一条."""


def broken_detail_error(text: str, url: str) -> SourceError:
    """认得出是被拦 / 登录墙的按那个原因抛, 其余按残缺页."""
    detail = "详情页不完整或是出错页"
    if (reason := classify_block(text)) is not None:
        return SourceError(reason, detail=detail, url=url)
    return BrokenDetailError(FailureReason.EMPTY_RESPONSE, detail=detail, url=url)


def note_search_page_ok(client: HttpClient | None) -> None:
    """搜索页取回了正常内容: 匿名登录墙的连续计数清零 (暂停后的探测成功即恢复)."""
    if (site := anon_site(client)) is not None:
        anon_walls().note_clear(site)


def login_seq(client: HttpClient | None) -> int | None:
    """抓取开始: 清掉「最近一次发出的请求序号」, 抓取过程中 ``WebClient`` 每次真正发出请求时再记 (见 ``site_session.last_send_seq``)."""
    last_send_seq.set(None)
    return None


def note_login_failure(client: HttpClient | None, exc: SourceError, seq: int | None = None) -> None:
    """来源实际撞到登录墙 (不是被熔断跳过的那一次): 强信号, 进入登录失效状态."""
    if (
        exc.reason is FailureReason.LOGIN_REQUIRED
        and exc.detail not in (CIRCUIT_OPEN_DETAIL, ANON_WALL_DETAIL)
        and getattr(exc, WALL_PAGE_ATTR, None) == "search"
        and (site := anon_site(client)) is not None
    ):
        anon_walls().note_wall(site)
        return
    if (
        client is not None
        and exc.reason is FailureReason.LOGIN_REQUIRED
        and exc.detail not in (CIRCUIT_OPEN_DETAIL, ANON_WALL_DETAIL)
    ):
        client.trip_login_circuit(exc.detail, strong=True, seq=seq if seq is not None else last_send_seq.get())


@dataclass
class RequestContext:
    base_url: str
    cookies: dict[str, str]


@dataclass
class CrawlerProfile:
    name: SiteName | str
    base_url: str
    urls: list[str] = field(default_factory=list)
    cookies: dict[str, str] = field(default_factory=dict)
    headers: dict[str, str] = field(default_factory=dict)
    # 该站静态资源校验同源 Referer 时置 True: 下载图片按 host 注入 ``https://{host}/``.
    same_origin_referer: bool = False
    # 该站图片所在的独立图床域 (不在 urls 里, 例如 javdb 的 jdbstatic.com): 域本身与全部子域跟站点走同一个站点级代理.
    # 图床常和站点一样按出口地区放行, 不跟上就会走全局代理被拒 (Q46). 不参与限速, 也不注入 Referer.
    asset_domains: frozenset[str] = field(default_factory=frozenset)  # (fork)
    # 空则影片爬虫视为 film_metadata; 演员爬虫必须显式声明 profile / image.
    capabilities: frozenset[SourceCapability] = field(default_factory=frozenset)
    # 行为开关: 引擎读到某个取值就改变调度或调用方式 (排段 / 多语言 / 文件指纹), 取值见 ``SourceTrait``.
    # 与 capabilities (来源提供什么) 分开.
    traits: frozenset[SourceTrait] = field(default_factory=frozenset)
    genders: frozenset[ActorGender] | None = None
    # 兜底来源 (``SourceTrait.RESCUE``) 只补这些字段; ``None`` = 全部字段. 非兜底来源忽略.
    rescue_fields: frozenset[MetadataField] | None = None
    # 片商专属站的内置番号前缀表; ``None`` = 不按番号路由 (通用站). 用户可经站点设置补充或关闭, 见 ``number_routing``.
    number_prefixes: frozenset[str] | None = None
    # 登录探测声明; ``None`` = 该站不支持「测试登录」. 见 ``login_probe``.
    login_probe: LoginProbe | None = None
    # 登录表单声明; ``None`` = 该站没有「登录窗口」(用户在站点设置里填账号密码后由程序弹窗自动填写). 见 ``net.login_window``.
    login_form: LoginForm | None = None
    # 该站点已知被 Cloudflare 质询挡住: ``use_browser=auto`` 时一开始就走浏览器 / solver, 不先直连试探 (白费一次
    # 403 加请求). 来源配了 cookie 时仍先直连, 导入的 cf_clearance 可能让直连放行. 见 ``HttpClient.for_source``.
    needs_browser: bool = False
    # (fork) 取页只用 solver 后端 (``network.browser.solver_url``), 不用本机浏览器引擎, 不进角落小窗, 不退回普通直连: 全局与站点的
    # 后端顺序都压不过; solver 没配置时抛 ``SourceError`` 不发请求, 取页失败同样抛错. 过盾拿到的 clearance 按 solver 后端原有机制直连
    # 复用 (与 JavLibrary 相同), 图片直接下载 (图片也在质询后面的站另开 ``clearance_downloads``). ``HttpClient`` 的直接请求方法对这类来源一律拒绝. 见 ``HttpClient.for_source``.
    solver_only: bool = False
    # (fork) 过盾拿到的 clearance 存进数据目录、重启后接着用 (``net.clearance_store``). 默认只在内存里.
    persist_clearance: bool = False
    # (fork) 本站的图片等文件也在质询后面: 经 ``WebClient`` 发往 ``base_url`` 主机的请求一律带过盾记录、与取页面走同一路
    # (``net.clearance_gate``), 不经代理池出口.
    clearance_downloads: bool = False
    # (fork) solver 不在本机时, 本机回环地址的站点代理不传给它 (它够不着), 让它用自己的出口, clearance 直连复用同样不走该代理; 本机引擎与直连请求照旧走站点代理.
    solver_skips_loopback_proxy: bool = False
    # (fork) solver 这次没取到可用页面 (质询没过 / 空页 / solver 报错) 就销毁本站的 solver 会话、下次换新名字新建, 并且隔
    # ``net.browser._SOLVER_REVERIFY_INTERVAL_S`` 才再送 solver (成功后不等). 默认关: 会话一直复用, 不等.
    solver_fresh_session: bool = False
    # (fork) 没有可复用的 clearance、要送 solver 时, 先让 solver 打开这一页过盾拿 clearance, 再直连取原本的页. 给有些页面 solver
    # 取不了的站 (xslist 搜不到人的搜索页是一行纯文本, solver 认作空页). ``None`` = 直接送原本的页. 要浏览器不转发的内容不能靠它.
    solver_warmup_url: str | None = None
    # (fork) 演员来源: 同时最多几个「只点本站、没有别的事要做」的演员刮削在跑, 其余留在队列里不认领 (见 ``claim_next_task``);
    # ``None`` = 不限. 给请求严格串行、又慢的站: 一大批任务同时在跑会把页面请求摊到所有人身上, 谁都取不完.
    max_running_actor_tasks: int | None = None
    # 库里已有该站快照且记着详情页地址时, 直接请求详情页 (跳过搜索, 一部片 1 次请求); 404 或番号对不上再退回搜索. 见 ``Crawler._fetch_known``.
    reuse_known_url: bool = False
    # 连通性探测的路径 (相对 base_url, 如 ``/top/``); 空 = 探首页. 首页是年龄确认页 (无对应 cookie 可预置) 而内容页直接可取的站声明它, 否则探测把可用的站报成「年龄验证拦截」. (fork)
    probe_path: str = ""
    # (fork) 片商 / 发行方自家的官方页面 (作品页载有出演者、演员介绍): 演员生日来源分档里归「片商官方」档 (``birthday_source_tiers`` 的 ``official``).
    # 新增片商站声明它就自动归档, 不用在档次表里逐站点名.
    studio_official: bool = False
    # (fork) 这个来源是另一个来源的网页存档镜像 (``wayback_*``): 镜像的原站是片商官方站时归 ``wayback_official`` 档.
    mirror_of: SiteName | str | None = None

    def effective_capabilities(self) -> frozenset[SourceCapability]:
        return self.capabilities or frozenset({SourceCapability.FILM_METADATA})

    def to_descriptor(self) -> SourceDescriptor:
        """引擎与配置读取的声明性事实都在这里产出, 新增 profile 字段时同步此处."""
        return SourceDescriptor(
            id=str(self.name),
            name=str(self.name),
            version="builtin",
            capabilities=frozenset(self.effective_capabilities()),
            urls=(*self.urls, self.base_url),
            traits=frozenset(str(trait) for trait in self.traits),
            rescue_fields=frozenset(str(field) for field in self.rescue_fields or ()),  # (fork)
        )


_SEARCHED_PAGE_KEEP = 8  # (fork)


class Crawler(ABC):
    """默认 ``_search`` → ``_scrape``. 无状态: SiteConfig 经方法参数注入, 不经构造函数.

    特殊源可直接 override ``fetch()``.
    """

    #: (fork) 来源能列出同一个番号的全部条目 (``_search_all``), 知道文件时长时按证据 (``same_number.select_by_evidence``) 挑同号的哪一部;
    #: 自己覆盖 ``fetch`` 的来源 (dmm / r18dev) 在自己的流程里挑. 为真的来源, 缓存模式会把旧代码「只取第一条」留下、有另一部片迹象的快照重新请求一次
    #: (``aggregate/same_number_cache.needs_recheck``).
    picks_by_file_evidence: ClassVar[bool] = False
    #: (fork) 数据来自本机镜像, 重新请求不走网络 (r18dev): 缓存模式下没按文件时长挑过的快照一律重新挑一次 (之后记号在, 不再重复).
    local_mirror: ClassVar[bool] = False
    #: 同号有多个条目时抓几个详情页来比; (fork) 这几个里没有片长吻合的才接着往后抓.
    SAME_NUMBER_PROBE_LIMIT: ClassVar[int] = 4

    @classmethod
    @abstractmethod
    def profile(cls) -> CrawlerProfile: ...

    def __init__(self, client: HttpClient, config: SiteConfig | None = None):
        self._profile = self.profile()
        self.name = self._profile.name
        self.client = client
        self.config = config

        self.base_url = self._profile.base_url
        self.cookies = dict(self._profile.cookies)
        self.headers = dict(self._profile.headers)
        self._resolve_config()

    def _resolve_config(self):
        if self.config is None:
            return

        if self.config.base_url:
            self.base_url = self.config.base_url.rstrip("/")

        for k, v in live_cookies(self.config.cookie, self.config.cookie_expires, time.time()).items():  # (fork)
            self.cookies[k] = v

    @cached_property  # (fork)
    def _searched_pages(self) -> dict[str, str]:
        """检索阶段已经取到的详情页, 留给刮削阶段用 (取走即删)."""
        return {}

    def _keep_page(self, url: str, text: str) -> None:  # (fork)
        self._searched_pages[url] = text
        while len(self._searched_pages) > _SEARCHED_PAGE_KEEP:
            self._searched_pages.pop(next(iter(self._searched_pages)))

    async def _detail_page(self, url: str, **kwargs: Any) -> str:  # (fork)
        """详情页: 检索刚取过的直接用 (照样交给详情阶段的页面截取), 否则请求."""
        text = self._searched_pages.pop(url, None)
        if text is None:
            return await self.client.get_html(url, **kwargs)
        capture_response(method="GET", url=url, http_status=None, content_type="text/html", body=text.encode("utf-8"))
        return text

    @property
    def logger(self) -> structlog.stdlib.BoundLogger:
        try:
            return self._logger
        except AttributeError:
            self._logger = structlog.get_logger(f"amane.crawlers.{self.name}")
            return self._logger

    async def fetch(self, query: SearchQuery, options: FetchOptions | None = None) -> MediaMetadata | None:
        return await with_account(self, lambda: self._fetch_guarded(query, options))  # (fork)

    async def _fetch_guarded(self, query: SearchQuery, options: FetchOptions | None) -> MediaMetadata | None:
        client = self.client
        probe = guard_site_access(client, self.base_url)
        seq = login_seq(client)
        try:
            return await self._fetch(query, options)
        except SourceError as exc:
            note_login_failure(client, exc, seq)
            raise
        finally:
            if probe and client is not None:
                client.end_probe()

    async def fetch_pinned(self, url: str, options: FetchOptions | None = None) -> MediaMetadata | None:
        """(fork) 用户指定的详情页网址 (``aggregate/pinned.py``): 不搜索, 直接取这一页; 番号对不对得上交身份核对."""
        return await with_account(self, lambda: self._pinned_guarded(url, options))

    async def _pinned_guarded(self, url: str, options: FetchOptions | None) -> MediaMetadata | None:
        client = self.client
        probe = guard_site_access(client, self.base_url)
        seq = login_seq(client)
        try:
            with capture_detail():
                return await self._scrape(url, options)
        except SourceError as exc:
            note_login_failure(client, exc, seq)
            raise
        finally:
            if probe and client is not None:
                client.end_probe()

    async def _fetch(self, query: SearchQuery, options: FetchOptions | None = None) -> MediaMetadata | None:
        number = query.number
        lang = options.language if options else None
        t0 = time.monotonic()

        known = await self._fetch_known(query, options)  # (fork)
        if known is not None:
            self.logger.info("known detail url reused", number=number, url=known.source_url, language=lang)
            return known

        if query.file_duration is not None and self.picks_by_file_evidence:
            urls = list(dict.fromkeys(await self._search_all(query, options) or []))
            if len(urls) > 1:
                return await self._fetch_by_evidence(urls, query, options)
            url = urls[0] if urls else None
        else:
            url = await self._search(query, options)
        if not url:
            self.logger.info("search miss", number=number, language=lang)  # (fork)
            return None
        self.logger.info("search hit", number=number, url=url, language=lang)

        # 只截详情阶段; 页面并入调用方在外层开的 ``collect_details()`` (没有外层则丢弃), 不挂在 crawler 实例上 (实例并发共用).
        with capture_detail() as capture:
            result = await self._scrape_hit(url, options)
        # (fork) 检索只给一条也可能是别的作品: 详情页番号不符按未命中 (与按已知地址、按文件证据两条路径同一口径)
        if result is not None and not self._matches_number(result, query):
            capture.pages.clear()
            self.logger.warning("number mismatch", wanted=number, found=result.number, url=url)
            return None
        elapsed = round(time.monotonic() - t0, 2)
        if result is None:
            # (fork, Q492) 走到这里是详情页取到了但没解析出内容; 查无与请求失败另有记录
            self.logger.warning(
                "scrape failed", number=number, url=url, duration_s=elapsed, reason="detail page yielded nothing"
            )
        else:
            self.logger.info("scrape ok", number=number, title=result.title, duration_s=elapsed)
        return result

    def _matches_number(self, result: MediaMetadata, query: SearchQuery) -> bool:
        """(fork) 详情页自报的番号是否就是要找的. 站内番号写法特殊的来源覆盖它."""
        return is_listed_number(result.number, query.number)

    async def _scrape_hit(self, url: str, options: FetchOptions | None = None) -> MediaMetadata | None:
        """(fork) 经搜索命中的详情页. 默认同 ``_scrape``; 页面取不到番号不代表查无此片的来源覆盖它, 抛暂时失败."""
        return await self._scrape(url, options)

    async def _search_all(self, query: SearchQuery, options: FetchOptions | None = None) -> list[str] | None:
        """(fork) 与 ``query`` 同号的全部条目的详情页地址 (站内排序); ``picks_by_file_evidence`` 的来源实现, 默认不支持 (``None``)."""
        return None

    async def _fetch_by_evidence(
        self, urls: list[str], query: SearchQuery, options: FetchOptions | None
    ) -> MediaMetadata | None:
        """同号有多个条目: 各抓详情页 (``SAME_NUMBER_PROBE_LIMIT`` 个, 没有片长吻合的接着抓), 按文件时长、文件名 / 目录名线索挑那一部.
        挑不出 (不同的片、证据不够) 时登记同号未定并返回 ``None`` (这一来源这次不写入); 都是同一部片或无从比对时取站内排第一的."""
        assert query.file_duration is not None
        fd = query.file_duration
        pages: dict[str, MediaMetadata] = {}
        broken: BrokenDetailError | None = None  # (fork)
        skipped: dict[str, int] = {}  # (fork, Q492) 没用上的条目按原因计数
        for index, url in enumerate(urls):
            # (fork, Q374) 到上限时还没有片长与文件吻合的条目就接着抓: 对的那部可能排在后面
            if index >= self.SAME_NUMBER_PROBE_LIMIT and any(fd.matches(p.runtime) is True for p in pages.values()):
                break
            with capture_detail():
                try:
                    page = await self._scrape_hit(url, options)
                except BrokenDetailError as exc:  # (fork) 某一条长期残缺时, 别的条目照样能用
                    broken = exc
                    skipped["broken detail page"] = skipped.get("broken detail page", 0) + 1
                    continue
                except SourceError as exc:
                    if exc.reason is FailureReason.NOT_FOUND:
                        skipped["not found"] = skipped.get("not found", 0) + 1
                        continue
                    raise
            if page is not None and self._matches_number(page, query):
                pages[url] = page
            else:
                why = "detail page yielded nothing" if page is None else "number mismatch"
                skipped[why] = skipped.get(why, 0) + 1
        if not pages:
            self.logger.warning("scrape failed", number=query.number, url=urls[0], reason=skipped)
            if broken is not None:
                raise broken
            return None
        path_text = path_segments(query.file_path)
        cands = [
            Candidate(
                key=url,
                runtime=page.runtime,
                maker=norm_text(page.studio),
                year=min(years) if (years := release_years(page)) else None,
                path_clue=path_clue(page, path_text),
                hint_match=hint_supports(page, query.hint),
                year_clue=year_clue(years, query.file_path),
                title=norm_text(strip_edition_markers(page.title)),  # (fork, Q566)
                detail=f"{url} / {page.studio or '-'} / {page.release or '-'} / {page.runtime or '-'} 分 / {page.title or '-'}",
            )
            for url, page in pages.items()
        ]
        selection = select_by_evidence(cands, fd, decisive=bool(query.hint and query.hint.decisive))
        if selection.ambiguous:
            report_undecided(str(self.name), selection.candidates, fd)
            self.logger.warning("same number, several films, undecided", number=query.number, urls=list(pages))
            return None
        chosen = selection.key or next(iter(pages))
        if chosen != urls[0]:
            self.logger.info(
                "entry chosen by file duration", number=query.number, url=chosen, first=urls[0], basis=selection.basis
            )
        result = pages[chosen]
        self.logger.info("scrape ok", number=query.number, title=result.title, url=chosen)
        return result

    async def _fetch_known(self, query: SearchQuery, options: FetchOptions | None) -> MediaMetadata | None:
        """快照里记着的详情页地址 (``FetchOptions.known_url``) 直接请求, 省掉搜索那一次请求.

        只对声明 ``reuse_known_url`` 的来源、且地址在本站域名下时用; 详情页 404 (下架 / 改版)、或页面里的番号与要找的对不上时返回
        ``None`` (调用方退回搜索). 其它失败 (登录墙 / 账号停用 / 网络) 照常抛出, 不退回搜索多发一次请求.
        """
        known = options.known_url if options else None
        if not known or not self._profile.reuse_known_url or not known.startswith(self.base_url.rstrip("/") + "/"):
            return None
        known = self._known_detail_url(known)
        with capture_detail() as capture:  # 已知地址直接取详情页: 页面同样要截 (第一层快照的原文)
            try:
                result = await self._scrape(known, options)
            except SourceError as exc:
                if exc.reason is FailureReason.NOT_FOUND:
                    self.logger.info("known detail url gone, falling back to search", number=query.number, url=known)
                    capture.pages.clear()  # 弃用的旧地址不是这部片的原文
                    return None
                raise
            if result is None or not self._matches_number(result, query):
                self.logger.info("known detail url mismatch, falling back to search", number=query.number, url=known)
                capture.pages.clear()
                return None
            if (
                self.picks_by_file_evidence
                and query.file_duration is not None
                and result.runtime
                and not tight_runtime(result.runtime, query.file_duration)
            ):
                # (fork) 旧快照记的地址可能是同号的另一部片 (旧代码只取第一条): 片长与文件不贴合时回到检索, 在全部同号条目里重新挑.
                self.logger.info("known detail url runtime off, re-searching", number=query.number, url=known)
                capture.pages.clear()
                return None
            lost = [name for name in (options.known_fields if options else ()) if not getattr(result, name, None)]
            if lost:
                # 旧快照有、这次取回的页面没有 (旧地址指向的页面改版 / 变成了简化页): 退回搜索再取一次, 不拿残缺结果当这次的取回.
                self.logger.info(
                    "known detail url result lost fields, falling back to search",
                    number=query.number,
                    url=known,
                    fields=lost,
                )
                capture.pages.clear()
                return None
        return result

    def _known_detail_url(self, url: str) -> str:
        """快照里记的详情页地址 -> 实际请求的地址 (来源可覆盖, 例如统一补上语言参数); 默认原样."""
        return url

    @property
    def wants_known_url(self) -> bool:
        """声明了 ``reuse_known_url``: 引擎把库里快照记着的详情页地址放进 ``FetchOptions.known_url``."""
        return self._profile.reuse_known_url

    def routes_by_prefix(self) -> bool:
        """是否按番号前缀路由 (专属站且站点设置没关 ``route_by_number``): 引擎只对这类被跳过的站做兜底放行."""
        if self._profile.number_prefixes is None:
            return False
        config = self.config
        return config is None or config.route_by_number

    def fallback_enabled(self) -> bool:
        """站点设置 ``fallback_route`` (默认开): 其它来源全无结果时允许被兜底放行."""
        config = self.config
        return config is None or config.fallback_route

    def accepts(self, query: SearchQuery) -> bool:
        """该来源是否值得为这个番号发请求; 聚合引擎对返回 ``False`` 的来源跳过 (不记失败, 不发任何请求).

        通用站恒为真. 片商专属站按番号前缀路由: 前缀在内置表或站点设置 ``extra_number_prefixes`` 内才查;
        站点设置 ``route_by_number`` 为 ``False`` 时不限制.
        """
        builtin = self._profile.number_prefixes
        if builtin is None:
            return True
        config = self.config
        if config is not None and not config.route_by_number:
            return True
        extra = config.extra_number_prefixes if config is not None else ()
        return number_routing.matches(query.number, builtin, extra)

    async def check_connectivity(self) -> ConnectivityOutcome:
        """连通性自检: 缺省 GET ``base_url``, 用与刮削相同的视图 (渲染来源经浏览器, 其余直接请求).

        实际入口与 ``base_url`` 不同的来源覆盖本方法 (探测真实 API 主机, 或按前置条件报 ``skipped``).
        """
        url = f"{self.base_url}{self._profile.probe_path}" if self._profile.probe_path else self.base_url  # (fork)
        return await self.client.check(url, cookies=self.cookies, headers=self.headers)

    @abstractmethod
    async def _search(self, query: SearchQuery, options: FetchOptions | None = None) -> str | None: ...

    @abstractmethod
    async def _scrape(self, url: str, options: FetchOptions | None = None) -> MediaMetadata | None: ...


if TYPE_CHECKING:
    # 结构性协议没有运行期检查: 在此静态断言实例满足聚合引擎与连通性编排声明的协议.
    _crawler_like: type[CrawlerLike] = Crawler
    _connectivity_probe: type[ConnectivityProbe] = Crawler


class SingleRequestCrawler(Crawler):  # (fork)
    """详情地址由番号直接拼出、整部片只发一次请求的站: 基类的 ``_search`` → ``_scrape`` 会对同一页取两次."""

    @abstractmethod
    def _detail_url(self, number: str) -> str | None:
        """番号对应的详情页地址; 不是本站的番号返回 ``None`` (不发请求)."""

    @abstractmethod
    async def _load(self, url: str) -> MediaMetadata | None: ...

    async def _fetch_detail(self, query: SearchQuery, options: FetchOptions | None = None) -> MediaMetadata | None:
        url = self._detail_url(query.number)
        return None if url is None else await self._load(url)

    async def _search(self, query: SearchQuery, options: FetchOptions | None = None) -> str | None:
        return self._detail_url(query.number)

    async def _scrape(self, url: str, options: FetchOptions | None = None) -> MediaMetadata | None:
        return await self._load(url)

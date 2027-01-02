from dataclasses import dataclass, field
from datetime import datetime
from typing import TYPE_CHECKING, Any

from ..crawlers.models import FilmActor
from ..enums import SiteName
from ..lineage.cast_changes import CastEvidence

if TYPE_CHECKING:
    from ..crawlers.http import CapturedPage  # 运行时不导入: crawlers.http 经 config.manager 绕回 aggregate, 会成环
    from .stills_rescue import StillsContext  # (fork) 下架片剧照兜底


NON_HTTP_SITES: frozenset[str] = frozenset({SiteName.LOCAL_NFO, SiteName.R18DEV})
"""不发 HTTP 请求的站: 页面由它们自己用 ``record_source_page`` 记 (本机文件、镜像库行); 其余站取到结果却没有页面是漏截."""


@dataclass
class SiteObservation:
    """第一层观测: 引擎真去请求某个站并拿到结果 (缓存复用的不算). ``payload`` 是规范化后的快照 (与写进 raw 的同一份, 未加标记)."""

    key: str
    """节点缓存键 (``site`` 或 ``site:lang``)."""
    payload: dict[str, Any]
    detail_url: str | None
    fetched_at: datetime
    pages: list[CapturedPage] = field(default_factory=list)
    duration_ms: int | None = None


@dataclass
class FetchAttempt:
    """第一层观测: 真请求没有产出可用快照 (没找到 / 与线索对不上 / 出错); 只记尝试, 不顶替已有快照."""

    key: str
    outcome: str
    """``miss`` / ``clue_mismatch`` / ``error`` (空结果、http_error 由来源库按快照内容与原因再细分)."""
    fetched_at: datetime
    reason: str | None = None
    pages: list[CapturedPage] = field(default_factory=list)
    duration_ms: int | None = None
    http_status: int | None = None
    """来源抛 ``SourceError`` 时它自带的状态码; 没有时来源库取截到的最后一个页面的状态码."""
    note: str | None = None
    """(fork) 这条尝试自己的备注, 有时顶替整批的 ``note`` (演员的「没有」记当时拿什么去问, ``sources/actor_answers.py``)."""
    exit: str | None = None
    """(fork) 最后一次直连请求用的出口名 (没取到页面的失败也记得下)."""


@dataclass
class ObservationCollector:
    """任务级的第一层观测收集器: 一次刮削任务里引擎的主聚合、旧 NFO 兜底、窄化重聚合、试判重聚合各自产出的观测与尝试都追加进来.

    同一个观测 / 尝试对象 (兜底结果会沿用主聚合的列表) 只收一次; 任务结束前由处理器一次写进来源库, 不因提前返回或后续步骤出错而丢.
    """

    observations: list[SiteObservation] = field(default_factory=list)
    attempts: list[FetchAttempt] = field(default_factory=list)
    _seen: set[int] = field(default_factory=set, repr=False)

    @property
    def pages_missing_sites(self) -> list[str]:
        """真请求拿到快照、却没有任何页面的 HTTP 站键 (去重、按出现顺序): 爬虫漏截页面的路径会在这里暴露."""
        missing = [o.key for o in self.observations if not o.pages and o.key.split(":", 1)[0] not in NON_HTTP_SITES]
        return list(dict.fromkeys(missing))

    def add_observation(self, item: SiteObservation) -> None:
        """追加一条观测; 同一任务里同站、同网址、同内容已有一条 (试判与正式导入读同一份旧 NFO) 就不重复记."""
        if any(
            o.key == item.key and o.detail_url == item.detail_url and o.payload == item.payload
            for o in self.observations
        ):
            return
        self._seen.add(id(item))
        self.observations.append(item)

    def add_attempt(self, item: FetchAttempt) -> None:
        """追加一条尝试; 同站、同结果、同原因的已有一条 (试判与正式导入读同一份旧 NFO 都找不到) 就不重复记."""
        if any(a.key == item.key and a.outcome == item.outcome and a.reason == item.reason for a in self.attempts):
            return
        self._seen.add(id(item))
        self.attempts.append(item)

    def absorb(self, result: AggregateResult) -> None:
        for item in result.observations:
            if id(item) not in self._seen:
                self._seen.add(id(item))
                self.observations.append(item)
        for attempt in result.attempts:
            if id(attempt) not in self._seen:
                self._seen.add(id(attempt))
                self.attempts.append(attempt)


@dataclass
class SourcedScore:
    # 已按来源满分归一到十分制; 原值与满分留在 raw 快照里.
    site: str
    score: float


@dataclass
class AggregatedMetadata:
    number: str

    title: str | None = None
    studio: str | None = None
    publisher: str | None = None
    release: str | None = None
    release_physical: str | None = None  # (fork) 实体发售日
    release_digital: str | None = None  # (fork) 配信日
    runtime: int | None = None
    series: str | None = None
    plot: str | None = None
    actors: list[FilmActor] = field(default_factory=list)
    tags: list[str] = field(default_factory=list)
    directors: list[str] = field(default_factory=list)

    poster_urls: list[str] = field(default_factory=list)
    thumb_urls: list[str] = field(default_factory=list)
    trailer_urls: list[str] = field(default_factory=list)

    extrafanart_urls: dict[str, list[str]] = field(default_factory=dict)

    # 不同站点评分体系不同, 必须保留来源.
    scores: list[SourcedScore] = field(default_factory=list)

    external_ids: dict[str, str] = field(default_factory=dict)
    source_urls: dict[str, str] = field(default_factory=dict)
    field_sources: dict[str, str] = field(default_factory=dict)
    item_sources: dict[str, dict[str, str]] = field(default_factory=dict)
    """列表字段每一项来自哪个站 (字段 -> {项: 来源站键}): 引擎取值时逐项记下 (图片 / 预告逐个地址, 演员逐个人名), 第二层直接用,
    不事后按值反推. 没有逐项记录的列表字段 (标签、导演) 整份来自 ``field_sources`` 里的那个站."""
    item_origins: dict[str, str] = field(default_factory=dict)
    """物化后的本地地址 -> 它的原始网址 (裁切出的海报指回被裁的封面); 第二层记原网址."""
    poster_fallback: dict[str, str] = field(default_factory=dict)
    """降级站 (同作品、不同商品) 的海报地址 -> 来源站键: 别的站有封面所以 ``poster_urls`` 留空等物化裁切时, 把降级站的海报留作
    物化的最后候选 (裁切没成功或关了 ``crop_poster`` 才用, 见 ``materialize_images``). 不在 ``item_sources`` 里, 真用上了才由刮削记入."""
    duga_covers: list[str] = field(default_factory=list)
    """(fork) 快照里的 DUGA 封面地址 (``media/duga_cover``, 刮削处理器填): 不进 ``thumb_urls`` 候选, 物化时与挑出的封面是同一张且更大才换上."""
    stills_other_edition: list[str] = field(default_factory=list)
    """(fork) ``extrafanart_urls`` 里版次与文件不同的站键: 挑整套剧照时画面不同的最后才用."""
    stills_redrawn: list[str] = field(default_factory=list)
    """(fork) 上面里画面会改的版次 (重制版): 缓存里比不了画面时也让位."""
    edition_covers: list[str] = field(default_factory=list)
    """(fork) 只因版次与文件不同而降级的片商官网快照的封面 (字段链顺序): 不进 ``thumb_urls`` 候选, 物化时与挑出的封面是同一张且更大才换上."""
    edition_posters: dict[str, str] = field(default_factory=dict)
    """(fork) ``edition_covers`` 里的封面 -> 同一快照的海报 (首张): 换上了那张封面、来源海报比它小时改用它."""

    def withdraw_refs(self, key: str) -> None:
        """(fork, Q316) 这个来源键被身份核对判成另一部片: 撤掉它的页面链接与站内编号 (判定之前的装配步可能已经照记)."""
        self.source_urls.pop(key, None)
        self.external_ids.pop(key, None)


@dataclass
class AggregateResult:
    metadata: AggregatedMetadata
    field_sources: dict[str, str]
    failed_sites: list[str]
    sites_queried: list[str]
    raw: dict[str, dict]
    log: str
    warnings: list[str] = field(default_factory=list)
    """聚合期发现的数据质量提示 (如演员可能不全); 随刮削任务结果返回与写日志, 不入库."""
    primary_actors: list[str] = field(default_factory=list)
    """演员合并前主选来源的原始名单; 旧 NFO 身份审核用它判断「演员有没有交集」."""
    actor_sources: dict[str, list[str]] = field(default_factory=dict)
    """合并时补入的演员 → 给出他的来源 (不入库, 随返回值与 debug 日志)."""
    excluded_sources: list[dict[str, Any]] = field(default_factory=list)
    """站级身份核对排除的站 (JSON 可序列化): ``site`` / ``conflicts_with`` / ``dimensions`` / ``differences`` / ``needs_review`` 等."""
    held_sources: list[dict[str, Any]] = field(default_factory=list)
    """用户文件的证据定不下时与它判为不同片的站 (JSON 可序列化, 同 ``excluded_sources``): 快照留着, 不给字段供值, 记身份待审."""
    observations: list[SiteObservation] = field(default_factory=list)
    """第一层观测: 本次真请求成功拿到快照的节点 (含被排除 / held 的站; 缓存复用的不收). 判定归第二层, 这里只管观测."""
    attempts: list[FetchAttempt] = field(default_factory=list)
    """第一层观测: 本次真请求没产出可用快照的节点 (没找到 / 与线索对不上 / 出错)."""
    witness: dict[str, Any] | None = None
    """用户文件的证据参与判定的记录 (``identity.WitnessReport.to_dict``): ``decision`` / ``strength`` / ``supporting`` / ``opposing`` / ``note``;
    没有证据或没有对立站时为 None."""
    field_notes: dict[str, list[str]] = field(default_factory=dict)
    """字段 → 取值过程的补充说明 (第二层 ``field_values.steps`` 追加这些): 片长改写为文件实测时记依据 (``file_measured:<依据>``, 由刮削处理器填); 日文口径字段只有罗马字候选时记 ``romanized_only:<来源>`` (聚合时填)."""
    adopted_costars: list[str] = field(default_factory=list)
    """用户在共演待审里采纳过的名字 (由刮削处理器填, 不入库): 旧 NFO 导入收口最终名单时, 这些人直接并进名单, 不算疑似重复."""
    witness_filled: dict[str, str] = field(default_factory=dict)
    """用户文件的证据处置后没有站可取值的字段 → 改用的值 (``local_nfo`` 取旧 NFO / ``kept`` 保留库里原值); 由调用方 (刮削处理器) 填."""
    demoted_sources: list[dict[str, Any]] = field(default_factory=list)
    """同作品、不同商品的站 (片长与文件差很远): 商品字段不取它, 数据照常当证据 (JSON 可序列化, 同 ``excluded_sources``)."""
    duration_relations: dict[str, str] = field(default_factory=dict)
    """每个站的片长与文件时长的关系 (match / near / far / none); 文件时长未知时为空."""
    main_sites: list[str] = field(default_factory=list)
    """站级核对认定的主群 (站名): 与文件 / 彼此判为同一部的站; 第二层记它, 不由字段来源反推."""
    released_invalid: dict[str, list[str]] = field(default_factory=dict)
    """放行记录失效的站 → 冲突的维度 (站点换成了别的片)."""
    identity_raw: dict[str, dict] = field(default_factory=dict)
    """被排除站的快照 (节点键 → 带 ``_identity`` 标记的快照): 不进 ``raw`` (下游按 raw 现算的路径不会把另一部片带回来), 只供落库保留."""
    identity_disputes: list[dict[str, Any]] = field(default_factory=list)
    """站级身份核对里存疑却没有排除的站 (平票 / 权威来源之间冲突 / 会排掉路由第一站): 取值与 raw 照旧, 只记身份待审."""
    unverified_keys: list[str] = field(default_factory=list)
    """(fork, Q579) 没通过无参照兜底核对的快照键: 这次一个字段也没取它们."""
    field_disagreements: list[dict[str, Any]] = field(default_factory=list)
    """字段级比对记录 (只记录, 不改值): ``field`` / ``chosen_site`` / ``chosen`` / ``majority`` / ``values``."""
    evidence_fill_sites: dict[str, list[str]] = field(default_factory=dict)
    """(fork) 片商 / 发行商 / 系列在聚合结果为空时, 旧 NFO 比对允许从哪些快照 (键) 取证据值, 按字段链顺序: 只含字段链上、没被排除 / held /
    降级 / 身份存疑、没被字段黑名单拉黑、值不是重制版系列名的站. 不在这里的快照不能顶替聚合的取舍."""
    rule_reviews: list[dict[str, Any]] = field(default_factory=list)
    """(fork) 聚合规则转人工审的字段 (没有旧 NFO 也要建待审行): 每项 ``field`` / ``tag`` / ``value`` / ``alternative`` /
    ``evidence`` / ``reason`` (发售日单一来源、版次待定)."""
    skipped_by_prefix: list[str] = field(default_factory=list)
    """按番号前缀路由判定「不查」的专属站 (站名), 不论之后有没有被兜底放行; 统计「前缀表没覆盖到」用."""
    clue_mismatch_sites: list[str] = field(default_factory=list)
    """结果与线索 (hint) 对不上、按没找到处理的站 (站名); 库里它们的旧快照不删, 标 ``_stale.reason = clue_mismatch``."""
    undecided_sites: list[str] = field(default_factory=list)
    """同号有几部片、来源挑不出这次要的哪一部的站 (站名): 这次不供值, 也不退回库里的旧快照; 旧快照保留并标 ``_stale.reason = ambiguous``."""
    stale_fallback_sites: list[str] = field(default_factory=list)
    """重新请求失败、退回使用库里带 ``_stale`` 的旧快照的节点键: 它们进了聚合, 库里保留旧快照并更新 ``_stale``."""
    stale_fallback_keys: list[str] = field(default_factory=list)
    """同 ``stale_fallback_sites`` 但是快照键 (带语言后缀): 第二层按键记哪些快照是复用的旧数据."""
    frozen_sites: list[str] = field(default_factory=list)
    """这次没发请求的站名 (只补抓别的站 / 登录熔断跳过): 库里这些站的快照与标记原样保留, 也不记失败."""
    rejudged_keys: list[str] = field(default_factory=list)
    """(fork) 离线重判时去掉旧 ``_identity`` 标记、按现行规则重新核对过的快照键: 写库时旧标记让位给这次的判定 (``StalePlan.rejudged_sites``)."""
    circuit_skipped_sites: list[str] = field(default_factory=list)
    """被熔断 / 账号停用 / 请求预算用完而跳过的站名: 没发请求、不算失败; 第二层逐站结论记 ``skipped``, 补抓清单据此列为 ``circuit_skipped``.
    具体是哪一种见 ``skip_reasons``."""
    skip_reasons: dict[str, str] = field(default_factory=dict)
    """没发请求的站 → 原因 (第二层逐站结论的 basis): ``circuit_open`` / ``account_suspended`` / ``budget_exhausted``, 以及按需站没触发的
    ``on_demand_not_triggered`` (这一种不在 ``circuit_skipped_sites`` 里: 不是出了问题, 补抓清单也不列)."""
    fallback_sites: list[str] = field(default_factory=list)
    """兜底放行而实际发了请求的站 (站名): 其它来源全无可用结果时对被前缀跳过的专属站补查的那一轮."""
    fallback_hits: list[str] = field(default_factory=list)
    """兜底放行且取到结果 (番号核对通过) 的站 (站名)."""
    rescue_sources: list[str] = field(default_factory=list)
    """第三段 (兜底来源 rescue; 与前缀路由的「兜底放行」不是一回事) 本次请求过的来源键."""
    rescue_accepted: list[str] = field(default_factory=list)
    """第三段里被采用 (通过身份核对且确实补上了字段) 的来源键."""
    rescue_report: list[dict[str, Any]] = field(default_factory=list)
    """第三段每个兜底站的结果: ``site`` / ``key`` / ``status`` (采用 / 没用上 / 丢弃 / 没查到 / 出错 / 跳过 / 超时) / ``reason`` / ``fields``."""
    rescue_notes: list[dict[str, Any]] = field(default_factory=list)
    """第三段提示: ``kind`` (单一来源 / 演员互相矛盾 / 字段分歧) / ``field`` / ``values`` (来源键 → 值) / ``chosen``."""
    rescue_fields: dict[str, list[str]] = field(default_factory=dict)
    """第三段补上的字段 → 给出被采用值 (含佐证) 的兜底来源键."""
    costars: list[dict[str, Any]] = field(default_factory=list)
    """名单之外的非男共演的处置 (``rescue.costar_entry``): ``name`` / ``status`` (已补入 / 待审) / ``reason`` / ``sources`` / ``groups`` / ``written``."""
    agreed_cast: list[list[str]] = field(default_factory=list)
    """(fork) 两个独立站点组一致的完整演员表 (非男, 各一份; ``costar_gate``)."""
    remaster_dropped: list[str] = field(default_factory=list)
    """(fork, Q559) 文件不是重制版时, 链接和站内编号被去掉的重制版快照键: 重算据此知道少掉它们是有意的."""
    cast_evidence: dict[str, CastEvidence] = field(default_factory=dict)
    """(fork, Q336) 名字 → 各来源与资料页里列了她的证据 (``cast_evidence.build_cast_evidence``); 只用于演员表改动的依据记录, 不影响取值."""
    stills_context: StillsContext | None = None  # (fork) 下架片剧照兜底
    """聚合结束时第三段的身份核对参照, 供刮削下载完图片后的「只补剧照」回合沿用 (``stills_rescue``); 不入库."""

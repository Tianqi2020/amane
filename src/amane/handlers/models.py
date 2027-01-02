from __future__ import annotations

from datetime import datetime
from enum import StrEnum
from typing import TYPE_CHECKING, Any, Literal, Self

from fastapi import HTTPException
from pydantic import BaseModel, Field, model_validator
from starlette.status import HTTP_403_FORBIDDEN

from ..cloud115.plan import Cloud115PlanKind  # (fork) 115 网盘整理
from ..db import Library, MediaFileStatus, Repository
from ..db.embeddings import EmbeddingKind
from ..db.models import FacetKind, TaskType
from ..db.repo_types import FacetRename
from ..enums import DownloadableResource, MetadataField, NameKind
from ..llm.failures import TranslationFailureKind
from ..media.movie_nfo import MirrorOutcome
from ..media.nfo_marks import FileMarksNfoOutcome
from ..observability.models import OrganizeConflict, SiteOutcomeRecord
from ..organize.legacy_cleanup import LegacySkipReason
from ..parsing import ContentType, infer_content_type
from ..reviews.rejudge.protocol import RejudgeKind  # (fork)
from ..utils.path import is_descendant, is_resolved_path, resolved_path

if TYPE_CHECKING:
    from ..db.models import Feed


class LibraryBase(BaseModel):
    """library_id + path. 覆盖项在 resolve 之前为 None, 不能当最终值读取."""

    library_id: int = Field(
        description="所属 Library ID; 扫描/整理在该媒体库下进行", json_schema_extra={"x-widget": "LibraryPicker"}
    )
    path: str = Field(
        default="",
        description="要扫描的目录路径 (覆盖 Library 路径, 必须为 Library 子目录).",
        json_schema_extra={"x-widget": "PathPicker", "x-path-type": "directory"},
    )

    async def resolve(self, repo: Repository) -> None:
        """就地写回 Library 默认值与覆盖; path 非库子目录时 403."""
        lib = await repo.get_library(self.library_id)
        if lib is None:
            raise HTTPException(status_code=404, detail=f"媒体库 {self.library_id} 不存在")
        if self.path and not any(is_descendant(self.path, root) for root in lib.roots):
            raise HTTPException(
                status_code=HTTP_403_FORBIDDEN,
                detail=f"路径 {self.path} 不在媒体库的文件夹 {'、'.join(lib.roots)} 之下",
            )
        # 范围路径与库路径必须同一形式 (文件选择器给的是真实路径): 索引与清理清单都按字面路径比较,
        # 两种写法会把同一个文件算成两条索引. 库路径尚未解析为真实路径的旧库保持原样, 否则范围会与既有索引分家.
        if self.path and is_resolved_path(lib.root_for(self.path)):
            self.path = str(resolved_path(self.path))
        self.path = self.path or lib.path
        self._apply_library(lib)

    def _apply_library(self, lib: Library) -> None:
        return


class LibraryScanBase(LibraryBase):
    """REFRESH / SCAN_INVALID 扫描范围: 可覆盖库的 recursive / patterns."""

    recursive: bool | None = Field(default=None, description="覆盖 Library 的 recursive; None 沿用库设置")
    patterns: list[str] | None = Field(default=None, description="覆盖 Library 的 patterns; None 沿用库设置")

    def _apply_library(self, lib: Library) -> None:
        self.recursive = self.recursive if self.recursive is not None else lib.recursive
        self.patterns = self.patterns or lib.patterns


# --- SCAN ---


class ScanMode(StrEnum):
    add = "add"
    """扫描并注册新文件; 已存在的文件不变."""
    remove = "remove"
    """检查并删除文件失效的 MediaFile 记录."""


class CacheKind(StrEnum):
    """刮削可复用的缓存种类. use_cache 为其集合: 含某项 = 该缓存生效, 不含 = 强制刷新该项."""

    metadata = "metadata"
    """元数据缓存: 复用 DB 中既有的 per-site raw 快照, 仅补缺失/失败站点. 不含则全站强制重爬."""
    trans = "trans"
    """译文缓存: 命中则跳过 LLM 调用. 不含则强制重译 (并刷新缓存)."""


class ScrapePart(StrEnum):
    """(fork) 按部分重刮: 刮削只重做这几块, 其余字段保持库里现值, 也不为它们发请求. 空集 = 整部."""

    metadata = "metadata"
    """文本字段 (标题、简介、演员、片商、日期、标签、评分等) 按库里现有快照重新合并; 不请求任何来源站."""
    images = "images"
    """海报 / 封面 / 剧照 / 预告片: 按现有快照里的候选重新挑选并物化; 没有任何封面候选时, 只请求图片字段链上没有快照的站."""
    translation = "translation"
    """标题 / 简介 / 标签: 按现有快照重新合并并翻译 (译文缓存是否复用由 ``use_cache`` 的 ``trans`` 决定); 不请求任何来源站."""


class RefreshPayload(LibraryScanBase):
    scan: set[ScanMode] = {ScanMode.add}
    """空集 = 不扫描."""
    scrape: set[MediaFileStatus] = {MediaFileStatus.PENDING}
    use_cache: set[CacheKind] = {CacheKind.metadata, CacheKind.trans}
    """空集 = 全部强制刷新. 原样转发给派生的 SCRAPE."""


class RefreshResult(BaseModel):
    type: Literal[TaskType.REFRESH] = TaskType.REFRESH
    added: int
    removed: int
    scrape: int
    file_marks: int = 0
    """(fork) 已整理影片的中字生效值变了、因此排了「更新文件标记」的个数 (``file_marks.auto_update`` 关闭时恒为 0)."""
    file_marks_deferred: int = 0
    """(fork) 字幕刚改过 (可能还在复制) 或暂时读不出, 这次扫描先不记录中字变化、留到下次扫描的影片数."""
    kept_missing: int = 0
    """(fork) 看不到、但因库文件夹读不到或是空的而没有移除的记录数."""
    duplicates: int = 0
    """本库与它的整理 / 纠错去向库中, 只扫描库的同番号重复组数合计 (只提醒); 同一组出现在几个库就计几次.
    这些库都不是只扫描库时为 0."""


# --- SCRAPE ---


class ScrapePayload(BaseModel):
    number: str
    content_type: ContentType = ContentType.CENSORED
    media_file_id: int | None = None
    use_cache: set[CacheKind] = {CacheKind.metadata, CacheKind.trans}
    legacy_nfo: bool = Field(default=False, exclude_if=lambda v: not v)
    """未开启时不序列化, 普通刮削的任务载荷保持原样. 同时读取视频旁的旧 NFO, 与网上结果逐字段比对; 冲突经大模型裁决, 不能裁决的转人工审核."""
    variant: str = Field(default="", exclude_if=lambda v: not v)
    """只给没有文件的按条目重刮用 (同号有多个条目时指明刮哪一个); 为空不序列化, 现有载荷保持原样.
    带 ``media_file_id`` 的刮削不需要它: 文件绑定到哪个条目就刮哪个."""
    fresh_sites: list[str] = Field(default_factory=list, exclude_if=lambda v: not v)
    """不复用库里快照、强制重新请求的站 (站名, 带语言的节点按站名一并算): 来源追溯页「一键重刮」对可疑站用; 其余站照常用缓存. 默认空."""
    fresh_hint: dict[str, Any] = Field(default_factory=dict, exclude_if=lambda v: not v)
    """(fork) 点名重刮的站 (``fresh_sites``) 第一次请求就带的线索 (胜出那部片的年份 / 片商 / 演员 / 标题, 同 ``SearchHint``): 离线重算记下的「需要定向重刮」
    (``sites[站].same_number.hint``) 带出; 空 = 照常. 点名的站带它请求, 其余站不受影响."""
    only_sites: list[str] = Field(default_factory=list, exclude_if=lambda v: not v)
    """只补抓这些站 (站名): 只有它们发请求 (不复用冷却期内的失败快照, 同 ``fresh_sites``), 其余站只用库里的快照, 没有快照的不请求、不记失败,
    没点名的兜底来源也不请求 (点名的兜底站照常按第三段触发条件请求). 「补抓某个站没拿到的影片」(``POST /api/lineage/site-gaps/rescrape``) 用; 默认空 = 照常刮削所有站."""
    own_retry: bool = Field(default=False, exclude_if=lambda v: not v)
    """(fork) 排任务的调度器自己管退避: 执行器不再叠一层网络重试."""
    ask_named: bool = Field(default=False, exclude_if=lambda v: not v)
    """(fork) ``only_sites`` 点名的兜底站不看第三段触发条件也请求 (规则登记后的一次性补取用)."""
    no_organize: bool = Field(default=False, exclude_if=lambda v: not v)
    """只刮削, 不链自动整理 (库开了自动整理也不排): 点选后自动排的重刮与来源追溯的一键重刮用; 整理只由用户本人发起. 默认关.
    开启后既不链自动整理, 也不补排: 片长待审被这次刮削撤掉、或多段副本凑齐时都不为其余文件 / 分段排整理, 这些文件停在「已刮削未整理」, 等用户手动整理."""
    reimport_reset: bool = Field(default=False, exclude_if=lambda v: not v)
    """「重新开始」重提的刮削带上: 旧 NFO 导入成功之后、写库之前, 清掉该片上一轮的字段审核 (待审 / 大模型判定的) 并给来自导入的锁解锁, 让新一轮判定写得进去.
    旧 NFO 找不到或解析失败 (退回普通刮削) 时什么也不动. 默认关, 旧载荷照常加载."""
    reimport_fields: list[MetadataField] = Field(default_factory=list, exclude_if=lambda v: not v)
    """只在 ``reimport_reset`` 为真时生效: 清行与解锁只限这些字段, 范围外的字段上锁、审核行都原样保留 (也不走规则定值的解锁).
    空 = 全部字段 (``reimport_reset`` 原有行为); 空时不序列化, 旧载荷照常加载."""
    parts: set[ScrapePart] = Field(default_factory=set, exclude_if=lambda v: not v)  # (fork)
    """只重做这几块 (``ScrapePart``); 空 = 整部, 不序列化, 旧载荷照常加载. 非空时除 ``only_sites`` 点名的站外都不请求来源站 (快照里没有的当没取到),
    不在范围内的字段保持库里现值 (``upsert_metadata(keep_fields=)``), 范围外的步骤 (翻译 / 图片 / 旧 NFO 导入) 不做."""
    refetch_images: bool = Field(default=False, exclude_if=lambda v: not v)
    """(fork) 用户手动要求重取图片 (只重取图片、重做失败项): 之前没下到 / 没采用的网址现在就取, 不等退避 (``media/fetch_backoff.py``).
    程序自己排的重试不带它. 默认关, 不序列化."""
    offline: bool = Field(default=False, exclude_if=lambda v: not v)
    """离线刮削 (采用离线重算的结果用, ``POST /api/recompute/adopt``): 所有站只用来源库里的当前快照 (同离线重算), 不请求、不调兜底站,
    模型闸门不放行 (只复用译文缓存与留存的答复); 其余与普通刮削一样**正常写库**与写第二层. 需要模型才能算出的字段会让这次刮削失败、什么也不写
    (免得没译的原文盖掉库里的译文). 默认关, 不序列化."""
    readjudicate: bool = Field(default=False, exclude_if=lambda v: not v)
    """强制重新裁决: 旧 NFO 冲突照常问大模型, 不复用留存的答复; 新答复追加留存并取代同输入的旧答复 (旧的保留). 默认关."""
    recheck_misses: bool = Field(default=False, exclude_if=lambda v: not v)
    """(fork) 用户手动提交的重刮: 不沿用「查无」记忆 (``sources.answered``), 上次说没有的站重新问. 默认关, 不序列化."""
    backfill: bool = Field(default=False, exclude_if=lambda v: not v)
    """(fork) 低优先补问缺项的任务 (``handlers/online_check.py``): 开关 ``scraping.online_backfill`` 关掉后排着的直接跳过."""
    daily_share: dict[str, int] = Field(default_factory=dict, exclude_if=lambda v: not v)
    """(fork) 补问给没设每天上限的登录站定的每天请求份额 (站 -> 真正发出的请求数, 用完当预算用完); 只属于补问, 不改站点设置."""
    translation_retry: int = Field(default=0, ge=0, exclude_if=lambda v: not v)
    """(fork) 这是简介译文不合格后的第几次重译 (``handlers/translation_retry.py`` 排的); 0 = 不是, 不序列化."""
    adopt_run_id: str | None = Field(default=None, exclude_if=lambda v: v is None)
    """(fork, Q336) 离线采用来自哪次离线重算 (``recompute_runs.run_id``): ``rule_rerun.adopt_payload`` 与 ``POST /api/recompute/adopt`` 填,
    演员表改动记录 (``cast_changes.triggered_by``) 据此记运行编号与规则登记. 为空不序列化, 旧载荷照常加载."""
    adopt_also: list[str] = Field(default_factory=list, exclude_if=lambda v: not v)
    """(fork, Q337) 排着的时候又并进来的采用来源: 别的重算运行编号, 或来源名 (``costar_adopt``). 改动记录的触发一并读."""


def build_feed_scrape_payload(feed: Feed, number: str) -> ScrapePayload:
    content_type = feed.content_type or infer_content_type(number)

    use_cache: set[CacheKind] = set()
    for raw_kind in feed.use_cache:
        try:
            use_cache.add(CacheKind(raw_kind))
        except TypeError, ValueError:
            continue

    return ScrapePayload(
        number=number,
        content_type=content_type,
        media_file_id=None,
        use_cache=use_cache,
    )


class ExcludedSource(BaseModel):
    """站级身份核对里与主群 (权威 / 多数来源) 不是同一部的站; 排除的站取值与拼接字段都不含它."""

    site: str
    conflicts_with: list[str] = Field(default_factory=list)
    """与之判为「不同片」的主群成员."""
    dimensions: list[str] = Field(default_factory=list)
    """冲突的维度: ``date`` / ``runtime`` / ``actors`` / ``title``."""
    needs_review: bool = False
    """为真表示只是存疑 (没有排除, 取值照旧), 同时记了身份待审."""
    reason: str | None = Field(default=None, exclude_if=lambda v: v is None)
    """兜底来源 (第三段) 的结果被丢弃的原因: ``rescue_conflict`` 与参照冲突 / ``rescue_unsure`` 一致维度不足 /
    ``rescue_no_reference`` 没有可比的参照; 站级核对的排除没有该字段. 丢弃不进审核."""
    basis: str | None = Field(default=None, exclude_if=lambda v: v is None)
    """判定依据: ``file_witness`` 是用户文件的证据 (旧 NFO / 锁定值 / 文件时长) 判它与这份文件不是同一部; 站与站之间的核对没有该字段."""


class WitnessOutcome(BaseModel):
    """用户文件的证据参与身份核对的结果 (``aggregate.identity.WitnessReport``)."""

    decision: Literal["none", "discredited", "user", "file", "vote", "duration", "held", "unmatched"]
    """``user`` 用户本人定的 / ``file`` 文件时长印证 / ``vote`` 旧 NFO 加多个独立站点组 (无文件印证, 留待审) /
    ``held`` 定不下 (对立站不供值, 留待审) / ``discredited`` 旧 NFO 失信, 照站与站之间的规则 /
    ``unmatched`` (fork) 手改值与所有来源都对不上 (不排除, 记存疑待审)."""
    strength: Literal["user", "file", "nfo"]
    supporting: list[str] = Field(default_factory=list)
    """与用户文件判为同一片的站."""
    opposing: list[str] = Field(default_factory=list)
    """与用户文件判为不同片的站."""
    note: str = ""
    nfo_foreign: bool = False
    """文件的证据 (片长 / 目录名) 判定旧 NFO 描述的是另一部同号片: 旧 NFO 的值一个字段都不取."""
    filled: dict[str, str] = Field(default_factory=dict)
    """没有站可取值的字段 → 改用的值: ``local_nfo`` 取旧 NFO 的值 / ``kept`` 保留库里原值 (定不下时, 原值不是对立站给的)."""


class RescueSiteReport(BaseModel):
    """第三段 (兜底来源) 里一个站这一次的结果."""

    site: str
    key: str
    status: Literal["accepted", "unused", "discarded", "not_found", "failed", "skipped", "timeout"]
    """``accepted`` 采用了它的字段 / ``unused`` 通过身份核对但字段都没被采用 / ``discarded`` 身份核对没过 (``reason``) /
    ``not_found`` 没查到 / ``failed`` 请求出错 / ``skipped`` 没请求 (``reason``) /
    ``timeout`` 超时 (``reason``: ``fetch_timeout`` 取回超过时限 / ``queue_timeout`` 在存档门前排队超过上限)."""
    reason: str | None = Field(default=None, exclude_if=lambda v: v is None)
    fields: list[str] = Field(default_factory=list, exclude_if=lambda v: not v)
    """这个站被采用 (含佐证) 的字段."""
    queue_seconds: float | None = Field(default=None, exclude_if=lambda v: v is None)
    """在共享主机门 (存档门) 前排队的秒数 (不计入每站 180 秒取回时限); 没排过队时不出现."""
    triggers: list[str] = Field(default_factory=list, exclude_if=lambda v: not v)
    """这个站这次为什么被请求 (触发原因, 如 ``primary_missing`` / ``no_thumb`` / ``identity_unsettled``); 没请求的站在 ``reason`` 里 (如 ``on_demand_not_triggered``)."""
    permanent: bool = Field(default=False, exclude_if=lambda v: not v)
    """(fork) ``failed`` 且是固定失败 (如 hmv 年龄确认拿到空壳页): 重试也不会变好, 不自动重试, 界面标「固定失败 (原因)」; 暂时失败不出现."""


class RescueNote(BaseModel):
    """第三段交叉验证的提示."""

    kind: Literal["single_source", "actors_contradict", "actors_replaced", "field_disagreement"]
    """``single_source`` 只有一个兜底来源给出 / ``actors_contradict`` 多个来源的演员名单没有共同的名字, 都没采用 /
    ``actors_replaced`` 点名重刷退回的旧名单被兜底取回的新名单换掉 (``values``: 旧来源键 → 新名单没有的名字) /
    ``field_disagreement`` 多个来源互相不一致, 取了靠前的或多数一致的那一组."""
    field: str
    sites: list[str] = Field(default_factory=list)
    values: dict[str, str | int | list[str]] = Field(default_factory=dict)
    """各来源键给出的值."""
    chosen: str | None = Field(default=None, exclude_if=lambda v: v is None)
    """采用的来源键."""


class CostarEntry(BaseModel):
    """名单不空时, 主名单之外的一位非男共演的处置 (``aggregate/rescue.py::judge_costar``)."""

    name: str
    status: Literal["adopted", "source_gone", "withdrawn", "pending"]
    """``adopted`` 至少两个独立来源列了, 已补进名单 / ``withdrawn`` 不收并结案 / ``pending`` 没补, 等人看."""
    reason: (
        Literal[
            "single_source",
            "no_longer_conflict",
            "superseded",
            "unrevoked",
            "identity_ambiguous",
            "identity_suspect",
            "identity_confirmed",
            "profile_backed",
            "single_source_no_conflict",
            "title_named",
            "wiki_listed",
            "era_mismatch",
            "duplicate_suspect",
            "previously_listed",
            "male_protected",
            "reference_only",
            "ts_signal",
            "short_name",
            "same_seat",
            "count_mismatch",
            "official_count_matched",
            "possible_rename",
            "official_complete",
            "mirror_only",
            "same_person",
            "replaced_by_full_name",
            "unverified_credit",
            "actor_pages",
            "page_unverified",
            "page_counter",
            "page_unmatched",
            "page_unmatched_listed",
            "other_film",
            "list_backed",
            "mirror_unchecked",
            "before_debut",
            "approved",
        ]
        | None
    ) = None
    """处置的依据; 取值就是 ``aggregate/rescue.CostarReason`` (对不齐时整个任务结果校验不过, 由测试守着)."""
    sources: list[str] = Field(default_factory=list)
    """给出他的来源键."""
    groups: list[str] = Field(default_factory=list)
    """给出他的站点组 (独立来源数; dmm 与 r18dev 同组)."""
    written: dict[str, str] = Field(default_factory=dict)
    """各来源里的写法."""


class DisagreementMajority(BaseModel):
    value: str | int | list[str]
    sites: list[str]


class FieldDisagreement(BaseModel):
    """取值站之外有多数站彼此一致却与取值不同的字段; 只记录, 不改值."""

    field: str
    chosen_site: str
    chosen: str | int | list[str]
    majority: DisagreementMajority
    values: dict[str, str | int | list[str]]
    """各站原值 (含取值站), 按站点名."""


class TranslationFailure(BaseModel):
    """一个字段上某类翻译请求失败的汇总 (同字段、同原因、同状态码合成一条)."""

    field: str
    """没翻成的字段名 (``title`` / ``plot`` / ``tags``)."""
    kind: TranslationFailureKind
    status_code: int | None = Field(default=None, exclude_if=lambda v: v is None)
    """``kind`` 为 ``http_error`` 时的 HTTP 状态码."""
    retry: str | None = Field(default=None, exclude_if=lambda v: v is None)
    """失败前重问所用的策略 (换提示词、调温度); 没重问过时不出现."""
    count: int = 1
    """失败的请求次数 (标签按条各请求一次)."""


class PlotOutcome(StrEnum):  # (fork)
    """简介译文的结论; 不合格的由 ``handlers/translation_retry.py`` 排到队尾重译."""

    OK = "ok"
    NAMES_ALTERED = "names_altered"
    """人名没原样保住."""
    INVALID_OUTPUT = "invalid_output"
    """模型答的不是译文."""
    RESIDUE = "residue"
    """译文采用了, 但还夹着漏译的日文."""
    FLAWED = "flawed"
    """译文采用了, 但译后检查还有毛病 (名字、年份年龄丢失等); 换问法再试."""
    UNAVAILABLE = "unavailable"
    """翻译服务没给出译文 (连不上 / 超时 / 出错), 库里已有的中文简介留着没动."""


class ScrapeResult(BaseModel):
    type: Literal[TaskType.SCRAPE] = TaskType.SCRAPE
    metadata_id: int | None = None
    """刮削失败时没有元数据行, 为 None."""
    field_sources: dict[str, str]
    failed_sites: list[str]
    stale_sites: list[str] = Field(default_factory=list, exclude_if=lambda v: not v)
    """本次没取到、库里保留旧快照并标 ``_stale`` 的站 (快照键; 含失败、没查、路由里删掉、前缀跳过、分不清、线索对不上). 没有时不出现在载荷里."""
    stale_fallback_sites: list[str] = Field(default_factory=list, exclude_if=lambda v: not v)
    """重新请求失败、退回使用库里旧快照的站 (它们进了聚合, 也在 ``stale_sites`` 里; 原因见 ``outcomes``). 没有时不出现在载荷里."""
    outcomes: list[SiteOutcomeRecord] = Field(default_factory=list)
    """各来源的结果明细; 与记录里的 summary 同源."""
    skipped_by_prefix: list[str] = Field(default_factory=list)
    """按番号前缀路由判定「不查」的专属站, 不论之后有没有被兜底放行; 统计前缀表漏覆盖用."""
    fallback_sites: list[str] = Field(default_factory=list)
    """兜底放行而实际发了请求的专属站 (outcomes 里对应项 ``fallback_route`` 为真)."""
    fallback_hits: list[str] = Field(default_factory=list)
    """兜底放行且取到结果 (番号核对通过) 的专属站."""
    rescue_sources: list[str] = Field(default_factory=list, exclude_if=lambda v: not v)
    """第三段 (兜底来源 rescue, 与上面的「兜底放行」不是一回事) 本次请求过的来源键; 没请求时不出现在载荷里."""
    rescue_accepted: list[str] = Field(default_factory=list, exclude_if=lambda v: not v)
    """第三段里被采用 (通过身份核对且确实补上了字段) 的来源键; 字段来源见 ``field_sources`` 与 ``actor_sources``."""
    rescue_report: list[RescueSiteReport] = Field(default_factory=list, exclude_if=lambda v: not v)
    """第三段每个兜底站的结果 (采用 / 没用上 / 丢弃原因 / 没查到 / 出错 / 跳过原因 / 超时)."""
    rescue_fields: dict[str, list[str]] = Field(default_factory=dict, exclude_if=lambda v: not v)
    """第三段补上的字段 → 给出被采用值 (含佐证) 的兜底来源键."""
    rescue_notes: list[RescueNote] = Field(default_factory=list, exclude_if=lambda v: not v)
    """第三段交叉验证的提示 (单一来源 / 演员互相矛盾 / 字段分歧)."""
    costars: list[CostarEntry] = Field(default_factory=list, exclude_if=lambda v: not v)
    """名单不空时漏掉的共演: 已补入的 (至少两个独立来源列了) 与待审的 (只有一个来源 / 身份定不下); 没有时不出现在载荷里."""
    legacy_nfo: LegacyNfoSummary | None = Field(default=None, exclude_if=lambda v: v is None)
    """仅旧 NFO 导入时给出; 普通刮削的结果载荷保持原样."""
    pages_missing_sites: list[str] = Field(default_factory=list, exclude_if=lambda v: not v)
    """真请求拿到快照、却没有留下任何页面原文的 HTTP 站键 (爬虫漏截的路径); 没有时不出现在载荷里."""
    cleared_field_reviews: int = Field(default=0, exclude_if=lambda v: not v)
    """``reimport_reset`` 的刮削在写库前清掉的上一轮字段审核条数; 没清时不出现在载荷里."""
    translation_failed: list[str] = Field(default_factory=list, exclude_if=lambda v: not v)
    """翻译已开启但失败、仍保留原文的字段名 (如 ``plot``); 无失败时不出现在载荷里. 可据此重刮."""
    kept_for_model: list[str] = Field(default_factory=list, exclude_if=lambda v: not v)
    """离线采用时保留了库里原值的字段名, 原因是它们要调模型才算得出 (而离线不允许); 其余字段照常写入. 没有时不出现在载荷里."""
    kept_offline: list[str] = Field(default_factory=list, exclude_if=lambda v: not v)
    """离线采用时保留了库里原值的图片字段名, 原因是离线不联网 (不物化图片、不核对封面); 图片的变化由「重挑海报」(parts=images) 单独处理. 没有时不出现在载荷里."""
    skipped: str | None = Field(default=None, exclude_if=lambda v: v is None)
    """开跑前就判定不用做、当场完成时的原因 (``fresh_result_exists``: 补抓的站在任务创建之后已有新的成功结果); 正常跑完的任务不出现."""
    translation_ran: bool = Field(default=True, exclude_if=lambda v: v)
    """这次刮削是否跑了翻译 (有翻译器). 没跑 (翻译器未启用) 才写进载荷为 ``false``; 旧结果没有此键, 按「跑了」处理.
    没跑翻译的刮削不算补译, 不会清掉同一影片之前的翻译失败标记."""
    translation_failures: list[TranslationFailure] = Field(default_factory=list, exclude_if=lambda v: not v)
    """``translation_failed`` 里每个字段的失败原因与次数 (连不上 / HTTP 状态 / 超时 ...); 无失败时不出现在载荷里.
    翻译没开启 (LLM 翻译关闭) 不算失败, 两者都为空."""
    actor_sources: dict[str, list[str]] = Field(default_factory=dict, exclude_if=lambda v: not v)
    """多源合并时补进演员名单的人 → 给出他 (含佐证) 的来源; 没有补入时不出现在载荷里."""
    warnings: list[str] = Field(default_factory=list, exclude_if=lambda v: not v)
    """聚合期的数据质量提示 (如「演员可能不全」: javlibrary 每部最多只列 10 人); 没有时不出现在载荷里."""
    plot_outcome: PlotOutcome | None = Field(default=None, exclude_if=lambda v: v is None)
    """(fork) 这次问模型得到的简介译文合不合格; 没问过模型、或服务不可用而简介仍是原文时不出现在载荷里."""
    duration_check_failed: bool = Field(default=False, exclude_if=lambda v: not v)
    """片长核对出错, 这次没排自动整理 (片长不符的文件不能在审核记录建出来之前被整理走); 无此情况时不出现在载荷里. 重刮或下次核对会补上."""
    excluded_sources: list[ExcludedSource] = Field(default_factory=list, exclude_if=lambda v: not v)
    """站级身份核对排除的站; 没有时不出现在载荷里."""
    disputed_sources: list[ExcludedSource] = Field(default_factory=list, exclude_if=lambda v: not v)
    """站级身份核对存疑的站 (平票 / 权威来源之间冲突 / 会排掉路由第一站): 没有排除, 只记了身份待审; 没有时不出现在载荷里."""
    demoted_sources: list[ExcludedSource] = Field(default_factory=list, exclude_if=lambda v: not v)
    """同作品、不同商品的站 (片长与文件差很远、其余维度对得上或比不出): 没有排除, 商品字段 (片长 / 日期 / 图片 / 预告 / 评分 / 外部 ID /
    链接 / 厂牌) 不取它, 除非别的站都没有值; 没有时不出现在载荷里."""
    duration_relations: dict[str, str] = Field(default_factory=dict, exclude_if=lambda v: not v)
    released_invalid: dict[str, list[str]] = Field(default_factory=dict, exclude_if=lambda v: not v)
    """放行记录失效的站 -> 冲突的维度 (站点换成了另一部片); 对应的「是网上那部」待审已转回待确认."""
    """每个站的片长与文件时长的关系 (match / near / far / none); 文件时长未知时不出现在载荷里."""
    held_sources: list[ExcludedSource] = Field(default_factory=list, exclude_if=lambda v: not v)
    """用户文件的证据定不下时与它判为不同片的站: 快照留着但不给任何字段供值, 记了身份待审 (``witness_conflict``); 没有时不出现在载荷里."""
    witness: WitnessOutcome | None = Field(default=None, exclude_if=lambda v: v is None)
    """用户文件的证据参与身份核对的结果; 没有证据或没有对立站时不出现在载荷里."""
    field_disagreements: list[FieldDisagreement] = Field(default_factory=list, exclude_if=lambda v: not v)
    """字段级比对记录 (只记录, 不改值); 没有时不出现在载荷里."""


class LegacyNfoSummary(BaseModel):
    nfo_path: str | None = None
    """读到的旧 NFO; None 表示没找到, 此时按普通刮削处理."""
    online_found: bool = True
    """False: 网上一个来源都没有结果, 全部字段取自旧 NFO."""
    filled_from_nfo: list[str] = Field(default_factory=list)
    """网上缺值、由旧 NFO 补上的字段."""
    decided_by_llm: list[str] = Field(default_factory=list)
    pending_review: list[str] = Field(default_factory=list)
    identity_held: bool = False
    """旧 NFO 与网上差别很大, 且没能确认视频就是这部片: 该文件暂不整理, 待人工在审核页确认."""


# --- ORGANIZE ---


class OrganizePayload(LibraryBase):
    """write_nfo / copy_resources 为 None 时在执行时取去向库的设置.

    去向库依次为纠错库、整理去向库、本库. 载荷不快照源库的这两项, 手动与自动整理 (载荷为空值) 因而一致;
    显式给出时对本次全部文件生效.

    范围三选一: 缺省 (resolve 后 path 为库根) 处理该库全部索引; 显式 path 按前缀过滤;
    `media_file_ids` 为勾选快照 (空列表空跑). 显式 path 与 `media_file_ids` 不能同时给出.
    不含 `recursive` / `patterns`.
    """

    write_nfo: bool | None = Field(default=None, description="覆盖去向库的 write_nfo; None 表示执行时取去向库设置")
    copy_resources: list[DownloadableResource] | None = Field(
        default=None, description="覆盖去向库的 copy_resources; None 表示执行时取去向库设置"
    )
    media_file_ids: list[int] | None = Field(
        default=None,
        description="勾选快照; 与 path 不能同时指定. None 表示 path 范围内的全部索引",
    )
    skip_organized: bool = Field(
        default=False,
        description="自动整理后继专用: 勾选快照里已按当前刮削结果整理过的文件直接跳过 (同一文件的重复整理幂等), 结果记 already_organized",
    )
    prune_empty_dirs: bool = Field(
        default=True,
        description="移动后删除本次腾空的目录 (库根与 .amane_trash 除外); 复制 / 硬链接 / 符号链接方式不移走源文件, 该开关无效",
    )

    async def resolve(self, repo: Repository) -> None:
        if self.media_file_ids is not None and self.path:
            raise HTTPException(status_code=422, detail="media_file_ids 与 path 不能同时指定")
        if self.media_file_ids:
            found = await repo.list_media_files(ids=self.media_file_ids, limit=None)
            if any(mf.library_id != self.library_id for mf in found):
                raise HTTPException(status_code=422, detail="media_file_ids 含其它库的文件")
        await super().resolve(repo)

    def _apply_library(self, lib: Library) -> None:
        # write_nfo / copy_resources 保持 None: 去向库在任务执行时才确定, 提交时取本库的值会与自动整理不一致.
        return


ORGANIZE_CONFLICT_LIMIT = 200
"""conflicts 的条数上限; 超出只累加 conflicted, 不写进任务结果."""


class OrganizeResult(BaseModel):
    type: Literal[TaskType.ORGANIZE] = TaskType.ORGANIZE
    organized: int
    misfit: int = 0
    """放错库而整理到纠错库的影片数, 不计入 ``organized``."""
    skipped: int
    already_organized: int = 0
    """``skip_organized`` 时因「已按当前结果整理过」而跳过的文件数, 不计入 ``skipped``."""
    conflicted: int
    failed: int
    pruned_dirs: int
    conflicts: list[OrganizeConflict]
    """未处理的条目, 最多 ORGANIZE_CONFLICT_LIMIT 条; 恒为 conflicted 条目的前缀, 差额只留在任务日志里."""
    legacy_cleaned: int = 0
    """「整理成功后自动清除」挪进回收目录的旧文件数 (设置默认关闭)."""
    legacy_cleanup_problems: int = 0
    """自动清除没做完的影片数 (跳过 / 失败 / 出错); 原因见工作记录与任务日志, 不影响整理结果."""
    nfo_extra_backups: int = 0
    """覆盖 NFO 前另存了 ``X.nfo.<sha12>.bak`` 的影片数 (已有 ``.bak`` 而内容不同、现有 NFO 不是 Amane 写的)."""
    cancelled_after_finish: bool = False
    """用户取消时最后一个文件已经挪走并提交: 整理按完成记, 只是这部片的旧文件清除等收尾没做 (Q100)."""


# --- SCAN INVALID ---


class ScanInvalidPayload(LibraryScanBase):
    """只读遍历 path 范围内的无效文件与空目录, 产出清单. path 缺省为库根."""


class ScanInvalidResult(BaseModel):
    type: Literal[TaskType.SCAN_INVALID] = TaskType.SCAN_INVALID
    inventory_id: str
    entries: int
    dirs: int
    scope_path: str | None = None
    truncated: bool = False
    skipped_dirs: int = 0
    skipped_files: int = 0
    blocked_dirs: int = 0
    """因子树里有无法识别的文件而未登记的候选目录数; 与「读不到」的 skipped 分开计."""


# --- DELETE ---


class DeletePayload(BaseModel):
    """按清单标识删除; 执行集合取自清单条目 — 命中排除项的不删除, 命中更深的纳入项的仍删除."""

    library_id: int = Field(description="清单所属 Library ID")
    inventory_id: str = Field(description="后端生成的清单标识; 不存在或已过期则失败")
    exclude: list[str] = Field(
        default_factory=list,
        description="排除项: 库内为清单库根下的相对路径, 库外为绝对路径; 按路径分量匹配",
    )
    include: list[str] = Field(
        default_factory=list,
        description=(
            "在排除项内重新纳入的路径 (路径约定同 exclude); 与排除项互为祖先时按最深的一条判定, "
            "同一路径同时命中两组时按纳入处理"
        ),
    )
    prune_empty_dirs: bool = Field(default=True, description="删除本次腾空的目录 (库根与 .amane_trash 除外)")


class DeleteResult(BaseModel):
    type: Literal[TaskType.DELETE] = TaskType.DELETE
    deleted: int
    changed: int
    failed: int
    freed_bytes: int = 0
    """按 inode 归并后的释放空间; 硬链接名字不齐时不计入. 删除挪进回收目录, 不释放空间, 因此恒为 0, 只有清理回收目录时非 0."""
    trashed_bytes: int = 0
    """本次挪进回收目录的字节数 (可在回收站还原, 到期自动清理)."""
    trash_batches: list[str] = Field(default_factory=list)
    """回收目录里本次删除的批次名 (含同名项溢出的批次); 没有挪过东西时为空."""
    hardlink_items: int = 0
    """已删除但不释放空间的硬链接项数."""
    pruned_dirs: int = 0
    excluded: int = 0
    """因排除项而不删除、且未被纳入项恢复的清单条目数."""
    indexed: int = 0
    """随之删除的 MediaFile 行数."""
    reverify_rejected: int = 0
    """执行前复验未通过的条目数; 拒绝原因见 `delete.py::_reverify` (目录里出现媒体 / 未识别的
    文件 / 下载进度, 目录不再为空或无法读取), 这些条目同时计入 `failed`."""


# --- LEGACY CLEANUP ---


class LegacyCleanupPayload(BaseModel):
    """执行一份清除预览 (``POST /libraries/{id}/legacy-cleanup/preview`` 产出, 只在进程内存): 只能作用于预览列出的文件的子集.

    「清除旧文件」设置关闭时任务直接失败.
    """

    library_id: int = Field(description="预览所属的源媒体库 ID")
    preview_id: str = Field(description="后端生成的预览标识; 不存在或已过期则失败")
    include: list[int] = Field(description="要清除的影片 (媒体文件 ID); 只执行这里列出且在预览里的影片, 其余一律不动")


class LegacyCleanupSkip(BaseModel):
    reason: LegacySkipReason
    number: str | None = None
    path: str | None = None
    detail: str = ""


LEGACY_CLEANUP_SKIP_LIMIT = 200
"""结果里逐条列出的跳过项上限; 超出只计数."""


class LegacyCleanupResult(BaseModel):
    type: Literal[TaskType.LEGACY_CLEANUP] = TaskType.LEGACY_CLEANUP
    library_id: int = 0
    """源媒体库; 挪走的文件到这个库的旧图片回收站还原."""
    films: int = 0
    """挪走了文件的影片数."""
    moved: int = 0
    """挪进回收目录的文件数."""
    moved_bytes: int = 0
    dirs_removed: int = 0
    """因此变空而删掉的目录数."""
    skipped: int = 0
    """复验没通过 / 留底失败而没挪的文件数 (逐条见 ``skips``)."""
    failed: int = 0
    excluded: int = 0
    """预览里有、但没有被选中的影片数."""
    batches: list[str] = Field(default_factory=list)
    """文件挪进的回收批次目录名 (源库 ``.amane_trash`` 下); 到回收目录面板还原."""
    skips: list[LegacyCleanupSkip] = Field(default_factory=list)


# --- TEST MODE UNDO ---


class TestModeUndoPayload(BaseModel):
    """撤回范围是账本里的全部条目, 只经 `POST /test-mode/undo` 提交."""

    __test__ = False

    through_seq: int | None = None
    """(fork) 用户确认时账本到第几条; 开始撤回时账本里有更新的就不撤 (等用户看过再点). 空 = 旧任务, 不核."""


class UndoReportItem(BaseModel):
    path: str
    status: Literal["skipped", "failed"]
    reason: str


class TestModeUndoResult(BaseModel):
    __test__ = False

    type: Literal[TaskType.TEST_MODE_UNDO] = TaskType.TEST_MODE_UNDO
    undone: int = 0
    noop: int = 0
    """磁盘上已是撤回后的样子, 或该操作当时没有生效的条目数."""
    skipped: int = 0
    """目标被占用 / 文件被改动过 / 目录非空而未处理的条目数; 仍留在账本里, 处理后可重试."""
    failed: int = 0
    items: list[UndoReportItem] = Field(default_factory=list)
    """跳过与失败的清单, 最多 TEST_MODE_UNDO_REPORT_LIMIT 条; 全量见任务日志."""
    truncated: bool = False


TEST_MODE_UNDO_REPORT_LIMIT = 200


# --- DISCARD ---


class DiscardPayload(BaseModel):
    """弃置一部影片: 其全部挂载文件打成 rar 放进等待上传文件夹, 再从媒体库移走. 只经 `POST /metadata/{id}/discard` 与 `POST /metadata/discard/batch` 提交 (批量归入同一个任务组)."""

    metadata_id: int = Field(description="要弃置的影片条目 ID")
    reasons: list[str] = Field(default_factory=list, description="弃置原因 (预设与自填)")
    comment: str = Field(default="", description="文字评价")


class DiscardResult(BaseModel):
    type: Literal[TaskType.DISCARD] = TaskType.DISCARD
    metadata_id: int
    archives: list[str] = Field(default_factory=list, description="生成的 rar 路径")
    moved_files: int = 0
    """从媒体库移走的文件数 (视频加外挂字幕)."""
    bytes_moved: int = 0
    nfo: str = "no_nfo"
    """NFO 里加「弃置」标签的结果 (``FileMarksNfoOutcome`` 的取值)."""
    movie_nfo: str = "no_nfo"
    """文件夹里补写 ``movie.nfo`` 的结果 (``MirrorOutcome`` 的取值; 多个文件夹时有失败报失败, 其次有写入报写入)."""
    notes: list[str] = Field(
        default_factory=list, description="需要用户注意的提示, 如检测到 Emby 自建 NFO、movie.nfo 没写的原因"
    )
    leftovers: list[str] = Field(default_factory=list, description="已打包但没能删掉的暂存文件")


# --- DISCARD RESTORE ---


class DiscardRestorePayload(BaseModel):
    """撤销弃置. ``clear_only`` 为真时不解压, 只清除弃置状态.

    只经 `POST /metadata/{id}/discard/restore` 与 `POST /metadata/discard/restore/batch` 提交. 入口按压缩包现状判断过,
    执行时处理器在清状态前用同一套判断再核对一次: 只要还有压缩包在原位置, 或者判不了 (盘符 / 共享无法访问、等待上传文件夹没了、路径不在当前设置的等待上传文件夹下面),
    任务就以失败结束、不清状态 (清掉记录会让压缩包没人指向). 记录已损坏或没有压缩包时照常清除.
    """

    metadata_id: int = Field(description="要撤销弃置的影片条目 ID")
    clear_only: bool = Field(default=False, description="只清除弃置状态, 不解压放回")


class DiscardRestoreResult(BaseModel):
    type: Literal[TaskType.DISCARD_RESTORE] = TaskType.DISCARD_RESTORE
    metadata_id: int
    restored: list[str] = Field(default_factory=list, description="放回媒体库的文件")
    cleared_only: bool = False
    nfo: str = "no_nfo"
    """NFO 里去掉「弃置」标签的结果 (``FileMarksNfoOutcome`` 的取值)."""
    movie_nfo: str = "not_found"
    """删除 Amane 写的 ``movie.nfo`` 的结果 (``MirrorOutcome`` 的取值)."""
    notes: list[str] = Field(default_factory=list, description="需要用户注意的提示, 如 movie.nfo 没删掉的原因")


# --- DISCARD MOVIE NFO ---

DISCARD_MOVIE_NFO_ITEM_LIMIT = 500
"""结果里逐条列出的文件夹上限; 补写成功且没有提示的不列, 超出只计数."""


class DiscardMovieNfoPayload(BaseModel):
    """给弃置记录里仍处于弃置状态的全部影片补写 ``movie.nfo``. 只经 `POST /metadata/discard/movie-nfo/backfill` 提交."""


class DiscardMovieNfoItem(BaseModel):
    metadata_id: int
    number: str
    folder: str = ""
    """影片文件夹 (原视频所在目录); 弃置记录损坏或没有视频时为空."""
    outcome: MirrorOutcome
    reason: str | None = None
    notes: list[str] = Field(default_factory=list, description="提示, 如检测到 Emby 自建 NFO 会挡住 movie.nfo")


class DiscardMovieNfoResult(BaseModel):
    type: Literal[TaskType.DISCARD_MOVIE_NFO] = TaskType.DISCARD_MOVIE_NFO
    written: int = 0
    """补写 (或改写) 的文件夹数."""
    unchanged: int = 0
    """已是最新、不用动的文件夹数."""
    skipped: int = 0
    """跳过的文件夹数: 还有别的片、已有别人写的 movie.nfo、找不到 NFO 等 (原因见 ``items``)."""
    skipped_busy: int = 0
    """库里有整理 / 删除 / 弃置任务在跑而跳过的文件夹数, 稍后重试."""
    failed: int = 0
    emby_nfo_folders: int = 0
    """检测到 Emby 自建 NFO 的文件夹数: 请关掉 Emby 的 NFO 保存器并删除它们."""
    foreign_folders: int = 0
    """已有不是 Amane 写的 movie.nfo 而没补写的文件夹数: Emby 会读它, 看不到 Amane 的元数据与「弃置」标签."""
    items: list[DiscardMovieNfoItem] = Field(default_factory=list)
    truncated: bool = False


# --- DISCARD DATA PACK ---


class DiscardDataPackPayload(BaseModel):
    """给弃置记录里没有 ``.data`` 包的压缩包补写 ``.data`` (项目数据 zip). 只经 `POST /metadata/discard/data-pack/backfill` 提交,
    且提交时该类型进 ``worker.held_types``, 要用户在任务页放行才会跑."""


class DiscardDataPackItem(BaseModel):
    metadata_id: int
    number: str
    archive: str = ""
    reason: str


class DiscardDataPackResult(BaseModel):
    type: Literal[TaskType.DISCARD_DATA_PACK] = TaskType.DISCARD_DATA_PACK
    written: int = 0
    """补写的 .data 数."""
    internal_written: int = 0
    """写出的 .internal 数."""
    already: int = 0
    """记录里已有 .data 的压缩包数 (不动)."""
    skipped: int = 0
    """跳过的压缩包数: 压缩包不在原位置 / 待上传目录连不上 / .data 位置已被别的文件占着."""
    failed: int = 0
    items: list[DiscardDataPackItem] = Field(default_factory=list, description="跳过与失败的逐条说明 (补写成功的不列)")
    truncated: bool = False


# --- SOURCES BACKFILL ---


class SourcesBackfillPayload(BaseModel):
    """把现有 ``metadata.raw`` 与第 0 期归档补进第一层来源库 (``sources.db``). 只经 `POST /sources/backfill` 提交; 可重跑, 重跑不多出行.

    不加 ``site_keys`` 的全量重跑会把 raw 里被处理过的值 (标题去番号前缀等) 当「更早的版本」插进取代链, 补存量时用 ``site_keys`` 限定站点.
    """

    site_keys: list[str] = Field(
        default_factory=list,
        description="只补这些站点键 (``local_nfo`` 或 ``r18dev:jp`` 这样的完整键, 或站名 ``r18dev``); 留空: 全部",
    )
    include_archive: bool = Field(default=True, description="是否补第 0 期归档 (jsonl)")
    include_resources: bool = Field(default=True, description="是否补图片等资源的下载记录")
    metadata_ids: list[int] = Field(default_factory=list, description="只补这些影片 (``metadata.id``); 留空: 全部")
    read_nfo_files: bool = Field(
        default=False, description="按库根可达性读磁盘上的旧 NFO (只读), 记一次真实观测; 默认关, 要用户决定"
    )
    max_per_second: int = Field(default=5, ge=1, le=200, description="读 NFO 文件的限速: 每秒最多这么多个")
    r18dev_recheck: bool = Field(
        default=False, description="对 r18dev 站点: 逐部重查本机镜像库并记一次真实观测 (只读镜像库, 默认关)"
    )
    all_sites: bool = Field(
        default=False,
        description="不限定站点 (``site_keys`` 留空) 的全量回填必须显式给 true; 接口层校验, 否则 422",
    )
    nfo_after_id: int = Field(
        default=0, ge=0, description="读 NFO 文件从 ``metadata.id`` 大于它的影片续跑 (上次结果的 ``nfo_last_id``)"
    )
    r18dev_after_id: int = Field(
        default=0, ge=0, description="重查 r18dev 从 ``metadata.id`` 大于它的影片续跑 (上次结果的 ``r18dev_last_id``)"
    )
    after_id: int = Field(
        default=0,
        ge=0,
        description="旧写法: 两个可选步骤共用的续跑起点; ``nfo_after_id`` / ``r18dev_after_id`` 非 0 时以它们为准",
    )


class PagesCheckRescrapeSpec(BaseModel):  # (fork)
    """核对完按站补抓 (字段同 ``POST /sources/pages-check/rescrape`` 的请求)."""

    category: str
    site: str
    limit: int = Field(ge=1, le=500)


class SourcesPagesCheckPayload(BaseModel):
    """页面原文对账 (只写任务结果): ``page_fetches`` 里记着的页面哈希在原文库里有没有正文, 当前快照有没有页面. 经 `POST /sources/pages-check` 提交; 带 ``rescrape`` 的经 `POST /sources/pages-check/rescrape` 提交."""

    rescrape: PagesCheckRescrapeSpec | None = Field(
        default=None, exclude_if=lambda v: v is None, description="核对完对缺口影片排单站刮削 (不整理)"
    )  # (fork)


class PagesCheckItemRow(BaseModel):
    category: str
    site_key: str
    subject_kind: str
    subject_key: str
    snapshot_id: int | None = None
    metadata_id: int | None = None
    page_sha256: str | None = None
    url: str | None = None


class SourcesPagesCheckResult(BaseModel):
    type: Literal[TaskType.SOURCES_PAGES_CHECK] = TaskType.SOURCES_PAGES_CHECK
    totals: dict[str, int] = Field(default_factory=dict, description="各类多少 (影片与演员的缺页分开计)")
    by_site: dict[str, dict[str, int]] = Field(default_factory=dict, description="类别 -> 站点键 -> 数量")
    items: list[PagesCheckItemRow] = Field(
        default_factory=list, description="明细 (每类最多 500 条, 完整列表走接口分页)"
    )
    pages_without_store: bool = Field(default=False, description="没接原文库, 无法核对")
    rescrape_submitted: int | None = Field(
        default=None, exclude_if=lambda v: v is None, description="按站补抓排了几部; 只核对的任务没有"
    )  # (fork)


class SourceGapScanPayload(BaseModel):
    """(fork) 「暂时找不到」盘点 (离线, 只写 ``source_gaps``; 见 ``handlers/source_gaps.py``)."""

    version: str = ""
    """排任务时的代码版本: 装上新版本后自动跑一次, 靠它认出跑过没有."""


class SourceGapScanResult(BaseModel):
    type: Literal[TaskType.SOURCE_GAP_SCAN] = TaskType.SOURCE_GAP_SCAN
    films: int = 0
    """判过的影片数."""
    nosource: dict[str, int] = Field(default_factory=dict, description="暂时找不到 (问全了), 按资料项")
    partial: dict[str, int] = Field(default_factory=dict, description="问过的都没有但还有站没问过, 按资料项")


LineageBackfillStep = Literal["group_sha", "translations", "cast"]
"""(fork, Q336) 第二层补记的步骤: 按组字段快照哈希 / 存量译文 / 演员表改动依据 (``lineage/cast_backfill.py``)."""


class LineageBackfillPayload(BaseModel):
    """第二层补记: 补正按组字段来源行的快照哈希, 并给存量译文补记翻译记录. 只读主库与 ``translations.db``, 只写 ``lineage.db``; 可重跑 (幂等).
    只经 `POST /api/lineage/backfill` 提交 (fork, Q336: 以及启动时自动排一次的演员表改动补记)."""

    steps: list[LineageBackfillStep] = Field(default_factory=list, exclude_if=lambda v: not v)
    """(fork, Q336) 只跑这几步; 空 = 全部 (旧载荷照常加载). 演员表改动补记不受「译文缓存为空时提前结束」影响."""


class CastBackfillSummary(BaseModel):
    """(fork, Q336) 演员表改动补记的计数 (``lineage_repairs`` 里 ``cast_changes_backfill_v1`` 一行也记这一份)."""

    films_scanned: int = 0
    batches: int = 0
    """比过的相邻两批名单数."""
    rows_written: int = 0
    rows_skipped: int = 0
    """``event_key`` 已有而跳过的 (重跑、与实时写重叠)."""
    by_certainty: dict[str, int] = Field(default_factory=dict)
    by_reason: dict[str, int] = Field(default_factory=dict)
    backups_read: list[str] = Field(default_factory=list)
    """读过的主库备份 (文件名, 不含路径)."""
    backups_skipped: list[str] = Field(default_factory=list)
    """读不了而跳过的备份 (``文件名: 原因``)."""
    last_metadata_id: int | None = None
    """分页位置 (中断后从这里接着跑)."""
    done: bool = False


class LineageBackfillResult(BaseModel):
    type: Literal[TaskType.LINEAGE_BACKFILL] = TaskType.LINEAGE_BACKFILL
    group_sha_filled: int = 0
    """补回快照哈希的来源行数 (``r18dev:jp`` 这类按组字段); 重复跑为 0."""
    metadata_scanned: int = 0
    translations_matched: int = 0
    """补记了译文记录的字段数 (标签按一个字段算)."""
    translations_ambiguous: int = 0
    """其中同一个输出对应多条缓存行的字段数 (取最近的一条, 备注写「多条候选」)."""
    unmatched_fields: int = 0
    """库里有值但缓存里找不到同样输出的字段数 (原文本来就是中文、手改、缓存已清等)."""
    already_recorded: int = 0
    """已经有当前译文记录而跳过的字段数."""
    cast: CastBackfillSummary | None = None
    """(fork, Q336) 演员表改动补记; 这次没跑这一步为空."""


class SourcesBackfillResult(BaseModel):
    type: Literal[TaskType.SOURCES_BACKFILL] = TaskType.SOURCES_BACKFILL
    metadata_scanned: int = 0
    """读过的影片数."""
    snapshots_seen: int = 0
    """这些影片的 ``raw`` 里站点快照总数."""
    snapshots_empty: int = 0
    """除番号外没有任何字段而没写的快照数."""
    written: int = 0
    """本次新写入 ``snapshots`` 的行数 (含归档导入)."""
    written_by_basis: dict[str, int] = Field(default_factory=dict)
    """本次新写入的行数, 按时间依据 (``task`` / ``import_inferred`` / ``archive``)."""
    duplicates: int = 0
    """已有同样的行 (上次回填写过, 或与实时观测内容相同) 而没写的数."""
    archive_files: int = 0
    archive_rows: int = 0
    """读到的归档行数."""
    failed_writes: int = 0
    """(fork) 没写进来源库的观测次数; 大于 0 时任务记失败, 重跑即可补."""
    archive_skipped: int = 0
    """缺对象 / 站键 / 载荷 / 归档时间而跳过的归档行数."""
    scrape_tasks: int = 0
    """读到的 DONE 的 SCRAPE 任务记录数 (用来补抓取时间)."""
    totals_by_basis: dict[str, int] = Field(default_factory=dict)
    """回填结束时 ``snapshots`` 里各时间依据的总行数."""
    nfo_files_read: int = 0
    """``read_nfo_files`` 读到并解析成功的文件数."""
    nfo_same: int = 0
    """其中解析结果与 raw 里的 ``local_nfo`` 快照一致的 (落成 seen 行)."""
    nfo_changed: int = 0
    """其中与 raw 不一致的 (NAS 上的文件变过, 追加了新快照)."""
    nfo_missing: int = 0
    """库根可达但视频旁找不到 / 解析不了旧 NFO 的片数."""
    nfo_unreadable: int = 0
    """(fork) 目录或 NFO 读不出的视频数; 重跑会再读."""
    unreachable_roots: int = 0
    """库根不可达而跳过的库数."""
    r18dev_rechecked: int = 0
    """``r18dev_recheck`` 重查的影片数."""
    r18dev_recheck_missing: int = 0
    """镜像库里这次查不到的影片数 (只记尝试)."""
    r18dev_hint_conflict: int = 0
    """镜像里查到了, 但与提示 (同号有多个条目时的年份 / 片商 / 演员) 不是同一部片被丢掉的影片数 (只记尝试 ``hint_conflict``, 不计入 ``r18dev_recheck_missing``)."""
    r18dev_edition_info_lost: int = 0
    """库里快照带版本信息 (``edition`` / ``edition_candidates``), 这次按番号查到的新观测却缺了它 (多半是这次拿不到片长, 没能重选到特典 / 分割版) 而不写快照的影片数, 只记尝试 ``edition_info_lost``."""
    r18dev_hint_ambiguous: int = 0
    """同号有兄弟条目、却拿不出能区分这一部片的线索 (``can_distinguish`` 为假) 的影片数: 与日常刮削一样不采用站点结果, 只记尝试 ``hint_ambiguous``."""
    r18dev_exact_hits: int = 0
    """按库里快照的 content_id 精确查到 (就是库里那一版, 不过年份提示) 的影片数; 其余退回按番号查."""
    r18dev_edition_mismatch: int = 0
    """镜像库里查到的是同号的另一版 (内容 id 对不上), 只记尝试 ``edition_mismatch``, 不写快照."""
    nfo_own_output: int = 0
    """磁盘上的 NFO 是 Amane 自己写的, 不当旧 NFO 记快照 (只记尝试 ``own_output``)."""
    nfo_last_id: int = 0
    """读 NFO 文件处理到的最后一部影片 id; 中断 (含取消 / 崩溃) 后填进 ``nfo_after_id`` 续跑."""
    r18dev_last_id: int = 0
    """重查 r18dev 处理到的最后一部影片 id; 中断后填进 ``r18dev_after_id`` 续跑."""
    resources_scanned: int = 0
    """读过的 ``resources`` 行数 (``derived:`` 与非 http(s) 网址除外)."""
    resource_rows_seen: int = 0
    """这些行补出的下载记录总数 (当前版本、``history`` 旧版本、``sr_legacy``)."""
    resource_written: int = 0
    """本次新写入 ``resource_fetches`` 的行数."""
    resource_written_by_basis: dict[str, int] = Field(default_factory=dict)
    """本次新写入的下载记录, 按时间依据 (``task`` / ``import_inferred``)."""
    resource_duplicates: int = 0
    """已有同样的下载记录 (上次回填写过) 而没写的数."""
    resource_totals_by_basis: dict[str, int] = Field(default_factory=dict)
    """回填结束时 ``resource_fetches`` 里各时间依据的总行数."""
    backup: str | None = None
    """回填前对 ``sources.db`` 做的备份文件; 库还不存在时为空."""


# --- RECOMPUTE ---


class RecomputePayload(BaseModel):
    """离线重算: 用来源库里的当前快照、按当前规则与设置, 在沙盒里把刮削管线算一遍, 与主库里这部片当前的值比对, 结果记进第二层的重算表.

    不请求网站、不读 NAS、不写主库 / ``field_values`` / ``identity_judgments`` / NFO / 图片, 不排后续任务 (``adopt_differs`` 除外); 默认不调模型 (需要模型才算得出的字段只记「需要模型」).
    只经 ``POST /api/recompute`` 提交."""

    scope: Literal["all", "metadata_ids", "rule_change_id", "stale_since"] = "all"
    metadata_ids: list[int] = Field(default_factory=list, description="scope=metadata_ids 时的影片 id")
    rule_change_id: str | None = Field(
        default=None, description="scope=rule_change_id: 规则变更登记编号 (如 PR142), 范围是还没按它重跑过的影片"
    )
    stale_since: datetime | None = Field(
        default=None, description="scope=stale_since: 最近一次判定早于这个时刻 (或没有判定) 的影片"
    )
    fields: list[Literal["actors", "tags", "studio", "dates", "translation", "rating"]] = Field(
        default_factory=list,
        description="只重算这些字段组有值的影片 (演员 / 标签 / 片商与发行商 / 发行日期 / 上次因没开模型而没法翻译或做打码还原裁决的 / 综合评分), 多选取并集; 空 = 不按字段缩小. 与 scope 取交集, 比对仍是整片",
    )
    sites: list[str] = Field(
        default_factory=list,
        description="只重算 raw 里有这些来源站快照的影片 (站键, 多选取并集; 站的快照变了 / 站的规则改了时用); 空 = 不按来源站缩小. 与 scope 取交集",
    )
    reparse_sites: list[str] = Field(
        default_factory=list,
        description="(fork) 重算之前先用存着的原文把范围内影片在这些来源上的快照重新解析一遍 (不联网; 站键不带语言后缀, 见 sources/reparse.py); 解析代码改了时用",
    )
    reuse_cache: bool = Field(
        default=True,
        description="输入 (主库当前值、各站快照、规则设置与代码版本) 与上次一样、且上次结果是「需要模型」的片, 直接沿用上次结果、不再重跑管线; 关掉 = 一律重算",
    )
    allow_model_calls: bool = Field(
        default=False, description="允许调用模型 (翻译 / 裁决); 默认不调, 需要模型的字段只记「需要模型」"
    )
    max_per_second: int = Field(
        default=30, ge=1, le=200, description="每秒最多重算这么多部 (几个子进程合计; 4 个子进程约 17 部/秒)"
    )
    concurrency: int = Field(
        default=4,
        ge=1,
        le=16,
        description="(fork) 同时重算几部 (分给子进程时是每个子进程几部): 一部的大部分时间在等数据库读数, 几部交错跑能把等待叠起来; 1 = 一部接一部. 允许调模型且只在本进程算时不超过 llm.max_concurrency",
    )
    processes: int | None = Field(
        default=None,
        ge=1,
        le=16,
        description="(fork) 分给几个子进程算 (一个进程只用得上一个 CPU 核); 空 = 自动 (影片够多时取逻辑核数的三分之一, 最多 6), "
        "1 = 只在本进程算. 允许调模型时子进程共用一份模型并发名额 (llm.max_concurrency 与 CLI 并发上限)",
    )
    batch: int = Field(default=200, ge=1, le=2000, description="每批部数; 每批结束写一次进度与结果")
    run_id: str | None = Field(default=None, description="续跑: 沿用这次运行的编号与计数, 从它记下的位置接着做")
    after_id: int | None = Field(default=None, description="只做 id 大于它的影片 (续跑时缺省取这次运行记下的 last_id)")
    adopt_differs: bool = Field(
        default=False,
        description="(fork) 跑完后对「有差异」的片排离线采用 (有字段从有值变成空的不采用, 留给人审); 规则登记的自动重跑用 (handlers/rule_rerun.py)",
    )
    rule_change_ids: list[str] = Field(
        default_factory=list,
        description="(fork) 这次重算替哪些规则登记重跑: 重算与采用都做完后记成已重跑 (handlers/facet_rule_rerun.py)",
    )


class RecomputeResult(BaseModel):
    type: Literal[TaskType.RECOMPUTE] = TaskType.RECOMPUTE
    affected_only: bool = Field(default=False, description="(fork) 规则重跑只算了受影响的片 (``total`` 部), 不是整库")
    run_id: str = ""
    scope: str = "all"
    total: int = 0
    """这次范围内的影片数."""
    done: int = 0
    same: int = 0
    differs: int = 0
    needs_model: int = 0
    failed: int = 0
    no_online_source: int = 0
    """只有旧 NFO 快照、没有任何网上来源、在线刮削也找不到的片数 (单列, 不计入 ``failed``)."""
    by_field: dict[str, int] = Field(default_factory=dict, description="差异按字段计数")
    blocked_side_effects: dict[str, int] = Field(default_factory=dict, description="沙盒里跳过的写操作及涉及的片数")
    needs_model_fields: dict[str, int] = Field(
        default_factory=dict,
        description="因为要模型 (离线又没开模型) 而没法重算的字段 -> 涉及的片数 (简介 plot 等), 不计入差异",
    )
    legacy_reviews: int = 0
    """库里还留着旧 NFO 判定行、采用后会结案的片数 (这些片算 ``differs``)."""
    source_changed: int = 0
    """值没变但来源从旧 NFO 改成网上来源的片数 (这些片算 ``differs``)."""
    reused: int = 0
    """输入没变、直接沿用上次「需要模型」结果的片数 (没有重跑管线)."""
    last_id: int | None = None
    complete: bool = False
    """范围内的片都算过 (取消 / 中断时为假, 用 ``run_id`` 续跑)."""
    duration_s: float = 0.0
    processes: int = 1
    """(fork) 实际用了几个进程算 (1 = 本进程; 子进程起不来退回本进程时也是 1)."""
    auto_adopted: int = 0
    """(fork) ``adopt_differs`` 时排了离线采用的片数."""
    auto_held: list[int] = Field(default_factory=list)
    """(fork) ``adopt_differs`` 时因有字段从有值变成空而没自动采用、留给人审的影片 id."""
    translation_retries: int = 0
    """(fork) ``adopt_differs`` 且允许调模型时, 简介译文不合格而排到队尾重译的片数."""


# --- OUTPUTS CHECK ---


class OutputsCheckPayload(BaseModel):
    """核对成果清单 (``outputs.db``) 里 amane 写到媒体库的东西现在还在不在、有没有被改: 只读, 不改 NAS, 不修复. 只经 `POST /outputs/check` 提交."""

    library_id: int | None = Field(default=None, description="只核对这个库 (留空: 全部库)")
    metadata_id: int | None = Field(default=None, description="只核对这部片 (留空: 全部)")
    kind: str | None = Field(default=None, description="只核对这种成果 (nfo / poster / fanart / ...; 留空: 全部)")
    max_per_second: int = Field(
        default=20, ge=1, le=200, description="读 NAS 的限速: 同一时刻只读一个文件, 每秒最多这么多个"
    )


class OutputsCheckProblem(BaseModel):
    id: int = Field(description="清单行 id")
    path: str
    kind: str
    library_id: int | None = None
    metadata_id: int | None = None
    number: str | None = None
    status: str = Field(description="missing / modified / replaced / unreadable")
    detail: str | None = Field(default=None, description="说明; NFO 被改时是和清单原文的差异摘要")


class OutputsCheckResult(BaseModel):
    type: Literal[TaskType.OUTPUTS_CHECK] = TaskType.OUTPUTS_CHECK
    scanned: int = 0
    """核对的当前行数 (只含清单认为路径上应有东西的行)."""
    ok: int = 0
    missing: int = 0
    modified: int = 0
    replaced: int = 0
    unreadable: int = 0
    not_expected: int = 0
    """当前行记的是删除 / 挪走 / 撤回 (路径上不该有 amane 的产物), 没核对的行数 (按筛选条件算)."""
    by_library: dict[str, dict[str, int]] = Field(default_factory=dict)
    """库 id (没记库的是 ``unknown``) → 状态 → 条数."""
    by_kind: dict[str, dict[str, int]] = Field(default_factory=dict)
    """成果种类 → 状态 → 条数."""
    problems: list[OutputsCheckProblem] = Field(default_factory=list)
    """不是一致的行 (最多 200 条; 完整明细按 `GET /outputs?check_status=problem` 分页看)."""
    truncated: bool = False
    unrecorded: int = 0
    """核对时清单里「有 N 次写盘没记进清单」的累计次数."""
    unreachable_roots: list[str] = Field(default_factory=list)
    """核对时读不到的库根 (其下的行记为 unreadable, 不当作丢了)."""
    duration_s: float = 0.0


# --- OUTPUTS STALE CHECK ---


class OutputsStaleCheckPayload(BaseModel):
    """NFO 过期检查: 成果清单里每份 NFO 写出时的依据 (值 / 来源 / 设置) 对照主库现状. 只读清单、第二层与主库, 不读 NAS, 不排整理. 只经 `POST /outputs/stale-check` 提交."""

    library_id: int | None = Field(default=None, description="只检查这个库 (留空: 全部库)")
    metadata_id: int | None = Field(default=None, description="只检查这部片 (留空: 全部)")
    metadata_ids: list[int] = Field(
        default_factory=list,
        exclude_if=lambda v: not v,
        description="(fork) 只检查这些片: 自动合并 / 改名后按受影响的片排的 (handlers/nfo_follow.py), 多次合并并进同一条排队中的任务",
    )


class OutputsStaleProblem(BaseModel):
    id: int = Field(description="清单行 id")
    path: str
    library_id: int | None = None
    metadata_id: int | None = None
    number: str | None = None
    status: str = Field(description="stale_values / stale_settings")
    changed_fields: list[str] = Field(default_factory=list, description="值变了的 NFO 字段")


class OutputsStaleCheckResult(BaseModel):
    type: Literal[TaskType.OUTPUTS_STALE_CHECK] = TaskType.OUTPUTS_STALE_CHECK
    checked: int = 0
    """检查的 NFO 当前行数."""
    counts: dict[str, int] = Field(
        default_factory=dict,
        description="状态 -> 条数 (current / stale_values / stale_settings / sources_changed_only / no_basis / metadata_gone / lineage_unavailable)",
    )
    by_library: dict[str, dict[str, int]] = Field(default_factory=dict)
    by_field: dict[str, int] = Field(default_factory=dict, description="值变了的字段 -> 涉及的 NFO 数")
    problems: list[OutputsStaleProblem] = Field(
        default_factory=list, description="需要重写的 NFO (最多 200 条; 完整明细按 `GET /outputs/stale` 分页看)"
    )
    truncated: bool = False
    duration_s: float = 0.0


# --- CLEANUP ---


class CleanupPayload(BaseModel):
    remove_missing_files: bool = Field(default=True, description="删除磁盘上不存在的 MediaFile 记录 (不触碰 Metadata)")
    remove_unreferenced_resources: bool = Field(
        default=True, description="删除不被任何 Metadata URL 字段引用的 Resource (含派生裁剪)"
    )


class CleanupResult(BaseModel):
    type: Literal[TaskType.CLEANUP] = TaskType.CLEANUP
    files_removed: int
    resources_removed: int
    files_kept: int = 0
    """(fork) 看不到、但因库文件夹读不到或数量异常而没有删除的记录数."""


# --- UPSCALE ---


class UpscalePayload(BaseModel):
    max_dim_threshold: int | None = None
    """覆盖 sr.max_dim_threshold; None 沿用配置."""
    max_bytes_threshold: int | None = None
    """覆盖 sr.max_bytes_threshold; None 沿用配置."""
    limit: int = 200
    """单次最多处理的资源数; 超出则本批结束, 避免长时间占用 worker."""


class UpscaleResult(BaseModel):
    type: Literal[TaskType.UPSCALE] = TaskType.UPSCALE
    scanned: int
    upscaled: int
    skipped: int
    failed: int
    enabled: bool = True
    """``sr.enabled`` 关闭时任务不运行, 为假."""
    stop_reason: str | None = None
    """``gpu_busy``: 显存被翻译占着, 提前停下. ``sr_disabled``: 运行中超分开关被关掉."""


# --- POSTER_UPSCALE ---


class PosterUpscalePayload(BaseModel):
    """批量补做海报超分. 范围不给 = 全部库; 判定见 ``handlers/poster_upscale.py``."""

    library_id: int | None = Field(
        default=None,
        description="只处理该库的影片; 缺省为全部库",
        json_schema_extra={"x-widget": "LibraryPicker"},
    )
    media_file_ids: list[int] | None = Field(default=None, description="只处理这些影片文件的海报; 缺省不限")
    limit: int | None = Field(default=None, ge=1, description="单次最多尝试超分的海报数 (成功与失败都计); 空表示不限")
    window_start: str | None = Field(
        default=None,
        pattern=r"^([01]\d|2[0-3]):[0-5]\d$",
        description=(
            "开始时刻, 本机时间 HH:MM; 须与 window_end 成对给出 (只给一个 422). 开跑时与每张之前不在 [开始, 截止) 内就停 "
            "(定时补跑、暂停后晚开跑都不会在白天跑); 可跨午夜, 例: 02:00-08:00"
        ),
    )
    window_end: str | None = Field(
        default=None,
        pattern=r"^([01]\d|2[0-3]):[0-5]\d$",
        description=(
            "截止时刻, 本机时间 HH:MM (取开跑之后最近的那个时刻). 到点做完当前这张就停, 剩余的下次接着做; "
            "例: 定时 02:00 开跑, 填 08:00. 缺省不限"
        ),
    )
    deadline: datetime | None = Field(
        default=None, description="截止的绝对时刻 (无时区按本机时间); 与 window_end 同时给出时取更早的"
    )
    force: bool = Field(
        default=False,
        description=(
            "已超分的海报, 若超分时用的参数 (预设、放大倍数、输出格式、质量) 与当前设置不同, 就从原图重新超分; "
            "参数相同的不重做. 默认只处理还没超分的"
        ),
    )

    @model_validator(mode="after")
    def _window_is_a_pair(self) -> PosterUpscalePayload:
        if (self.window_start is None) != (self.window_end is None):
            raise ValueError("window_start 与 window_end 须成对给出 (要么都给, 要么都不给)")
        return self


class PosterUpscaleResult(BaseModel):
    type: Literal[TaskType.POSTER_UPSCALE] = TaskType.POSTER_UPSCALE
    enabled: bool = True
    """``sr.enabled`` 关闭时为假: 只做旧资源修复 (取回被就地覆盖的原图, 与超分开关无关), 不超分."""
    candidates: int = 0
    """待超分的海报资源数 (去重后)."""
    upscaled: int = 0
    failed: int = 0
    skipped: int = 0
    """尝试时发现已超分或文件缺失等而跳过的数."""
    placed: int = 0
    """已整理影片的库内海报被更新的文件数."""
    place_failed: int = 0
    """库内海报更新失败的文件数."""
    place_kept: int = 0
    """库内已有海报且开着「保留已有图片」而没替换的文件数."""
    notes: list[str] = Field(default_factory=list)
    """跳过项的原因 (最多 20 条)."""
    stop_reason: str | None = None
    """提前停下的原因: ``deadline`` 到截止时刻; ``outside_window`` 不在 [window_start, window_end) 内; ``sr_disabled`` 运行中超分开关被关掉;
    ``gpu_busy`` 显存被翻译 / LLM 任务占着 (没给截止时刻, 或 worker 并发只有 1 不能空占);
    ``repair_aborted`` 旧资源修复阶段连续多次下载失败 (多半是网络 / 代理问题), 本次中止."""
    legacy_total: int = 0
    """开跑时带旧标记 (早先就地覆盖了原图) 的资源数."""
    repaired: int = 0
    """旧资源修复: 原图已从来源取回写回原位、清掉标记的数 (含海报、封面等)."""
    repair_failed: int = 0
    """旧资源修复失败的数 (下载失败、占位图、尺寸不符、写回失败); 记失败时间, 之后按退避再试."""
    repair_backoff: int = 0
    """仍在失败退避期、本次没有重试的旧资源数."""
    recropped: int = 0
    """随原图修复而重新裁切的派生海报数."""
    recrop_failed: int = 0
    """无法自动重新裁切的派生资源数 (手动裁切框、源图取不回等); 手动裁切框记「无法重建」标记, 之后不再重试."""
    place_pending: int = 0
    """超分已完成但库内放图失败、留待下次重试放图的海报数."""
    remaining: int = 0
    """提前停下时还没处理的海报数 (下次运行接着做)."""
    unloaded: list[str] = Field(default_factory=list)
    """为让出显存而卸载的 Ollama 模型."""


# --- SEMANTIC_INDEX ---


class SemanticIndexPayload(BaseModel):
    limit: int | None = Field(default=None, ge=1)
    """单次最多处理的条目数; None 表示全库."""
    force: bool = False
    """True 时忽略 (resource_url, content_hash) 未变的跳过判据, 全部重算."""
    kinds: list[EmbeddingKind] = Field(default_factory=lambda: list(EmbeddingKind), min_length=1)
    """要建立向量的图片来源."""


class SemanticIndexResult(BaseModel):
    type: Literal[TaskType.SEMANTIC_INDEX] = TaskType.SEMANTIC_INDEX
    scanned: int
    indexed: int
    skipped: int
    missing: int
    failed: int


class SemanticBenchmarkPayload(BaseModel):
    """留空: 样本与轮次固定, 由服务决定."""


class SemanticBenchmarkResult(BaseModel):
    type: Literal[TaskType.SEMANTIC_BENCHMARK] = TaskType.SEMANTIC_BENCHMARK
    backend: str
    """推理后端展示名."""
    model: str
    """模型展示名."""
    images_per_second: float
    """端到端编码速度 (解码 + 推理)."""
    query_ms: float
    """单次查询的文本编码耗时中位数."""
    load_ms: float
    """本次测试冷加载两塔的耗时; 测试前已加载则为 0."""
    samples: int
    """参与测量的图片数."""
    measured_at: str
    """测量完成的本地时间 (ISO 8601)."""


# --- R18 IMPORT ---


class R18ImportPayload(BaseModel):
    force: bool = False
    """忽略已导入版本的元数据比对, 强制重新导入."""
    import_now: bool = False
    """(fork) 手动导入: 设置里没开自动导入时, 有新数据包也导入 (``force`` 隐含它)."""
    allow_lost_hits: bool = False
    """(fork) 本库影片查不到的超过门槛也照样换库 (只记不拒)."""


R18ImportStatus = Literal[  # (fork)
    "no_url",
    "unchanged",
    "remote_late",
    "update_available",
    "skipped_version",
    "imported",
    "external_unchanged",
    "external_first",
    "external_checked",
]


class R18ImportResult(BaseModel):
    type: Literal[TaskType.R18_IMPORT] = TaskType.R18_IMPORT
    imported: bool
    """False 表示没有换库 (见 ``status``), 不是导入失败."""
    etag: str | None = None
    """远端这份 dump 的 ETag."""
    status: R18ImportStatus | None = None
    """(fork) 这次的结局; 旧任务记录没有."""
    dump_date: str | None = None
    """(fork) 远端最新一份数据包的日期."""
    checked: int = 0
    """(fork) 换库前比对过的本库影片数 (= 下面四项 + ``both_missing``)."""
    unchanged: int = 0  # (fork) ↓ 比对分类
    changed: int = 0
    newly: int = 0
    lost: int = 0  # (fork) ↑
    both_missing: int = 0
    """(fork) 新旧两版都查不到的部数."""
    lost_numbers: list[str] = Field(default_factory=list)
    """(fork) 查不到了的番号 (前 ``R18_LOST_SAMPLE_LIMIT`` 个; 全部在清单文件里)."""
    affected_file: str | None = None
    """(fork) 受影响清单 (相对数据目录)."""
    next_check_at: str | None = None
    """(fork) 远端还没出新包时, 打算再查一次的时刻 (由下一次定时检查照办)."""


R18_LOST_SAMPLE_LIMIT = 50  # (fork) 结果里列出的查不到番号上限


# --- R18 ROLLBACK ---


class R18RollbackPayload(BaseModel):
    """(fork) 退回上一版 r18.dev 库."""


class R18RollbackResult(BaseModel):
    type: Literal[TaskType.R18_ROLLBACK] = TaskType.R18_ROLLBACK
    dump_date: str | None = None
    """换回来的那一版的数据包日期."""
    skipped_etag: str | None = None
    """被换下的那一版的 ETag, 之后定时检查不自动导入它."""


# --- FACET NAMES SYNC ---

FACET_NAMES_SAMPLE_LIMIT = 50
"""结果里列出的库内改名 / 合并 / 被拒绝 / 自检等条数上限 (每类); 全量见任务日志 (改名与合并逐条记 info)."""


class FacetNamesSyncPayload(BaseModel):
    """片商 / 厂牌显示名映射 (只改数据库, 不写 NFO、不触发整理)."""

    dry_run: bool = Field(
        default=False, description="只预览: 算出会新增 / 改 / 删的规则与会改名 / 合并的库内实体, 不写库"
    )
    revert_task_id: int | None = Field(
        default=None,
        ge=1,
        description="撤回这个任务号的同步 (而不是做同步): 逐片按第二层记录的前值改回、规则恢复原状, 并给涉及的牌子记「撤销过」标记 (之后的同步跳过它们). 先预演 (dry_run) 再执行",
    )


class FacetNamesChange(BaseModel):
    """库内一个名字会被改掉: 改名 (显示名在库里还没有实体) 或并入已有的显示名实体."""

    old: str
    new: str
    films: int
    """用旧名的影片数."""
    action: Literal["rename", "merge"]


class FacetNamesRejected(BaseModel):
    """库里一个名字想改成显示名但被拒绝 (实体已被并发删掉、名字被并发占用又合并不了等); 保持原名, 重跑会再试."""

    old: str
    new: str
    reason: str


class FacetNamesMultiple(BaseModel):
    """同步结束后自检: 同一个显示名在库里仍有多个名字."""

    display: str
    names: list[str]


class FacetNamesRemovedTarget(BaseModel):
    """被删的自动规则的目标在库里仍有实体: 删规则不会把已改的名字改回去, 新刮的片会带着旧名回来."""

    source: str
    target: str
    films: int


class FacetNamesFallbackEvidence(BaseModel):
    """显示名退位: 设置顺序里想用的来源的名字被别的 r18dev 牌子占着, 退到下一个不被占的写法."""

    wanted: str
    """原来要的来源 (``en`` / ``ja``)."""
    used: str
    """实际用的来源."""
    contested_with: list[int] = Field(default_factory=list)
    """占着那个名字的别的牌子的 r18dev id."""


class FacetNamesByFilmRule(BaseModel):
    """这次按片写 (或改) 的名字级规则: 名字下的片在 r18dev 里全指向同一个牌子 (认到的片 >= 2 且不少于总片数的一半)."""

    name: str
    target: str
    films: int
    """库里带这个名字的总片数."""
    resolved: int
    """其中在 r18dev 里认到牌子的片数."""
    not_in_r18: int
    no_brand: int
    contested_with: list[int] = Field(default_factory=list)
    """牌子的所有显示名来源都被别的 r18dev 牌子占着、因这些牌子在库里都不存在才启用时, 它们的 r18dev id."""
    twins: list[int] = Field(default_factory=list)
    """牌子是两个孪生牌子并成的 (同一家的配信 / 通販两套编号): 并起来的全部 r18dev id."""
    display_fallback: FacetNamesFallbackEvidence | None = None


class FacetNamesExtraRule(BaseModel):
    """启用了争用牌子后, 牌子里没被争用的名字补写的规则 (没有按片依据, 库里有没有这个名字都写)."""

    name: str
    target: str
    contested_with: list[int] = Field(default_factory=list)


class FacetNamesTwin(BaseModel):
    """两个 r18dev 牌子名字比对键争用、dvd_id 重合够多 (同一家的配信 / 通販两套编号), 并成一个牌子."""

    names: list[str]
    ids: list[int]
    display: str | None = None
    """并成之后的显示名 (没有显示名的牌子为空)."""


class FacetNamesDisplayFallback(BaseModel):
    """显示名退位的牌子: 想用的名字被别的 (非孪生) r18dev 牌子占着, 改用下一个不被占的写法."""

    names: list[str]
    display: str
    wanted: str
    """原来要的来源 (``en`` / ``ja``)."""
    used: str
    wanted_name: str | None = None
    """原来要的那个名字."""
    contested_with: list[int] = Field(default_factory=list)


class FacetNamesFilmChange(BaseModel):
    """片级改动: 名字下的片指向两个及以上牌子, 这部片按它自己的牌子改名 (不写规则)."""

    number: str
    old: str
    new: str


class FacetNamesByFilmConflict(BaseModel):
    """有片指向别的牌子, 请人看: 规则保留的 (``rule_removed`` 为假) 那些片没动 (``moved`` 部除外); 规则已删的 (原始快照证明来源名两家共用) 能认回的片已按片改回自己牌子的显示名."""

    name: str
    target: str
    """规则现在指向的显示名."""
    others: list[str]
    """那些片指向的别的牌子 (显示名)."""
    films: int
    contested: bool = False
    """那些牌子正是规则的牌子的争用对象 (争用牌子的片落进了启用牌子的显示名)."""
    samples: list[str] = Field(default_factory=list)
    """样例番号 (指向别的牌子的片)."""
    rule_removed: bool = False
    """这次同步已把这个名字的规则删掉 (原始快照证明来源名两家共用), 或根本没有规则可保留 (启用的争用牌子的显示名)."""
    moved: int = 0
    """``films`` 里已按片改成它自己牌子的显示名的部数 (其余没动)."""
    suspect: bool = False
    """规则牌子可能有误: 这个名字下指向别家的片 (``films``) 比指向规则牌子的片 (``own_films``) 还多. 只提示, 不改规则; 列在冲突清单最前面."""
    own_films: int = 0
    """本家的片数: 名字下现在指向规则牌子的片, 和规则写下时认到本牌子的片 (改名之后已不在这个名字下) 里取大的 (只在 ``suspect`` 时有意义)."""


class FacetNamesSnapshotMismatch(BaseModel):
    """快照里的 r18dev 牌子编号和同步现查的编号不一致、而且重刮会变 (r18dev 数据包更新之后、这部片重刮以前): 这部片要用强制刷新 (不用元数据缓存) 重刮 (普通刮削复用库里的 r18dev 快照, 牌子编号不会更新).

    只有「强制刷新」才会更新快照里的牌子编号; 取值站是 r18dev 的片 (``r18_sourced``) 只列出同步真正查到的 (按需比较的取舍, 不为没用到的片多查).

    刮削核对用快照里的编号, 同步用现查的; 重刮之前同步按快照里的编号判断这部片 (和刮削一致): 只列出来, 不给它写片级改动、不记逐片结论,
    也不因它整体改名或改规则. 同一牌子的两个编号、刮削与同步选了不同行 (content_id 不同) 的片不列 (重刮也不会变).
    """

    metadata_id: int
    number: str
    snapshot_id: int
    """快照里记的牌子编号."""
    snapshot_brand: str | None = None
    """快照里的编号对应的牌子 (显示名, 没有显示名用它的名字; 现在的数据包里认不出来为空)."""
    live_id: int
    """同步现查 r18dev 得到的牌子编号."""
    live_brand: str | None = None
    r18_sourced: bool = False
    """这个字段取自 r18dev (值本身可能就是旧的, 最需要用强制刷新 (不用元数据缓存) 重刮); 只列出同步真正查到的片: 不固定快照编号, 同步照现查的牌子改, 单独标出."""


class FacetNamesDisplayChange(BaseModel):
    """牌子的显示名和上次同步 (规则依据里) 的不一样, 或这次票数最多的写法想换却没明显占多数、保持了原显示名 (``held``)."""

    names: list[str]
    old: str
    """上次的显示名."""
    new: str
    """这次用的显示名."""
    leader: str
    """库里 DMM 快照里票数最多的写法 (没有 DMM 票时同 ``new``)."""
    basis: str = ""
    """这次显示名取自的来源 (``dmm`` / ``ja`` / ``en`` / ``manual``)."""
    votes: dict[str, int] = Field(default_factory=dict)
    """各 DMM 写法的票数 (前若干种)."""
    held: bool = False
    """票数最多的写法没超过全部票数的 2/3 或不足 3 部, 保持了原显示名 (不跟着票数来回翻)."""


class FacetNamesRawGuarded(BaseModel):
    """名字比对按名字直接写出的规则被原始快照否掉: 库里有片的某个站点快照 (含旧 NFO) 里这个字段写着这个来源名、可它在 r18dev 里属于别的牌子.
    规则没写 (已有的删掉), 改成逐片处理."""

    name: str
    """来源名."""
    target: str
    """规则本来要并进的显示名."""
    others: list[str]
    """那些片指向的别的牌子 (显示名)."""
    films: int
    samples: list[str] = Field(default_factory=list)
    moved: int = 0
    """这次已按片改成各自牌子显示名的片数 (被旧规则并错的片改回去)."""


class FacetNamesSideEvidence(BaseModel):
    """旁证不一致: 不是这些片取值的站 (母公司、发行方、没被采用的旧 NFO) 在快照里把规则的来源名写成了别的牌子的片. 不挡规则, 只列出来供人核对."""

    name: str
    target: str
    site: str
    """写出不一致的站 (``Metadata.raw`` 的键)."""
    films: int
    samples: list[str] = Field(default_factory=list)
    """样例番号."""


class FacetNamesRevertedSkip(BaseModel):
    """同步被撤回过的牌子: 不动规则、不改名, 清掉「撤销过」标记后才重新处理."""

    names: list[str]
    ids: list[int] = Field(default_factory=list)


class FacetNamesManualBrand(BaseModel):
    """显示名来自手动规则的牌子 (手动规则可能是迁移前的旧规则或重名查重的自动合并写的, 真跑前请核对)."""

    names: list[str]
    display: str
    conflict: bool = False
    """显示名的比对键还属于别的牌子, 这个牌子不处理 (未映射原因 manual_conflict)."""


class FacetNamesKindOutcome(BaseModel):
    """片商或厂牌一类的结果."""

    brands: int = 0
    """r18dev 里的牌子数 (名字写法相同的行已并成一个)."""
    skipped_brands: int = 0
    """显示名对不上唯一牌子等原因, 整个不处理的牌子数."""
    rules_wanted: int = 0
    """这次算出的自动规则总数."""
    rules_added: int = 0
    rules_changed: int = 0
    rules_removed: int = 0
    rules_stamped: int = 0
    """规则内容没变, 只补上了原来是空的导入时间 (不算改动)."""
    display_changes: list[FacetNamesDisplayChange] = Field(default_factory=list)
    """显示名和上次不一样 (或想换而保持) 的牌子 (只列前若干个)."""
    display_changes_total: int = 0
    raw_guarded: list[FacetNamesRawGuarded] = Field(default_factory=list)
    """名字级规则被原始快照否掉、改成逐片处理的名字 (只列前若干个)."""
    raw_guarded_total: int = 0
    side_evidence: list[FacetNamesSideEvidence] = Field(default_factory=list)
    """旁证不一致 (只列前若干个): 非取值站的快照把规则的来源名写成了别的牌子, 不挡规则."""
    side_evidence_total: int = 0
    film_rules: int = 0
    """这次实际新记 (或改写) 的逐片结论条数 (一部片可有几条: 改前的名字加各站快照里的写法; 预演是按同一集合预算的预计条数, 不看库里已有的, 真跑可能比预演多): 逐片改名的片重刮时仍套用 (``facet_film_rules``)."""
    snapshot_mismatches: list[FacetNamesSnapshotMismatch] = Field(default_factory=list)
    """快照里的牌子编号和现查的不一致、要用强制刷新 (不用元数据缓存) 重刮的片 (只列前若干个)."""
    snapshot_mismatches_total: int = 0
    reverted_skip: list[FacetNamesRevertedSkip] = Field(default_factory=list)
    """同步被撤回过、这次跳过的牌子 (只列前若干个)."""
    reverted_skip_total: int = 0
    unmapped_reverted_skip: int = 0
    """其中所属牌子的同步被撤回过 (``reverted_skip``) 的名字数."""
    entities_renamed: int = 0
    entities_merged: int = 0
    films_changed: int = 0
    """库里改了名字的影片数 (实体改名 / 并入的 + 片级改动的)."""
    unmapped: int = 0
    """库里在用、但 r18dev 里没有对应或对应不唯一的名字数 (清单见 ``GET /facets/{kind}/unmapped``)."""
    kept_japanese: int = 0
    """(fork) 认得出牌子但没有可用英文名、保持日文的名字数; 不含在 ``unmapped`` 里, 同一份清单里一并列出."""
    unmapped_multiple: int = 0
    """其中对应不唯一 (多个牌子) 的名字数."""
    unmapped_manual_conflict: int = 0
    """其中显示名来自手动规则、却属于别的牌子 (不新写规则、不并入, 交人定) 的名字数."""
    unmapped_not_in_r18: int = 0
    """其中按片反查也没结论: 库里带这个名字的片 r18dev 都没有."""
    unmapped_no_brand_in_r18: int = 0
    """其中 r18dev 有这些片, 却没有牌子编号 (maker_id / label_id 为空)."""
    unmapped_contested_in_library: int = 0
    """其中片指向的牌子只因显示名被别的 r18dev 牌子占着而被跳过, 而争用的牌子在库里也有 (不猜)."""
    unmapped_split: int = 0
    """其中片指向多个牌子 (或认到的片太少不写名字级规则), 认到牌子的片已按片改了, 仍剩认不到的片."""
    unmapped_by_film_conflict: int = 0
    """其中已有按片规则的来源名又出现、却有片指向别的牌子 (规则保留、片不动)."""
    unmapped_owner_mismatch: int = 0
    """其中名字本身属于某些 r18dev 牌子, 片在 r18dev 里指向的却是别的牌子 (不是这个名字的拥有者, 不猜)."""
    by_film_rules: int = 0
    """这次按片新写 (或改) 的名字级规则数 (名字下的片全指向同一个牌子; 已有的原样保留不计)."""
    by_film_rule_items: list[FacetNamesByFilmRule] = Field(default_factory=list)
    extra_rules: int = 0
    """启用争用牌子后补写 (或改) 的规则数 (没有按片依据)."""
    extra_rule_items: list[FacetNamesExtraRule] = Field(default_factory=list)
    twin_brands: list[FacetNamesTwin] = Field(default_factory=list)
    """库里用到的名字所在的孪生牌子 (只列前若干个)."""
    twin_brands_total: int = 0
    display_fallbacks: list[FacetNamesDisplayFallback] = Field(default_factory=list)
    """库里用到的名字所在、显示名退位的牌子 (只列前若干个)."""
    display_fallbacks_total: int = 0
    film_changes: int = 0
    """片级改动数: 名字下的片指向两个及以上牌子, 每部认到牌子的片改成自己牌子的显示名 (也计入 ``films_changed``)."""
    film_change_items: list[FacetNamesFilmChange] = Field(default_factory=list)
    by_film_conflicts: list[FacetNamesByFilmConflict] = Field(default_factory=list)
    """已有按片规则的来源名又出现、且有片指向别的牌子的名字 (规则保留、片不动, 只列前若干个)."""
    by_film_conflicts_total: int = 0
    changes: list[FacetNamesChange] = Field(default_factory=list)
    truncated: bool = False
    rejected: int = 0
    """真跑时被拒绝的改名 / 并入数 (有拒绝时任务标为失败); 预演恒为 0."""
    rejected_items: list[FacetNamesRejected] = Field(default_factory=list)
    still_multiple: list[FacetNamesMultiple] = Field(default_factory=list)
    """真跑结束后自检: 同一显示名在库里仍有多个名字的牌子 (只列前若干个)."""
    still_multiple_total: int = 0
    removed_targets_in_use: list[FacetNamesRemovedTarget] = Field(default_factory=list)
    """要删 / 被删的自动规则里, 目标在库里仍有实体的 (只列前若干个)."""
    manual_display: list[FacetNamesManualBrand] = Field(default_factory=list)
    """显示名来自手动规则的牌子 (只列前若干个)."""
    manual_display_total: int = 0


class FacetNamesRevertFilm(BaseModel):
    """撤回时一部片的名字: 改回 (``restored_to``) 或因为当前值已不是那次同步写入的而保持原样."""

    number: str
    current: str
    """片现在的名字."""
    restored_to: str
    """改回的名字 (那次同步之前的写法)."""
    written: str
    """那次同步写入的名字."""


class FacetNamesRevertKind(BaseModel):
    """撤回一次同步: 片商或厂牌一类的结果."""

    films_restored: int = 0
    """改回了前值 (预演时是会改回) 的片数."""
    films_already: int = 0
    """现在的值本来就是前值的片数."""
    films_changed_since: int = 0
    """之后被别的程序或用户改过 (现在的值既不是那次写入的也不是前值) 而保持原样的片数."""
    films_locked: int = 0
    """(fork) 用户锁住这一字段而没撤回的片数 (记进「锁住未改」, 确认后可强改)."""
    locked_items: list[FacetNamesRevertFilm] = Field(default_factory=list)
    restored_items: list[FacetNamesRevertFilm] = Field(default_factory=list)
    changed_since_items: list[FacetNamesRevertFilm] = Field(default_factory=list)
    entities_removed: list[str] = Field(default_factory=list)
    """改回之后没有影片在用、一并清掉的显示名实体."""
    rules_deleted: list[str] = Field(default_factory=list)
    """那次新增的自动规则 (来源名): 删掉."""
    rules_restored: list[str] = Field(default_factory=list)
    """那次修改过的自动规则: 改回前值."""
    rules_recreated: list[str] = Field(default_factory=list)
    """那次删掉的自动规则: 补回."""
    rules_untouched: list[str] = Field(default_factory=list)
    """规则现在已不是那次写下的状态 (之后又变过): 不动."""
    rules_recorded: bool = True
    """为假: 那次同步没有留下规则前后值记录 (旧版本跑的): 只改回片的名字, 规则没有恢复 (不删也不改)."""
    film_rules_removed: int = 0
    """那次同步记下的逐片结论: 删掉的条数."""
    film_rules_restored: int = 0
    """那次同步改写过的逐片结论: 改回原目标的条数."""
    film_rules_recovered: int = 0
    """那次同步为了不把新值改回去而删掉的兄弟结论: 补回的条数."""
    marked_names: int = 0
    """记进「撤销过」标记的名字数 (比对键)."""


class FacetNamesRevertOutcome(BaseModel):
    """撤回一次同步的结果 (预演与真跑同一份计算)."""

    task_id: int
    studio: FacetNamesRevertKind = Field(default_factory=FacetNamesRevertKind)
    publisher: FacetNamesRevertKind = Field(default_factory=FacetNamesRevertKind)
    revert_ids: list[int] = Field(default_factory=list)
    """写下的「撤销过」标记的编号 (清掉用 ``DELETE /facets/names-reverts/{id}``); 预演为空."""
    notes: list[str] = Field(default_factory=list)


class FacetNamesSyncResult(BaseModel):
    type: Literal[TaskType.FACET_NAMES_SYNC] = TaskType.FACET_NAMES_SYNC
    dry_run: bool = False
    skipped: Literal["disabled", "r18_unavailable"] | None = None
    """没做事的原因: 设置里关了 (``facet_names.enabled``) / r18dev 没配置或读不了."""
    refused: list[str] = Field(default_factory=list)
    """拒绝执行的原因 (r18dev 读到 0 行、要删的规则太多, 或真跑前的数据库备份失败); 有值时一条规则也没动, 真跑任务失败."""
    studio: FacetNamesKindOutcome = Field(default_factory=FacetNamesKindOutcome)
    publisher: FacetNamesKindOutcome = Field(default_factory=FacetNamesKindOutcome)
    revert: FacetNamesRevertOutcome | None = None
    """撤回一次同步 (``revert_task_id``) 时的结果; 普通同步为空."""


# --- ACTOR SCRAPE ---


class ActorScrapePayload(BaseModel):
    actor_id: int = Field(description="Actor 实体 ID")
    use_cache: set[CacheKind] = Field(
        default_factory=lambda: {CacheKind.metadata, CacheKind.trans},
        description="启用的缓存种类 (metadata: 复用 Actor.raw per-site 快照; trans: 预留演员译文). 空集 = 全部强制刷新",
    )
    only_changed: bool = Field(
        default=False,
        description="(fork) 核对模式: 各站都重新请求, 与库里快照内容相同的站不动, 全部没变就不写库; 请求不到的站保留库里旧快照",
    )
    no_defer: bool = Field(
        default=False,
        description="(fork) 补抓被推迟的站 (``handlers/actor_defer.py``): 不设排队上限, 一直等限速许可",
    )
    reparse_sites: list[str] = Field(default_factory=list, exclude_if=lambda v: not v)
    """(fork) 这几个站的解析代码改了: 重算前先用存着的原文重新解析 (``sources/reparse_actor.py``)."""
    own_retry: bool = Field(default=False, exclude_if=lambda v: not v)
    """(fork) 排任务的调度器自己管退避: 执行器不再叠一层网络重试."""
    refetch_sites: list[str] = Field(default_factory=list, exclude_if=lambda v: not v)
    """(fork) ``reparse_sites`` 里没存原文时允许联网补抓的站 (``RuleChange.refetch``); 默认空 = 不联网, 等缓存到期."""
    fetch_absent_sites: list[str] = Field(default_factory=list, exclude_if=lambda v: not v)
    """(fork, Q529) 她还没有这几个站的快照时另排一次只取它们的联网刮削 (同一代码版本只排一次): 登记的 ``refetch`` 里不在它自己 ``reparse``
    里的站 (``handlers/facet_rule_rerun._queue_actors``); 有快照的不动."""
    backfill: bool = Field(default=False, exclude_if=lambda v: not v)
    """(fork) 缺项补问 (``handlers/actor_site_backfill.py``): 开关 ``scraping.online_backfill`` 关掉后排着的直接跳过."""
    daily_share: dict[str, int] = Field(default_factory=dict, exclude_if=lambda v: not v)
    """(fork) 补问给没设每天上限的登录站定的每天请求份额."""
    only_sites: list[str] = Field(
        default_factory=list,
        description="(fork, Q232) 补抓任务只请求这些站 (被推迟的站); 其余站只用库里的快照, 没有快照也不请求、不记失败. 空 = 全部站 (旧任务)",
    )
    refresh_sites: list[str] = Field(
        default_factory=list,
        exclude_if=lambda v: not v,
        description=(
            "(fork) 点名的站即使库里快照有效也先请求一次, 请求不到退回旧快照 (语义同 no_defer 的 force_retry); "
            "入队合并时取并集. 用于旧代码没取到某些字段的存量补齐 (avbase 作品署名)"
        ),
    )
    known_urls: dict[str, str] = Field(
        default_factory=dict,
        description="(fork, Q230) 站名 → 已搜到的详情页网址: 排队放弃的站在补抓任务里直接取该页, 不重新搜索",
    )
    recheck_misses: bool = Field(default=False, exclude_if=lambda v: not v)
    """(fork) 用户手动提交的重刮: 不沿用「查无」记忆 (``sources/actor_answers.py``), 上次说没有的站重新问. 默认关, 不序列化."""
    resume_since: str | None = Field(default=None, exclude_if=lambda v: not v)
    """(fork) 重问请求并进排着的任务时记下的时刻 (ISO 8601 UTC): 重跑只沿用这之后自己写进第一层的结果."""
    ask_javdb: bool = Field(
        default=False,
        description="(fork) 用户手动重刮: javdb 按需模式下也请求 javdb (``handlers/actor_javdb_gate.py``); 批量触发不设",
    )
    offline: bool = Field(
        default=False,
        description=(
            "离线重算身份: 只用库里已存的站点快照重新核对身份并合并, 不发任何请求、不下载图片 (性别定下来、新挂上影片、"
            "身份未定的演员自动排的就是这种; 没有快照的站不查)"
        ),
    )
    no_organize: bool = Field(
        default=False,
        exclude_if=lambda v: not v,
        description=(
            "(fork, B7) 自动排出的演员刮削 (站点重试 / 离线重算 / 补抓) 结束时不替被「演员资料未刮削」挡住的影片补排整理; "
            "用户手动发起的演员刮削不带它. 离线重算 (``offline``) 一律视同带它"
        ),
    )
    recheck: int = Field(
        default=0,
        exclude_if=lambda v: not v,
        description="(fork) 别的演员的判定 / 影片 / 编号变了而连带排的重核 (``db/actor_recheck.py``): 第几层, 到上限不再往下排. 0 = 不是",
    )
    sync_nfo: bool = Field(
        default=False,
        exclude_if=lambda v: not v,
        description="(fork) 换艺名时合并 / 改名后就地改媒体库里受影响影片的 NFO (还要看设置 facet_dedup.sync_nfo); 只有用户发起的才带. 自动排的不带: 不写媒体库, 只把这些 NFO 标成「需要重写」",
    )


class ActorScrapeResult(BaseModel):
    type: Literal[TaskType.ACTOR_SCRAPE] = TaskType.ACTOR_SCRAPE
    actor_id: int
    field_sources: dict[str, str]
    failed_sites: list[str]
    stale_sites: list[str] = Field(default_factory=list, exclude_if=lambda v: not v)
    """本次没取到、库里保留旧快照并标 ``_stale`` 的站 (含没查的); 没有时不出现在载荷里."""
    stale_fallback_sites: list[str] = Field(default_factory=list, exclude_if=lambda v: not v)
    """重新请求失败、退回使用库里旧快照的站 (它们进了聚合, 也在 ``stale_sites`` 里; 原因见 ``outcomes``). 没有时不出现在载荷里."""
    unchanged: bool = Field(default=False, exclude_if=lambda v: not v)  # (fork)
    """核对模式 (``only_changed``) 下所有站内容都没变, 演员没写库. 否则不出现在载荷里."""
    image_count: int
    outcomes: list[SiteOutcomeRecord] = Field(default_factory=list)
    """各来源的结果明细; 与记录里的 summary 同源."""
    skipped: str | None = Field(default=None, exclude_if=lambda v: v is None)
    """没刮削的原因 (演员排队期间被合并或删除); 正常刮削时不出现在载荷里."""
    shared_alias_skipped: int = Field(default=0, exclude_if=lambda v: not v)  # (fork)
    """sougouwiki 标题里的艺名只靠多人共用的别名连到另一个演员 (没有全名互列也没有佐证作品), 因此没提出待审的对数; 没有时不出现在载荷里."""
    withdraw_batch_id: str | None = Field(default=None, exclude_if=lambda v: v is None)  # (fork)
    """这次刮削撤回不可信来源数据的批次号 (``POST /actors/withdraw-batches/{id}/revert`` 整批还原); 没撤时不出现在载荷里."""
    withdrawn_aliases: int = Field(default=0, exclude_if=lambda v: not v)  # (fork)
    withdrawn_fields: int = Field(default=0, exclude_if=lambda v: not v)  # (fork)
    withdrawn_provider_ids: int = Field(default=0, exclude_if=lambda v: not v)  # (fork)
    alias_clean_batch_id: str | None = Field(default=None, exclude_if=lambda v: v is None)  # (fork)
    """这次刮削清洗库里已有别名行 (移出 / 改写) 的批次号, 同样经 ``POST /actors/withdraw-batches/{id}/revert`` 整批还原; 没清时不出现."""
    cleaned_aliases: int = Field(default=0, exclude_if=lambda v: not v)  # (fork)


# --- ACTOR PUSH ---


class ActorPushPayload(BaseModel):
    actor_ids: list[int] = Field(default_factory=list, description="要推送的演员 ID; 空表示全部演员")
    force: bool = Field(default=False, description="覆盖媒体服务器上已有的头像与人物字段")


class ActorPushResult(BaseModel):
    type: Literal[TaskType.ACTOR_PUSH] = TaskType.ACTOR_PUSH
    requested: int
    """本次选中的演员数; 自带 ID 列表时含不存在的 id."""
    matched: int
    """媒体服务器上命中的同名人物条目数; 同一人物按 Id 只计一次."""
    updated: int
    """写入了至少一个字段的人物数."""
    images: int
    """上传的主图数."""
    skipped: int
    """无需写入的人物数; 写入失败只计 ``failed``."""
    not_found: int
    """媒体服务器上没有同名人物的演员数."""
    no_image: int
    """本地没有可推送头像的演员数."""
    missing: int
    """自带 ID 列表中不存在的演员数."""
    failed: int
    """失败的人物数; 明细见 ``failures``."""
    failures: list[str]
    """失败明细 (演员 / 人物: 原因), 有上限."""


# --- RESCRAPE ---


class RescrapeTarget(StrEnum):
    """滚动补刮选取的实体种类. 每个已选项各自选取 limit 条."""

    metadata = "metadata"
    """影片 Metadata."""
    actor = "actor"
    """演员 Actor."""


class RescrapePayload(BaseModel):
    """按 updated_at 选取最久未更新的目标, 派生 priority=-1 的非 force 刮削.
    类型取条目列 (进而决定路由), 不依赖挂载文件.
    """

    limit: int = Field(default=100, ge=1, le=1000, description="每个已选目标单次最多补刮的条数 (避免长占 worker 队列)")
    min_age_days: int | None = Field(
        default=None, ge=1, description="仅补刮 updated_at 距今超过该天数的条目; None 不设门槛"
    )
    targets: set[RescrapeTarget] = Field(
        default={RescrapeTarget.metadata},
        min_length=1,
        description="补刮对象; 每个已选项各自选取 limit 条. 缺省仅影片, 兼容既有 Schedule.payload",
    )


class RescrapeResult(BaseModel):
    type: Literal[TaskType.RESCRAPE] = TaskType.RESCRAPE
    submitted: int
    metadata: int = 0
    actors: int = 0


# --- SERIES REFRESH ---


class SeriesRefreshPayload(BaseModel):
    """刷新系列作品清单. 两个目标都不给 = 全部: 先为有影片却没清单的本地系列解析 DMM 系列 ID 并建清单, 再逐个刷新已有清单."""

    series_id: int | None = Field(
        default=None, description="本地 Series 实体 ID; 尚无清单时先解析 DMM 系列 ID, 再刷新其清单"
    )
    catalog_id: int | None = Field(default=None, description="只刷新这个清单")
    catalog_ids: list[int] = Field(default_factory=list, description="(fork) 只刷新这几个清单 (重做没刷新成的)")
    subscribed_only: bool = Field(
        default=False, description="只刷新已订阅的清单, 不解析尚无清单的系列; 不能与 series_id / catalog_id 同用"
    )
    subscribe: bool = Field(default=False, description="刷新后把该系列的清单设为已订阅; 只能与 series_id 同用")
    reclassify: bool = Field(
        default=False,
        description="只重新判定清单作品的种类 (正片 / 分割版 / 合集 / 重发 / 版本), 不联网刷新清单; 不给 catalog_id 就处理全部清单",
    )
    use_llm: bool = Field(  # (fork)
        default=True,
        exclude_if=lambda v: v,
        description="reclassify 时是否把规则判不出的作品交给大模型; 关掉 (规则登记的自动重跑) 时这些作品原样不动, 不写「待大模型判定」",
    )
    prune_links: bool = Field(
        default=False,
        description="只清理无效的系列-清单关联 (系列没有影片、指向已删系列或清单、联动作品错挂), 不联网刷新; 不能与其它目标同用",
    )
    dry_run: bool = Field(
        default=False,
        description="只算不写 (也不问大模型), 结果里给出各种类的数量或将清掉的关联数; 只能与 reclassify / prune_links 同用",
    )

    @model_validator(mode="after")
    def _one_target(self) -> Self:
        if self.dry_run and not (self.reclassify or self.prune_links):
            raise ValueError("dry_run 只能与 reclassify 或 prune_links 一起使用")
        if self.prune_links and (
            self.reclassify
            or self.series_id is not None
            or self.catalog_id is not None
            or self.subscribed_only
            or self.subscribe
        ):
            raise ValueError("prune_links 不能与其它目标同用")
        if self.reclassify and (self.series_id is not None or self.subscribed_only or self.subscribe):
            raise ValueError("reclassify 只能与 catalog_id 同用")
        if self.series_id is not None and self.catalog_id is not None:
            raise ValueError("series_id 与 catalog_id 不能同时指定")
        if self.subscribed_only and (self.series_id is not None or self.catalog_id is not None):
            raise ValueError("subscribed_only 不能与 series_id / catalog_id 同时指定")
        if self.subscribe and self.series_id is None:
            raise ValueError("subscribe 只能与 series_id 一起使用")
        return self


class SeriesRefreshResult(BaseModel):
    type: Literal[TaskType.SERIES_REFRESH] = TaskType.SERIES_REFRESH
    resolved: int
    """本次新解析出 DMM 系列 ID 并建立清单的本地系列数, 含改了关联的."""
    unresolved: int
    """本次解析不出 DMM 系列 ID 的本地系列数."""
    refreshed: int
    """刷新成功的清单数."""
    failed: int
    """刷新失败的清单数; 原因记在清单上."""
    new_works: int
    """本次新出现在清单里的作品数 (含首次刷新带入的)."""
    mgstage_merged: int = 0
    """(fork) 并入了 MGStage 系列一览的清单数."""
    mgstage_failed: int = 0
    """(fork) 请求 MGStage 失败的清单数 (不影响 DMM 部分)."""
    warnings: list[str] = Field(default_factory=list)
    """(fork) 没查成 / 没做成、稍后要再试的步骤."""
    images_cached: int = 0
    """本次下到封面 (连同剧照) 并缓存到本地的作品数."""
    images_not_found: int = 0
    """本次所有封面候选都是占位图或下不到、记为「未找到图片」的作品数."""
    kind_counts: dict[str, int] = Field(default_factory=dict)
    """本次分类的清单里各种类 (original / split / compilation / reissue / edition) 的作品数; 没做分类为空."""
    kind_changed: int = 0
    """种类或原片有变化的作品数 (dry_run 时是将要变的数)."""
    kind_rule: int = 0
    """规则定下的非正片数."""
    kind_asked: int = 0
    """送大模型的作品数 (dry_run 时是将要送的数)."""
    kind_adopted: int = 0
    """大模型答复被采用的非正片数."""
    links_removed: dict[str, int] = Field(default_factory=dict)
    """清理掉的系列-清单关联数, 键是原因 (series_missing / catalog_missing / no_films / foreign); dry_run 时是将清掉的数."""
    link_samples: list[str] = Field(default_factory=list)
    """清理的例子 (最多 30 条)."""
    kind_unsure: int = 0
    """拿不准、没有结论而按正片显示的作品数 (没配大模型、请求失败、把握度不够、大模型答拿不准)."""


# --- NFO FIELD SYNC ---


class NfoFieldSyncPayload(BaseModel):
    """合并或改名后, 把受影响影片 NFO 里的名字同步改过来 (只改片商 / 发行商 / 系列 / 演员)."""

    renames: list[FacetRename] = Field(description="名字变化; 按顺序逐条应用, 旧名按比对键命中")
    metadata_ids: list[int] = Field(description="受影响的影片 ID")
    media_file_ids: list[int] | None = Field(
        default=None, description="只处理这些文件 (重做失败项用); 不给时处理这些影片的全部文件"
    )
    reorganize: bool = Field(
        default=False, description="补丁后对受影响的文件提交整理 (只对视频模板用到相关占位符的库); 会挪动文件夹"
    )


class NfoFieldSyncResult(BaseModel):
    type: Literal[TaskType.NFO_FIELD_SYNC] = TaskType.NFO_FIELD_SYNC
    patched: int = 0
    """NFO 有改动并已写回的文件数."""
    unchanged: int = 0
    """NFO 里没有要改的名字."""
    not_found: int = 0
    """找不到 NFO (含目录里有多个视频无法确定、库设置了链接模板)."""
    failed: int = 0
    problems: list[str] = Field(default_factory=list)
    """(fork, Q395) 没改成的逐项 (番号、路径、原因), 最多记 200 条; 全部记在任务日志里."""
    skipped_unorganized: int = 0
    """跳过: 影片所在库设了整理去向 (源库, 尚未整理); 不改源库的 NFO, 整理时会写新的."""
    reorganize_tasks: int = 0
    """提交的整理任务数."""


# --- VIDEO INFO BACKFILL ---


class VideoInfoBackfillPayload(BaseModel):
    """给还没有实际片长的文件补读视频信息 (只读容器头); 已有片长的跳过, 中断后再提交即接着做."""

    library_id: int | None = Field(default=None, description="只补这个库的文件; 空表示全部库")
    subtitles_only: bool = Field(
        default=False,
        exclude_if=lambda v: not v,
        description="(fork) 不读视频, 只把外挂字幕按现行规则重新判定是不是中文 (结论是旧规则版本给的那些); 只读字幕文件、写库, 不改媒体库里的文件",
    )


class VideoInfoBackfillResult(BaseModel):
    type: Literal[TaskType.VIDEO_INFO_BACKFILL] = TaskType.VIDEO_INFO_BACKFILL
    total: int = 0
    """范围内的文件数 (含已有片长的)."""
    skipped: int = 0
    """已有片长, 没有再读的文件数."""
    probed: int = 0
    """本次读到片长并写入的文件数."""
    unreadable: int = 0
    """读不出片长的文件数 (文件不在盘上、容器没有时长、不是视频等); 下次提交会再试."""
    untrusted: int = 0
    """按扩展名预先跳过的文件数: 传输流 / 节目流 (.ts / .m2ts / .mpg / .vob 等) 没有可信的整段时长, 不读盘."""
    duration_checked: int = 0
    """补读后做了片长核对的影片数."""
    duration_flagged: int = 0
    """核对后新进身份审核的「片长不符」数."""
    subtitles_judged: int = Field(default=0, exclude_if=lambda v: not v)
    """(fork) ``subtitles_only``: 按现行规则重新判定的文件数."""
    subtitles_changed: int = Field(default=0, exclude_if=lambda v: not v)
    """(fork) 其中「有没有中文字幕」变了的."""


# --- FILE MARKS (自动更新模式) ---


class FileMarksImageOutcome(StrEnum):
    """一次更新文件标记里图片的结果; 汇总桶与 poster / thumb 各自的结果共用这组取值."""

    UPDATED = "updated"
    UNCHANGED = "unchanged"
    SKIPPED_NO_SOURCE = "skipped_no_source"
    SKIPPED_NO_TARGET = "skipped_no_target"
    SKIPPED_WATERMARK_OFF = "skipped_watermark_off"
    SKIPPED_LINK = "skipped_link"
    SKIPPED_UNBOUND = "skipped_unbound"
    FAILED = "failed"


class FileMarksPayload(BaseModel):
    """扫描发现一个已整理视频的中字生效值变了, 排来就地校正 NFO 与 poster / thumb 角标; 执行时重新检测, 以当时的字幕为准."""

    media_file_id: int = Field(description="视频的 MediaFile ID; 同一个视频排队中的同类任务只留一个")
    previous: bool | None = Field(default=None, description="触发时记下的旧中字生效值")
    current: bool | None = Field(default=None, description="触发时扫描得到的新中字生效值")
    subtitle_files: list[str] = Field(default_factory=list, description="触发依据: 判为中文 (或刚消失) 的字幕文件")
    reason: str = Field(default="", description="触发原因的一句话说明 (进任务详情与日志)")


class FileMarksTaskResult(BaseModel):
    type: Literal[TaskType.FILE_MARKS] = TaskType.FILE_MARKS
    media_file_id: int
    path: str | None = None
    skipped: str | None = None
    """没有执行的原因 (视频已不在库里、设置已关闭、没有 NFO 等); 执行了为空."""
    trigger: str = ""
    """触发原因: 旧值 → 新值与字幕文件."""
    has_subtitle: bool | None = None
    """执行时重新检测得到的中字生效值."""
    nfo: FileMarksNfoOutcome | None = None
    nfo_added: list[str] = Field(default_factory=list)
    nfo_removed: list[str] = Field(default_factory=list)
    images: FileMarksImageOutcome | None = None
    poster: FileMarksImageOutcome | None = None
    thumb: FileMarksImageOutcome | None = None
    notes: list[str] = Field(default_factory=list)


# --- FACET DEDUP ---


type FacetDedupKind = Literal[
    FacetKind.STUDIO,
    FacetKind.PUBLISHER,
    FacetKind.SERIES,
    FacetKind.ACTOR,
    FacetKind.TAG,
    FacetKind.DIRECTOR,
]
"""可查重的分类; 演员只做比对键合并, 不请大模型."""


class FacetDedupPayload(BaseModel):
    kind: FacetDedupKind = Field(description="要查重的分类")
    name_check: bool = Field(  # (fork)
        default=True,
        description="演员查重时是否逐个到 sougouwiki 核对艺名 (还要看设置里的「查重时核对演员艺名」); 批量刮削后的自动查重不核对",
    )
    auto_only_key: bool = Field(  # (fork)
        default=False,
        description="只自动合并比对键相同的 (批量刮削后的自动查重): 不调大模型, 打码还原与规则候选一律进审核页, 待审只追加不替换",
    )
    deterministic_only: bool = Field(  # (fork)
        default=False,
        description=(
            "只做不靠大模型的合并 (批量刮削后系列 / 制作商 / 发行商 / 标签的自动查重): 比对键、DMM 系列编号、期号、复合片商、写法变体、"
            "打码还原这些已定为自动的照常合并; 相近写法 (要大模型) 与差一两个字的候选不找, 留给手动查重; 待审只追加不替换"
        ),
    )
    sync_nfo: bool = Field(
        default=False,
        exclude_if=lambda v: not v,
        description="(fork) 合并 / 改名后就地改媒体库里受影响影片的 NFO (还要看设置 facet_dedup.sync_nfo); 只有用户发起的才带. 自动排的不带: 不写媒体库, 只把这些 NFO 标成「需要重写」",
    )

    @model_validator(mode="after")
    def _one_auto_mode(self) -> Self:
        if self.deterministic_only and self.auto_only_key:
            raise ValueError("deterministic_only 与 auto_only_key 只能选一个")
        if self.deterministic_only and self.kind in (FacetKind.ACTOR, FacetKind.DIRECTOR):
            raise ValueError("deterministic_only 只用于系列 / 制作商 / 发行商 / 标签; 人名分类用 auto_only_key")
        return self


class FacetDedupResult(BaseModel):
    type: Literal[TaskType.FACET_DEDUP] = TaskType.FACET_DEDUP
    kind: FacetKind
    auto_merged: int = 0
    """自动合并的组数 (比对键相同的与大模型高把握的)."""
    pending: int = 0
    """进审核页等人确认的组数."""
    auto_distinct: int = 0  # (fork)
    """本次新记下的程序判定「不是同一个」的组数 (系列: DMM 系列编号互不相同, 或大模型明确判不同), 不进审核页."""
    distinct_withdrawn: int = 0  # (fork)
    """本次撤回的程序判定「不同」记录数 (依据不再成立: 编号变了 / 没了 / 名字不在库里)."""
    skipped: int = 0
    """跳过的组数: 用户判过不是同一个、已有待审、或合并时对不上现状."""
    llm_used: bool = False
    llm_unconfigured: bool = False
    """没有配置大模型, 只做了确定性合并, 规则候选全部进了审核."""
    llm_failed: bool = False
    """至少有一批大模型没有返回可用结果, 其中的规则候选交给了人工确认."""
    name_checked: int = 0
    """向 sougouwiki 核对过艺名的演员数 (演员查重)."""
    name_renamed: int = 0
    """改成最新艺名的演员数."""
    name_merged: int = 0
    """核对时并入的重复演员数."""
    name_pending: int = 0
    """核对时新增的待审行数."""
    name_not_found: int = 0
    """sougouwiki 没有该演员, 或页面作品与库里的影片对不上而没有采信的演员数."""
    name_failed: int = 0
    """请求 sougouwiki 失败 (超时、拦截、站点错误) 的演员数, 下次查重再核对."""
    name_check_stopped: bool = False
    """连续失败过多, 提前结束了艺名核对."""
    name_check_unavailable: bool = False
    """sougouwiki 来源不可用, 没有核对艺名."""
    near_oversized: int = 0
    """相近写法连成的组超过上限 (名字太多) 而没有提出的组数."""


# --- NFO TAG REPAIR ---


class NfoTagRepairPayload(BaseModel):
    """补救旧 NFO 导入的标签: 无载荷, 判定口径取 NFO 标签写法的当前设置与默认设置."""


class NfoTagRepairResult(BaseModel):
    type: Literal[TaskType.NFO_TAG_REPAIR] = TaskType.NFO_TAG_REPAIR
    films_changed: int = 0
    """标签有改动的影片数."""
    marks_removed: int = 0
    """去掉的文件属性标记与「名: 值」伪标签 (影片与标签的关联数)."""
    prefixes_removed: int = 0
    """去掉的番号前缀标签数 (关联数)."""
    promos_removed: int = 0
    """去掉的促销标签数 (关联数)."""
    glued_split: int = 0
    """拆开的拼坏标签数 (关联数)."""
    glued_unknown_skipped: int = 0
    """形如 ``X·4P`` 但 X 不是库里已有的标签, 无依据而不拆的标签数 (实体数)."""
    tags_deleted: int = 0
    """随之删除的标签实体数 (没有影片关联且不是收藏)."""
    glued_blocked: int = 0
    """拆出的名字被标签治理规则屏蔽而没写入的数 (关联数)."""
    reviews_cleaned: int = 0
    """清洗了候选值的标签字段审核记录数 (``nfo_field_reviews`` 里存的旧 NFO 值与网上值)."""
    translations_deleted: int = 0
    """删除的译名行数: 自动译名 (``manual`` 为假), 原文是生成型标签 (如「帧率:60FPS」)."""
    nfo_sync_tasks: int = 0
    """提交的 NFO 同步任务数."""
    locked_skipped: int = 0
    """(fork) 用户锁住标签而没改的影片数 (在标签分类页「锁住未改」里确认后可强改)."""


# --- GENRE CANONICALIZE ---


class GenreCanonicalizePayload(BaseModel):
    """按 JavLibrary 类别表收敛库里的标签 (NFO 只由用户发起的按设置同步, 见 ``handlers/nfo_follow.py``)."""

    dry_run: bool = Field(default=False, description="只预览: 按同一口径算数, 不写库、不联网")
    use_llm: bool = Field(
        default=True, description="把类别表与种子都没收录的标签交给大模型判定 (需启用 NFO 导入的大模型)"
    )
    tags: list[str] | None = Field(
        default=None, description="只处理挂有这些标签的影片 (待审标签改判后按标签生效); 空表示全库"
    )
    sync_nfo: bool = Field(default=False, description="(fork) 用户发起的: 改了标签的影片按设置同步 NFO")


class GenreCanonicalizeResult(BaseModel):
    type: Literal[TaskType.GENRE_CANONICALIZE] = TaskType.GENRE_CANONICALIZE
    dry_run: bool = False
    backup: str | None = None
    """真跑前的数据库备份路径 (dry_run 不备份; 没有数据目录时为空)."""
    tags_before: int = 0
    """处理范围内影片在用的不同标签数 (收敛前)."""
    tags_after: int = 0
    """收敛后在用的不同标签数."""
    films_changed: int = 0
    locked_skipped: int = 0
    """(fork) 用户锁住标签而没改的影片数 (在标签分类页「锁住未改」里确认后可强改)."""
    mapped: int = 0
    """换成类别表显示名的标签数 (影片与标签的关联数, 名字确有改变的)."""
    attr_dropped: int = 0
    """丢掉的属性类标签数 (关联数)."""
    kept: int = 0
    """换成规范名的表外分类数 (关联数, 名字确有改变的)."""
    pending_review: int = 0
    """仍待人工判定的不同标签数 (含新发现的未知标签)."""
    llm_decided: int = 0
    """大模型判定后生效的标签数."""
    seeded: int = 0
    """这次灌入的内置种子行数."""
    translation_failed: int = 0
    """翻译器没有拿到译名的标签数."""
    blocked: int = 0
    """被治理规则屏蔽而没写的标签数 (关联数); 不算属性丢弃."""
    split: int = 0
    """拼坏的 ``X·4P`` 拆开的标签数 (关联数): 不算丢弃, 拆出的 ``X`` 与 ``3P・4P`` 照常判定."""
    rescrape_queued: int = 0
    """(fork) 收敛后一个不剩、改排离线刮削按字段链换站的影片数 (库里的标签不改成空; dry_run 时是将会排的数)."""
    hit_table: int | None = None
    """判定命中来源计数 (按清洗后去重的标签名): 类别表名字比对."""
    hit_seed: int | None = None
    """内置种子 (含库里来源为种子 / 规则的行)."""
    hit_manual: int | None = None
    """库内人工行."""
    hit_llm: int | None = None
    """库内大模型行 (此前已判定生效的)."""
    hit_learned: int | None = None
    """学到的 JavLibrary 隐藏类别."""
    new_llm: int | None = None
    """本次大模型新判生效的标签数."""
    pending: int | None = None
    """最终进待审 (仍未判定) 的标签数."""
    plain: int | None = None
    """原样保留的 VR 等写法 (不算命中也不算未命中)."""
    miss_rate: float | None = None
    """未命中率 = (new_llm + pending) / 判定总数 (清洗后去重的标签名); 没有标签时为 0. 以上各项之和 = 判定总数
    (``hit_llm`` 是大模型判定前已有的行, ``new_llm`` 是本次新判的). 老结果没有这些字段 (``None``)."""


# --- TAG TRANSLATION REPAIR ---


class TagTranslationRepairPayload(BaseModel):
    """补救标签译名: 无载荷, 目标语言取标签翻译的设置 (须已开启且是中文)."""


class TagTranslationRepairResult(BaseModel):
    type: Literal[TaskType.TAG_TRANSLATION_REPAIR] = TaskType.TAG_TRANSLATION_REPAIR
    translations_deleted: int = 0
    """删除的译名行数 (自动译名, 原文没有假名也没有字母)."""
    alias_rules_deleted: int = 0
    """删除的「中文字形 → 非中文字形」别名规则数."""
    deleted_alias_rules: list[str] = Field(default_factory=list)
    """删掉的别名规则, 逐条写成「源 → 目标」."""
    kept_manual_alias_rules: list[str] = Field(default_factory=list)
    """(fork) 同样指向非中文字形、因来路记为手动 (含用户手建和程序合并写下的) 而保留的别名规则, 逐条写成「源 → 目标」."""
    backup: str | None = None
    """(fork) 删别名规则前做的数据库备份; 没有要删的规则时为空."""
    tags_changed: int = 0
    """改名或并入已有标签的标签数."""
    metadata_affected: int = 0
    """因此改了标签的影片数."""
    nfo_sync_tasks: int = 0
    """提交的 NFO 同步任务数."""
    ambiguous_skipped: int = 0
    """译名对应多个原文、无法确定改回哪个而跳过的标签数 (按标签或影片计)."""
    films_reverted: int = 0
    """按片改回原文字形的影片数."""
    unverifiable_skipped: int = 0
    """影片没有刮削原文、无法核对是否被误译而不动的标签数."""
    rule_skipped: int = 0
    """新名会被别名规则改走而跳过的改名数."""
    move_failed: int = 0
    """改名中途出错、已回滚并跳过的数目."""
    films_deduped: int = 0
    """同片里日文原词与其中文译词并存、去掉原词的影片数."""
    locked_skipped: int = 0
    """(fork) 用户锁住标签而没改的影片数 (在标签分类页「锁住未改」里确认后可强改)."""


# --- TAG TRANSLATE LEFTOVER ---


class TagTranslateLeftoverPayload(BaseModel):
    """翻译库里还含假名、译名表里没有对应条目的标签 (不重刮). 目标语言取标签翻译的设置."""

    dry_run: bool = False
    """只翻译并列出清单, 不写译名表、不改库、不备份."""


class TagTranslateLeftoverStatus(StrEnum):
    PLANNED = "planned"
    """dry_run: 译名可用, 真跑会改."""
    CHANGED = "changed"
    FAILED = "failed"
    """翻译没有拿到可用译文, 或改名出错."""
    SKIPPED = "skipped"
    """译名不可用 (仍含假名等) 或没有可改的标签."""


class TagTranslateLeftoverItem(BaseModel):
    source: str
    """库里的标签 (同比对键的多种写法取第一个)."""
    translated: str | None = None
    """翻译器给的译名 (落库前); 翻译失败为空."""
    new_name: str | None = None
    """库里改成的名字 (译名转目标字形后); 没改的为空."""
    films: int = 0
    """涉及的影片数 (改动前该标签的影片数; 实际改了的以 ``metadata_affected`` 为准)."""
    merged: bool = False
    """新名已有标签, 并入了它."""
    status: TagTranslateLeftoverStatus
    reason: str | None = None


class TagTranslateLeftoverResult(BaseModel):
    type: Literal[TaskType.TAG_TRANSLATE_LEFTOVER] = TaskType.TAG_TRANSLATE_LEFTOVER
    dry_run: bool = False
    backup: str | None = None
    """改库前的数据库备份路径 (dry_run 不备份)."""
    candidates: int = 0
    """含假名且译名表没有条目的标签数 (按比对键合并后)."""
    translated: int = 0
    """译名可用的标签数 (dry_run 是将要改的, 否则是已改的)."""
    merged: int = 0
    """其中并入已有标签的数."""
    failed: int = 0
    """翻译失败或改名出错的标签数."""
    skipped: int = 0
    """译名仍含假名、已是定名、库里没有可改标签等而不改的标签数."""
    tags_changed: int = 0
    metadata_affected: int = 0
    locked_skipped: int = 0
    """(fork) 用户锁住标签而没改的影片数 (在标签分类页「锁住未改」里确认后可强改)."""
    nfo_sync_tasks: int = 0
    nfo_sync_disabled: bool = False
    """``facet_dedup.sync_nfo`` 关着: 本次改名不会写进 NFO."""
    items: list[TagTranslateLeftoverItem] = Field(default_factory=list)


# --- ACTOR OVERVIEW TRANSLATE ---

OVERVIEW_TRANSLATE_MAX_IDS = 1000
"""单次任务 / 接口最多指定的演员数; 全部演员用空列表."""


class ActorOverviewTranslatePayload(BaseModel):
    """翻译演员简介 (不重新抓取). 原文 (``Actor.overview``) 不动, 译文另存 (``ActorOverviewTranslation``); 目标语言取影片简介的设置."""

    actor_ids: list[int] = Field(
        default_factory=list,
        max_length=OVERVIEW_TRANSLATE_MAX_IDS,
        description="要处理的演员 ID (至多 1000 个); 空表示全部有简介的演员",
    )
    force: bool = Field(
        default=False,
        description="重新翻译: 不看翻译记录、跳过译文缓存重做. 默认只处理没翻译过或上次失败的演员",
    )
    force_lang: Literal["ja", "en"] | None = Field(
        default=None,
        description="手动指定来源语言 (按日文 / 英文翻译), 覆盖来源语言判定; 隐含 force, 必须指定演员",
    )
    confirm_all: bool = Field(
        default=False, description="演员 ID 为空且 force 时必须为 true: 确认对全部演员重新翻译 (耗时长)"
    )
    retried: int = Field(default=0, ge=0, description="(fork) 译后检查有毛病而排队再试的第几次")
    keep_taglines: bool = Field(
        default=False,
        description="(fork) 重新翻译只重做简介: 已经译好的一句话介绍不重译",
    )
    push_after: bool = Field(
        default=False,
        description="处理完无论显示值有没有变化都推送到媒体服务器 (演员刮削后继用, 推送因此等翻译完成后再入队)",
    )

    @model_validator(mode="after")
    def _check(self) -> ActorOverviewTranslatePayload:
        if self.force_lang is not None and not self.actor_ids:
            raise ValueError("force_lang 必须指定演员")
        if not self.actor_ids and self.force and not self.confirm_all:
            raise ValueError("对全部演员重新翻译需要 confirm_all=true")
        return self


class ActorOverviewTranslateResult(BaseModel):
    type: Literal[TaskType.ACTOR_OVERVIEW_TRANSLATE] = TaskType.ACTOR_OVERVIEW_TRANSLATE
    requested: int = 0
    """本次选中的演员数."""
    translated: int = 0
    """翻译成功 (含简繁转换) 的演员数."""
    skipped: int = 0
    """无需翻译 (来源已是中文等) 或判不出来源语言的演员数."""
    failed: int = 0
    """需要翻译但没拿到可用译文的演员数, 显示值仍是原文, 记 ``failed``."""
    unchanged: int = 0
    """简介为空 / 被锁定 / 处理中被改动而没处理的演员数."""
    failures: list[str] = Field(default_factory=list)
    """失败明细 (演员: 原因), 有上限."""
    note: str | None = Field(default=None, exclude_if=lambda v: v is None)
    """(fork) 换过备用型号时写明次数."""


# --- PERFORMER FLAG SYNC (fork) ---


class PerformerFlagSyncPayload(BaseModel):
    """同步名单来源并重算标记. 只经 `POST /performer-flag/sync` 与定时循环提交."""

    recompute_only: bool = False
    """只用已存的名单重算标记, 不请求来源."""


class PerformerFlagSyncResult(BaseModel):
    type: Literal[TaskType.PERFORMER_FLAG_SYNC] = TaskType.PERFORMER_FLAG_SYNC
    av_somurie_posts: int = 0
    av_somurie_actors: int = 0
    av_somurie_works: int = 0
    nhpedia_listed: int = 0
    nhpedia_fetched: int = 0
    nhpedia_pending: int = 0
    nhpedia_missing: int = 0
    requests: int = 0
    stopped: str | None = None
    """提前结束时的「来源: 原因」 (被挡 / 超时 / 页面认不出 / 连不上等); 没被挡住为空."""
    stopped_url: str | None = None
    """停下时请求的网址."""
    recompute_queued: bool = False
    """同步完之后会有一条标记重算读到这次的名单: 新排的, 或已在排队中的那条 (还没开跑, 开跑时读最新名单).
    本任务不算标记, 重算在 ``PERFORMER_FLAG_RECOMPUTE`` 里做; 排队失败时为 ``False``."""
    skipped: str | None = None
    """没有同步的原因 (如标记功能未启用); 同步了为空."""


class PerformerFlagRecomputePayload(BaseModel):
    """只用已存的名单重算标记 (一律全量, 没有参数). 同步完成后、与刮削 / 改别名之后按最短间隔由 ``performer_flag.auto`` 排队."""


class PerformerFlagRecomputeResult(BaseModel):
    type: Literal[TaskType.PERFORMER_FLAG_RECOMPUTE] = TaskType.PERFORMER_FLAG_RECOMPUTE
    films: dict[str, int] = Field(default_factory=dict)
    actors: dict[str, int] = Field(default_factory=dict)
    films_judged: int = 0
    actors_judged: int = 0
    skipped: str | None = None
    """没有重算的原因 (如标记功能未启用); 重算了为空."""


# --- COMPILATION SYNC (fork) ---


class CompilationSyncPayload(BaseModel):
    """补查 avbase 收录关系并重算合集. 由 ``POST /compilations/sync`` 与后台循环提交."""

    online: bool = True
    """假: 只用已有的数据重算, 不联网."""


class CompilationSyncResult(BaseModel):
    type: Literal[TaskType.COMPILATION_SYNC] = TaskType.COMPILATION_SYNC
    archived: int = 0
    """从已留存网页读到的作品数."""
    requests: int = 0
    works: int = 0
    """联网查到的作品数."""
    pending: int = 0
    """还没查的检索词数, 下次接着查."""
    stopped: str | None = None
    """被站点挡住或出错而提前结束补查的原因; 已查到的照常参与重算."""
    films_judged: int = 0
    kinds: dict[str, int] = Field(default_factory=dict)
    """各种合集的部数."""
    links: int = 0
    tags_changed: int = 0
    locked_skipped: int = 0
    """(fork) 标签被用户锁挡下没改的影片数."""
    covers: int = 0
    """找到 DUGA 大封面、排了重做图片的影片数."""
    skipped: str | None = None


# --- ACTOR DUP MERGE (Q185) ---


class ActorDupMergePayload(BaseModel):
    """演员库里同一个人的两条实体: 按资料站 id 核对, 强证据合并, 弱证据 / 有矛盾的记待审. 手动提交; (fork) 一批刮削做完后也自动排一次 (``scheduler/post_batch_dedup.py``)."""

    dry_run: bool = Field(
        default=True,
        description="只预演: 列出每组的强弱、依据与计划动作, 不写库、不合并. 默认预演; 真合并须显式传 false (提交时另须 confirm_all)",
    )
    sync_nfo: bool = Field(
        default=False,
        exclude_if=lambda v: not v,
        description="(fork) 合并 / 改名后就地改媒体库里受影响影片的 NFO (还要看设置 facet_dedup.sync_nfo); 只有用户发起的才带. 自动排的不带: 不写媒体库, 只把这些 NFO 标成「需要重写」",
    )


class ActorDupMember(BaseModel):
    id: int
    name: str
    films: int = 0
    """核对时挂着的影片数."""


class ActorDupGroupItem(BaseModel):
    verdict: Literal["strong", "weak"]
    action: Literal["merge", "pending", "decline", "withdraw", "none"]
    """预演时是计划动作; 真跑时是实际动作的意图, 结果见 ``outcome``. ``decline``: 按现行规则明确不是同一个人, 记为「不是同一人」;
    ``withdraw``: 不构成候选 (只有头像文件一致), 撤回已有待审; ``none``: 用户判过不是同一个 (或合并后撤销过), 不再提."""
    primary: ActorDupMember
    sources: list[ActorDupMember]
    """被并入主实体的一方 (弱证据只是候选, 并不会并)."""
    evidence: list[str] = Field(default_factory=list)
    reasons: list[str] = Field(default_factory=list)
    """降为待审的原因 (强证据为空)."""
    outcome: str | None = None
    """真跑的结果: ``merged`` / ``pending_added`` / ``pending_exists`` / ``declined`` (用户判过) / ``auto_declined`` / ``withdrawn`` /
    ``nothing`` (要撤回但没有待审行) / ``stale`` (名字对不上现状); 预演为空."""


class ActorDupMergeResult(BaseModel):
    type: Literal[TaskType.ACTOR_DUP_MERGE] = TaskType.ACTOR_DUP_MERGE
    dry_run: bool = False
    actors_checked: int = 0
    credits_checked: bool = True
    """是否核了交叉署名 (来源库可用). 预演时来源库不可用为 False: 强证据都因「未核」降为待审, 真跑这时直接失败."""
    strong: int = 0
    weak: int = 0
    merged_groups: int = 0
    merged_actors: int = 0
    """被并掉的实体数."""
    pending_added: int = 0
    declined: int = 0
    auto_declined: int = 0
    """按现行规则明确不是同一个人、记为「不是同一人」的 (含已有待审行改记; 预演为计划数)."""
    withdrawn: int = 0
    """不构成候选 (只有头像文件一致) 撤回的 (预演为计划数)."""
    stale: int = 0
    nfo_sync_tasks: int = 0
    groups: list[ActorDupGroupItem] = Field(default_factory=list)


# --- JAVLIBRARY SYNC (fork) ---


class JavlibrarySyncPayload(BaseModel):
    """读 JavLibrary 账号的三份清单, 读 Emby 播放记录, 执行用户批准的账号写入."""

    emby_only: bool = Field(default=False, exclude_if=lambda v: not v)
    """只读 Emby 的播放记录, 不碰 JavLibrary."""


class JavlibrarySyncResult(BaseModel):
    type: Literal[TaskType.JAVLIBRARY_SYNC] = TaskType.JAVLIBRARY_SYNC
    skipped: str | None = None
    """没有同步的原因 (如总开关关闭); 同步了为空."""
    stopped: str | None = None
    """中途停下的原因类别 (``javlibrary_sync.errors.StopReason``: 登录失效 / 预算用完 / 被拦 ...); 做完为空. 停下后下次运行接着做."""
    owned_listed: int = 0
    watched_listed: int = 0
    wanted_listed: int = 0
    """从账号读到的三份清单的条数."""
    planned_add: int = 0
    planned_remove: int = 0
    """本次要执行的 (用户批准的) 加 / 撤标记数."""
    added: int = 0
    removed: int = 0
    """已完成的加 / 撤."""
    failed: int = 0
    failures: dict[str, int] = Field(default_factory=dict)
    """单部失败的类别 -> 部数 (没找到 / 解析不了 / 站点错误码 ...)."""
    wanted_added: int = 0
    wanted_removed: int = 0
    """想要清单本次新增 / 移除的条数."""
    ajax_sources: dict[str, int] = Field(default_factory=dict)
    """写接口影片 id 的来源 (账本 / 影片快照 / 留存页面 / 详情页 / 检索) -> 部数."""
    ajax_discarded: int = 0
    """页面番号与这部片对不上而丢弃的写接口 id / 站内编号数."""
    emby_only: bool = False
    emby_status: str | None = None
    """``ok`` / ``not_configured`` / ``auth_failed`` / ``unavailable``; 没读为空."""
    emby_watched: int = 0
    """Emby 里有观看记录且认出番号的部数."""
    emby_unrecognized: int = 0
    """有观看记录但认不出番号的条目数."""
    emby_removed: int = 0
    """条目还在、记录没了而清掉 Emby 来源的部数."""
    emby_kept: int = 0
    """条目整个不在了而保留原记录的部数."""


# --- JAVLIBRARY WANT (fork) ---


class JavlibraryWantPayload(BaseModel):
    """把「加入下载」里到期的片在 JavLibrary 上标成「我想要」 / 撤掉 (没有参数: 要写的片从请求表里取)."""


class JavlibraryWantResult(BaseModel):
    type: Literal[TaskType.JAVLIBRARY_WANT] = TaskType.JAVLIBRARY_WANT
    skipped: str | None = None
    stopped: str | None = None
    """中途停下的原因类别 (登录失效 / 被拦 / 预算用完 / 过盾不可用 ...); 做完为空. 站点级原因不计单部失败, 稍后自动再来."""
    due: int = 0
    """本次到期要处理的片数."""
    added: int = 0
    """新写入「我想要」的部数."""
    preexisting: int = 0
    """页面上本来就是「我想要」、没有写的部数."""
    removed: int = 0
    not_on_site: int = 0
    """JavLibrary 上找不到的部数 (不挡论坛搜索, 7 天后再查)."""
    failed: int = 0
    failures: dict[str, int] = Field(default_factory=dict)
    test_mode: bool = False
    """这次运行时测试模式是开着的: 写 JavLibrary 账号的「想要」不进测试模式记账, 一键还原不会撤 (只是标记, 不影响运行)."""


# --- FORUM SEARCH (fork) ---


class ForumSearchPayload(BaseModel):
    """论坛按番号搜帖、下载附件、抽出链接. ``numbers`` 给了就只搜这些 (手动指定, 立刻搜); 空 = 处理全部到期的追踪项."""

    numbers: list[str] = Field(default_factory=list)
    keepalive: bool = False
    """(fork, Q588) 只打开会员页保持登录, 不搜不下."""


class ForumBoardQuota(BaseModel):
    board_id: str
    name: str
    daily_limit: int | None = Field(default=None, description="站方每日上限; 没读到次数数据时为空 (显示「未知」)")
    used: int = Field(description="今日已用 (含本次任务下载的)")
    remaining: int | None = Field(default=None, description="今日剩余; 上限未知时为空")


class ForumSearchResult(BaseModel):
    type: Literal[TaskType.FORUM_SEARCH] = TaskType.FORUM_SEARCH
    skipped: str | None = None
    """没有运行的原因 (总开关关闭 / 登录窗口占着浏览器 / 用户在用电脑而推迟); 运行了为空."""
    stopped: str | None = None
    """中途停下的原因类别 (``forum.errors.StopReason``: 登录失效 / 人机验证没过 / 连续失败 ...); 做完为空. 停下后下次运行接着做."""
    numbers_total: int = 0
    """本次要处理的番号数."""
    searched: int = 0
    candidates: int = 0
    """标题里含该番号的帖子数."""
    downloaded: int = 0
    skipped_quota: int = 0
    """因板块次数用完而没下载的帖子数 (留到明天)."""
    skipped_paid: int = 0
    """附件要花点数而没点下载的帖子数; 不扣次数, 不重试."""
    skipped_no_permission: int = 0
    """附件写明没有下载资格而没点下载的帖子数; 不扣次数, 每周再看一次."""
    links: int = 0
    """新抽出的链接数."""
    errors: int = 0
    failures: dict[str, int] = Field(default_factory=dict)
    found_numbers: list[str] = Field(default_factory=list)
    """本次找到链接的番号."""
    boards: list[ForumBoardQuota] = Field(default_factory=list)
    """任务读到 / 更新后的各板块今日次数."""
    reset_at: datetime | None = None
    """站方次数的下次重置时间 (北京时间 0 点)."""


# --- REVIEW REJUDGE (fork) ---


class ReviewRejudgePayload(BaseModel):
    """冲突审核「重审」: 按现行规则把这一类的待审行重新判一遍 (不联网、不调大模型、不碰整理). 只经审核页确认后提交."""

    kind: RejudgeKind
    ids: list[int] | None = Field(default=None, description="只重审这些审核行; 不给为该类全部待审行")
    metadata_ids: list[int] | None = Field(default=None, description="只重审这些影片的待审行")
    token: str | None = Field(default=None, description="用户确认的预估摘要; 执行时重算与它不一致就不写任何东西")
    rescrape_needed: bool = Field(default=False, description="为「需重刮」的片排带缓存的重刮 (缺的站会联网, 不整理)")
    sync_nfo: bool = Field(default=False, description="分类重名自动合并后同步 NFO (会写库目录); 默认不排")
    dry_run: bool = Field(
        default=False,
        exclude_if=lambda v: not v,
        description="只预估 (预估接口超时未算完时的任务, 或它的重试), 不写任何东西, 结果里带 ``preview``",
    )  # (fork)
    all_samples: bool = Field(
        default=False, exclude_if=lambda v: not v, description="预估时每种结果列出全部样例"
    )  # (fork)
    preview_id: int | None = Field(
        default=None,
        exclude_if=lambda v: v is None,
        description="预估时冻结的范围 (``review_rejudge_previews``): 只处理预估判过的行, 预估后变动的行单独跳过; 给了它就不再看 ``token``",
    )  # (fork)


class RejudgeSamplePayload(BaseModel):  # (fork)
    id: int
    subject: str
    reason: str
    detail: dict[str, Any] = Field(default_factory=dict)


class RejudgePreviewSnapshot(BaseModel):  # (fork)
    """任务里做的预估 (同 ``POST /reviews/{kind}/rejudge`` 同步返回的预估)."""

    kind: RejudgeKind
    total: int
    counts: dict[str, int]
    samples: dict[str, list[RejudgeSamplePayload]]
    reasons: dict[str, int] = Field(default_factory=dict)
    rescrape_films: int = 0
    token: str
    preview_id: int | None = None  # (fork) 冻结范围的编号, 执行时带上


class ReviewRejudgeResult(BaseModel):
    type: Literal[TaskType.REVIEW_REJUDGE] = TaskType.REVIEW_REJUDGE
    kind: RejudgeKind | None = None
    counts: dict[str, int] = Field(default_factory=dict)
    """判定的各结果计数 (自动处理 / 撤回 / 改写 / 保持 / 需重刮 / 需大模型 / 跳过)."""
    applied: dict[str, int] = Field(default_factory=dict)
    """真写库的各结果计数."""
    skipped_changed: int = 0
    """判定到落库之间行已被改动而跳过的条数."""
    skipped_ids: list[int] = Field(default_factory=list, exclude_if=lambda v: not v)  # (fork)
    """冻结范围执行时, 预估之后变动而被跳过的审核行 id (最多 2000 个; 总数见 ``skipped_changed``)."""
    skipped_groups: list[str] = Field(default_factory=list, exclude_if=lambda v: not v)  # (fork)
    """组合重审里整组跳过的子类别 (现判与预估不同, 含前面几组写库带来的变化): 需要重新预估再做; 没有时不出现在载荷里."""
    task_id: int | None = Field(default=None, exclude_if=lambda v: v is None)  # (fork)
    """这次重审任务自己的编号 (任务结果面板「撤销本次重审」按它撤销); 旧结果没有."""
    follow_up_task_ids: list[int] = Field(default_factory=list)
    log_ids: list[int] = Field(default_factory=list)
    stale: bool = False
    """预估摘要与现状不一致, 本轮什么也没写; 被打断后续做时 ``applied`` 是上一轮已经写下的条数."""
    preview: RejudgePreviewSnapshot | None = Field(default=None, exclude_if=lambda v: v is None)  # (fork)
    """``dry_run`` 任务的预估结果; 真执行的任务没有."""


# --- NAME LOCALIZE (fork) ---


class NameLocalizePayload(BaseModel):
    """生成名称中文版. 新名字入库后排一条不机翻的 (只算手动 / 公认 / 字形); 定时与手动「生成」带 ``machine``."""

    kinds: list[NameKind] = Field(default_factory=list, description="只处理这些种类; 为空时按设置处理全部开着的种类")
    names: list[str] = Field(
        default_factory=list, description="只处理这些原名 (须同时只给一个种类); 为空时处理该种类现在用着的全部名字"
    )
    machine: bool = Field(default=False, description="没有公认中文名、也不能按字形转换的名字送本机大模型翻译")
    retry_failed: bool = Field(default=True, description="机翻时重试上次失败的名字")
    max_minutes: int | None = Field(
        default=None, ge=1, le=1440, description="机翻最多跑多少分钟; 为空时按设置 machine_minutes"
    )

    @model_validator(mode="after")
    def _check(self) -> Self:
        if self.names and len(self.kinds) != 1:
            raise ValueError("指定原名时必须且只能指定一个种类")
        return self


class NameLocalizeKindCounts(BaseModel):
    names: int = 0
    """处理的原名数."""
    changed: int = 0
    """中文版有变化 (新生成 / 改写) 的个数."""
    machine_ok: int = 0
    machine_failed: int = 0
    pending_machine: int = 0
    """需要机翻但这次没翻 (没带机翻 / 到了时限 / 翻译器不可用) 的个数."""


class NameLocalizeResult(BaseModel):
    type: Literal[TaskType.NAME_LOCALIZE] = TaskType.NAME_LOCALIZE
    kinds: dict[NameKind, NameLocalizeKindCounts] = Field(default_factory=dict)
    stopped_early: bool = False
    """机翻到了时限, 剩下的留到下一次."""
    note: str | None = None
    failures: list[str] = Field(default_factory=list)
    """机翻失败明细 (原名: 原因), 有上限."""


# --- CLOUD115 (fork) ---


class Cloud115ScanPayload(BaseModel):
    """盘点 115 网盘 (只读): 接着最近一次没做完的盘点. 从头盘点由提交方先中止没做完的那次 (``cloud115_open_scan``), 只列一部分由提交方先开好 (``cloud115_partial_scan``)."""


class Cloud115ScanResult(BaseModel):
    type: Literal[TaskType.CLOUD115_SCAN] = TaskType.CLOUD115_SCAN
    scan_id: int = 0
    finished: bool = False
    """整个网盘都列完了; 中途停下为假, 下次接着列."""
    dirs_listed: int = 0
    entries_seen: int = 0
    """这次盘点累计列到的文件夹数与条目数 (接着做时含之前的部分)."""
    vanished_dirs: int = 0
    removed: int = 0
    """列完后从索引里删掉的旧条目 (115 上已经没有的)."""
    stopped: str | None = None
    """中途停下的原因 (``cloud115.api.StopReason``)."""


class Cloud115ApplyPayload(BaseModel):
    """执行整理清单里选中的几类, 或撤销一批 (``undo_batch`` = 那次整理任务的 id; 重新打包换掉的一份为负数)."""

    kinds: list[Cloud115PlanKind] = Field(default_factory=list)
    until_done: bool = False
    """不受每次步数上限约束, 一直做到清单做完."""
    undo_batch: int | None = None
    archive_mode: str | None = None
    """提交时的归档方式; 执行时和设置不一致 (含没记) 就不执行. 撤销不看它."""
    seen: list[str] | None = None
    """提交时用户看到的清单各项的指纹 (``cloud115.plan.step_key``); 执行时只做这些, 没记就不执行. 撤销不看它."""

    @model_validator(mode="after")
    def _check(self) -> Self:
        if self.undo_batch == 0:
            raise ValueError("批次号不能是 0")
        if self.undo_batch is None and not self.kinds:
            raise ValueError("没有选要做的整理")
        if self.undo_batch is not None and self.kinds:
            raise ValueError("撤销时不能同时执行整理")
        if len(set(self.kinds)) != len(self.kinds):
            raise ValueError("整理种类不能重复")
        return self


class Cloud115ApplyResult(BaseModel):
    type: Literal[TaskType.CLOUD115_APPLY] = TaskType.CLOUD115_APPLY
    batch: int = 0
    """这一批的编号 (= 任务 id); 撤销时填它."""
    undo_batch: int | None = None
    """撤销的是哪一批; 执行整理时为空."""
    total: int = 0
    steps: int = 0
    deleted: int = 0
    moved: int = 0
    copied: int = 0
    renamed: int = 0
    dirs_created: int = 0
    dirs_removed: int = 0
    restored: int = 0
    skipped: int = 0
    failed: int = 0
    remaining: int = 0
    """没轮到的项 (步数用完或中途停下); 再执行一次接着做."""
    stopped: str | None = None
    problems: list[str] = Field(default_factory=list)
    unseen: int = 0
    """看过清单以后才多出来的项数, 一项也没做."""
    unseen_paths: list[str] = Field(default_factory=list)
    """这些项的文件路径 (最多 30 条)."""


class TranscodeReplacePayload(BaseModel):
    """用转好的文件换掉片库里的旧文件. 每一件都由用户点过."""

    job_ids: list[int] = Field(min_length=1, max_length=1000)
    """``transcode_jobs.id``."""
    restore: bool = False
    """反过来: 把换下来的旧文件换回去."""


class TranscodeReplaceResult(BaseModel):
    type: Literal[TaskType.TRANSCODE_REPLACE] = TaskType.TRANSCODE_REPLACE
    restore: bool = False
    total: int = 0
    replaced: int = 0
    saved: int = 0
    """旧的已存好, 等传到 115 以后自动换的."""
    problems: list[str] = Field(default_factory=list)
    """没换成的与为什么."""
    notes: list[str] = Field(default_factory=list)
    """换了但要知道的事."""

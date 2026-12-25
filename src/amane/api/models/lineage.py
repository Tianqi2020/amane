"""来源追溯 (第二层) 的接口模型."""

from typing import Any, Literal

from pydantic import BaseModel, Field


class LineageTraceRequest(BaseModel):
    """可以组合的条件 (取交集); 都不给时返回当前所有字段取值 (受 ``limit`` 限制)."""

    numbers: list[str] = Field(default_factory=list)
    fields: list[str] = Field(default_factory=list)
    origins: list[str] = Field(default_factory=list)
    """来源类别: ``site`` / ``manual`` / ``legacy_nfo`` / ``derived`` / ``unsourced`` ..."""
    sites: list[str] = Field(default_factory=list)
    verdicts: list[str] = Field(default_factory=list)
    """来源站在写入那次判定里的结论: accepted / excluded / held / disputed / demoted / released / stale / failed."""
    duration_relations: list[str] = Field(default_factory=list)
    """来源站片长与文件时长的关系: match / near / far / none."""
    payload_sha256: str | None = None
    since: str | None = None
    until: str | None = None
    product_mismatch: bool = False
    ever_affected: bool = False
    locked_barred: bool = False
    include_superseded: bool = False
    selfcheck: bool = False
    """为真时只做自检 (库值无来源记录等), 其余条件忽略."""
    limit: int = Field(default=1000, ge=1, le=20000)


class LineageTraceRow(BaseModel):
    id: int
    number: str
    variant: str
    field: str
    item_index: int
    value: Any
    origin: str
    source_key: str | None
    verdict: str | None
    duration_relation: str | None
    basis: str | None
    product_key: str | None
    locked: bool
    judged_at: str
    written_at: str
    superseded_at: str | None
    payload_sha256: str | None
    task_id: int | None
    later_verdicts: list[str]


class LineageSelfCheckIssue(BaseModel):
    number: str
    variant: str
    kind: str
    field: str | None
    detail: str


class LineageTraceResponse(BaseModel):
    rows: list[LineageTraceRow]
    by_number: dict[str, int]
    by_field: dict[str, int]
    truncated: bool
    suspect_sites: dict[str, list[str]]
    """命中的番号 -> 来源站: 一键重刮对这些站关缓存."""
    issues: list[LineageSelfCheckIssue]
    """自检结果 (仅 ``selfcheck`` 为真时)."""


class LineageRescrapeRequest(BaseModel):
    """对选中的片排刮削: 命中的可疑站关缓存强制重新请求, 其余站照常用缓存. 不落盘、不整理."""

    suspects: dict[str, list[str]]
    """番号 -> 要强制重新请求的站."""


class LineageRescrapeResponse(BaseModel):
    submitted: int
    missing: int
    task_ids: list[int]


class LineageBackfillResponse(BaseModel):
    task_id: int = Field(description="提交的 LINEAGE_BACKFILL 任务 id")


class LineageFieldSource(BaseModel):
    """影片详情「字段来源」面板的一行."""

    field: str
    item_index: int
    group: str | None
    value: Any
    origin: str
    source_key: str | None
    verdict: str | None
    basis: str | None
    locked: bool
    judged_at: str


class LineageIssue(BaseModel):
    """详情页的提示: 锁定的值, 它的来源站被判成了另一部 (可以改用别的站, 或解锁让它随刮削更新)."""

    kind: str
    """``locked_source_barred``: 锁定值的来源被排除 / 定不下 / 存疑."""
    field: str
    source_key: str | None
    verdict: str | None
    alternatives: list[str]
    """能给这个字段供值的其它站 (未被排除 / 定不下 / 存疑, 且快照里有值)."""


class LineageDisagreement(BaseModel):
    """字段分歧: 多个独立站点组给出的值与取值站的不一致, 只记录不改值; 可以一键改用多数那边的站."""

    field: str
    chosen_source: str | None
    majority: Any
    values: dict[str, Any]
    candidate_sites: list[str]
    """多数那一边的站 (一键换源的候选)."""


class LineageMovieResponse(BaseModel):
    metadata_id: int
    judgment: dict[str, Any] | None
    verdicts: list[dict[str, Any]]
    fields: list[LineageFieldSource]
    issues: list[LineageIssue]
    disagreements: list[LineageDisagreement]


class LineageChooseSourceRequest(BaseModel):
    field: str
    site: str
    keep_locked: bool = False
    """换源后是否保持锁定; 默认解锁, 之后随刮削更新."""


class LineageChooseSourceResponse(BaseModel):
    metadata_id: int
    field: str
    site: str
    value: Any


GapState = Literal["failed", "missing", "circuit_skipped", "permanent"]


def _default_gap_states() -> list[GapState]:
    return ["failed", "circuit_skipped"]


class SiteGapItem(BaseModel):
    metadata_id: int
    number: str
    variant: str
    content_type: str
    state: GapState
    """``failed`` = 请求失败过 (原因见 ``reason``); ``missing`` = 没有快照或没查; ``permanent`` = 固定失败 (原因见 ``reason``, 不自动重试, 可手动补抓)."""
    reason: str | None
    """快照 ``_stale.reason`` (失败原因, 如 ``login_required``)."""
    tried_at: str | None
    source: Literal["raw", "lineage", "rescue"]
    """判定依据: 库里的快照状态 / 第二层逐站结论."""
    next_retry_at: str | None = None
    """(fork) 暂时失败的兜底站失败行下次自动重试的时刻 (ISO); 固定失败 (``state=permanent``) 不会自动重试, 此项为空."""


class SiteGapsResponse(BaseModel):
    site: str
    items: list[SiteGapItem]
    counts: dict[str, int]
    """按 ``state`` 计数 (不受 ``limit`` 截断影响的是 ``items`` 条数, 不是总数)."""
    truncated: bool


class SiteGapsRescrapeRequest(BaseModel):
    site: str
    states: list[GapState] = Field(default_factory=_default_gap_states)
    """默认补 ``failed`` 与 ``circuit_skipped`` (登录失效熔断期间被跳过的); ``missing`` 要显式传: 它包含「站里本来就没有这部片」的情况, 全补会白白请求一大批永远没有结果的片."""
    numbers: list[str] = Field(default_factory=list)
    """只补这些番号 (在清单里的才排); 空 = 清单里全部."""
    limit: int | None = Field(default=None, ge=1)
    """最多排这么多部 (按库 id 升序); 空 = 不限. 配合限速分批补抓."""


class RuleChangeItem(BaseModel):
    id: str
    title: str
    effective_at: str
    """规则生效时间 (UTC, ISO)."""
    commit: str
    subject: Literal["movie", "actor", "facet"]
    rerun_task: str
    """要重跑的任务类型 (``TaskType`` 取值)."""
    note: str
    total: int
    pending: int | None
    """还没按新规则重跑过的对象数; 第二层不可用而判不出时为空. 判定口径与局限见 ``lineage.rule_changes``."""
    paused: int = 0
    """(fork) 暂停处理、重算会跳过的影片数; 不在 ``total`` / ``pending`` 里."""


class RuleChangesResponse(BaseModel):
    items: list[RuleChangeItem]

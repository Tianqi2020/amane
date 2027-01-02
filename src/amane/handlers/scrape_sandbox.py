"""离线重算的沙盒 (``RECOMPUTE``): 在刮削管线 (``ScrapeHandler._handle``) 上加一个只算不写的模式.

不另写一套聚合, 也不改 ``aggregate()`` 的任何规则: 沙盒里跑的就是同一条管线, 只改四件事 (``sb`` 为 ``None`` 时 ``_handle`` 的行为完全不变):

1. **快照来自来源库**: ``Sandbox.raw`` 是这部片各站的当前快照 (第一层 ``sources.db``, 缺的站退回库里 ``metadata.raw``), 经 ``SandboxRepo``
   换进 ``get_metadata_by_number`` / ``list_metadata_by_number`` 的返回值, 管线里所有读 ``prior.raw`` 的地方看到的都是它;
2. **所有站只用缓存**: 不请求、不调兜底站、不读文件旁的旧 NFO (旧 NFO 走库里的快照比对);
3. **模型只复用旧答复**: ``llm/offline.py`` 的闸门不放行, 需要模型的步骤记进 ``needs_model``;
4. **跑到图片物化之前就停**: 算出的值放进 ``Sandbox.outcome`` 交给重算任务, 不物化、不写库、不写第二层、不排后续任务.

``SandboxRepo`` 是兜底: 沙盒里经 ``self._repo`` 调任何不在只读清单里的仓库方法都抛 ``SandboxWriteBlocked`` (这部片记成失败并留下方法名),
所以漏掉的写操作不会悄悄写库, 而是在试跑时就暴露出来. 合同测试 (``tests/handlers/test_scrape_sandbox_contract.py``) 再用 AST 核对 ``_handle`` 里的
每个写调用都在 ``sb is None`` 的保护下.
"""

from __future__ import annotations

from collections.abc import Generator, Iterable, Mapping
from contextlib import contextmanager
from contextvars import ContextVar
from dataclasses import dataclass, field
from typing import TYPE_CHECKING, Any, cast

from ..aggregate.rescue import RESCUE_MARK
from ..aggregate.stale import CONSENSUS_MARK, IDENTITY_MARK, STALE_MARK
from ..aggregate.unmask import FieldUnmask, UnmaskStatus
from ..llm.offline import OfflineGate
from ..media.still_choice import OTHER_EDITION_MARK
from .models import PlotOutcome

if TYPE_CHECKING:
    from ..aggregate.models import AggregatedMetadata, AggregateResult
    from ..db.models import Metadata
    from ..db.repository import Repository

__all__ = [
    "MARK_KEYS",
    "READ_METHODS",
    "READ_PREFIXES",
    "Sandbox",
    "SandboxOutcome",
    "SandboxRaw",
    "SandboxRepo",
    "SandboxWriteBlocked",
    "build_sandbox_raw",
    "current_sandbox",
    "sandbox",
]

MARK_KEYS: tuple[str, ...] = (
    STALE_MARK,
    IDENTITY_MARK,
    CONSENSUS_MARK,
    RESCUE_MARK,
    OTHER_EDITION_MARK,
    "_restored_from",
)
"""库里 ``raw`` 的快照上的内部标记: 来源库的快照内容里没有它们 (入库时去掉), 重算时从 ``metadata.raw`` 叠加回来, 用户的放行 / 排除判断仍然生效."""

READ_PREFIXES: tuple[str, ...] = ("get_", "list_", "has_", "count_", "find_", "load_")
READ_METHODS: frozenset[str] = frozenset(
    {
        # 不以读前缀开头、但只读的仓库方法 (刮削管线里用到的). 新增的只读方法要先在这里登记, 否则沙盒里调用会被拒绝.
        "movie_compilations",  # (fork) 合集识别
        "series_catalog_mgstage_name",  # (fork) 打码系列名按系列目录补
        "actor_ids_by_name",
        "actors_with_undated_film_pages",
        "actors_with_unread_film_pages",
        "lookup_actors_by_name",
        "actor_ids_by_match_key",
        "actor_male_names",
        "costar_male_names",
        "actor_strong_links",
        "actor_entities_with_ambiguity",
        "actor_match_keys",
        "actor_match_entities",
        "approved_costar_names",
        "revoked_costar_names",
        "costar_identity_check",
        "costar_independent_listing",
        "costar_split_names",  # (fork)
        "costar_coverage_gaps",  # (fork, Q336)
        "copy_duration",
        "unresolved_rescue_failures",
        "live_metadata_ids",
        "tag_translated_names",
        "maker_lexicon",
        "series_census",
        "actor_gender_confirmed_names",
        "established_actor_ids",
        "placeholder_actor_ids",
        "lone_actor_ids",
        "actor_name_candidates",
        "actor_performer_flags",
        "actor_year_form_evidence",
    }
)


class SandboxWriteBlocked(RuntimeError):
    """沙盒里调用了会写库的仓库方法."""


@dataclass
class SandboxOutcome:
    """沙盒跑到物化之前算出的结果 (还没落库的值, 与库里当前值比较)."""

    metadata: AggregatedMetadata
    field_sources: dict[str, str]
    item_sources: dict[str, dict[str, str]]
    excluded: list[dict[str, Any]] = field(default_factory=list)
    held: list[dict[str, Any]] = field(default_factory=list)
    disputed: list[dict[str, Any]] = field(default_factory=list)
    demoted: list[dict[str, Any]] = field(default_factory=list)
    witness: dict[str, Any] | None = None
    translation_events: list[Any] = field(default_factory=list)
    nfo: dict[str, Any] | None = None
    """旧 NFO 快照比对的摘要 (``pending`` 待审字段数等); 没有旧 NFO 快照时为 ``None``."""
    locked_fields: list[str] = field(default_factory=list)
    """库里这部片当前锁着的字段 (重算不改它们, 比较时标 ``locked``)."""
    failed_sites: list[str] = field(default_factory=list)
    rescue_report: list[dict[str, Any]] = field(default_factory=list)
    """第三段每个兜底站的结果 (``RescueSiteReport`` 的字典形式), 离线重算导出各站状态用."""
    rescue_accepted: list[str] = field(default_factory=list)
    rescue_fields: dict[str, list[str]] = field(default_factory=dict)
    same_number: dict[str, dict[str, Any]] = field(default_factory=dict)
    """各站同号多部片的挑片结果 (``aggregate.same_number_cache.same_number_states``): 选了哪个商品 / 同号分不清."""
    not_aggregated: dict[str, str] = field(default_factory=dict)
    """沙盒里有快照、却没进聚合的站 → 原因 (``identity:<state>`` / ``stale:<reason>``): 被 ``_identity`` / ``_stale`` 标记挡在外面的站."""
    voided_witness_marks: list[str] = field(default_factory=list)
    """离线重判时作废的旧标记 (``basis == file_witness``: 以前用旧 NFO 当证人判出来的排除 / 搁置) 的站键; 它们不再挡住重判结果."""
    rejudge_conflict: list[str] = field(default_factory=list)
    """「身份重判冲突」的原因 (见 ``ScrapeHandler._rejudge_conflict``): 非空表示这部片沿用了站与站之间核对得出的旧身份标记 (留痕; 结果照常可采用)."""
    tag_glyph_target: Any = None
    """写库时标签归并用的字形目标 (开了标签翻译且目标是中文时非空), 供重算预演写库时的名字规整."""
    field_notes: dict[str, list[str]] = field(default_factory=dict)
    """字段 -> 取值过程的说明 (``AggregateResult.field_notes``): 重算据 ``gate_rejected:`` 区分「闸门拒绝」与「来源没了」造成的变空."""
    unmask_review: dict[str, list[dict[str, Any]]] = field(default_factory=dict)
    """字段 -> 还原后仍定不下、要人工判定的打码处 (``masked`` / ``options`` / ``context``): 重算的差异明细据此列出候选写法,
    采用后写下的还原记录进「打码还原」审核 (``unmask_review_of``)."""
    unmask_spans: dict[str, list[dict[str, Any]]] = field(default_factory=dict)
    """(fork) 字段 -> 这次还原判定的每一处打码 (``start`` / ``masked`` / ``status``): 重算据此核对库里的还原记录有没有覆盖每一处 (没有就算差异, 采用后补记)."""
    written_raw: dict[str, dict[str, Any]] = field(default_factory=dict)
    """(fork) 真写库时 ``raw`` 会变成的样子 (沙盒快照上盖本次的快照与重判后的身份标记, 与 ``upsert_metadata`` 的按站合并同一口径);
    重算预演写库时的名字规整用它 (演员名靠同片别的网上来源当见证归到哪位, 要看重判之后的标记, 不是沙盒里的旧标记)."""
    agreed_cast: list[list[str]] = field(default_factory=list)
    """(fork) 两个独立站点组一致的完整演员表 (``AggregateResult.agreed_cast``)."""
    remaster_dropped: list[str] = field(default_factory=list)
    """(fork, Q559) ``AggregateResult.remaster_dropped``."""
    costars: list[dict[str, Any]] = field(default_factory=list)
    """(fork) 这次判出的共演记录 (``AggregateResult.costars``, 含收尾裁定的结论): 重算据此核对库里的待审共演还在不在待审."""
    costar_record: bool = False
    """(fork) 这次记了共演 (``costars`` 为空才说明真的没有)."""
    aggregate_result: AggregateResult | None = None
    """(fork, Q336) 这次聚合结果: 重算的演员表改动预览据此解释原因."""
    approved_costars: list[str] = field(default_factory=list)
    """(fork, Q336) 用户在待审里采纳过的名字."""
    revoked_costars: list[str] = field(default_factory=list)
    """(fork, Q336) 用户撤回过的名字."""
    plot_outcome: PlotOutcome | None = None
    """(fork) 简介译文合不合格 (同 ``ScrapeResult.plot_outcome``); 只读缓存的重算没问过模型, 为 ``None``."""


def unmask_review_of(unmasked: Iterable[FieldUnmask]) -> dict[str, list[dict[str, Any]]]:
    """还原结果里仍待人工判定 (``REVIEW``) 的打码处, 按字段列出; 没有的字段不出现."""
    out: dict[str, list[dict[str, Any]]] = {}
    for item in unmasked:
        pending = [
            {"masked": span.masked, "options": list(span.options), "context": span.context}
            for span in item.spans
            if span.status is UnmaskStatus.REVIEW
        ]
        if pending:
            out[str(item.field)] = pending
    return out


def unmask_spans_of(unmasked: Iterable[FieldUnmask]) -> dict[str, list[dict[str, Any]]]:
    """(fork) 还原结果里每一处打码的位置与判定, 按字段列出 (含已还原与保留的)."""
    return {
        str(item.field): [{"start": s.start, "masked": s.masked, "status": str(s.status)} for s in item.spans]
        for item in unmasked
        if item.spans
    }


@dataclass
class Sandbox:
    raw: dict[str, dict[str, Any]]
    number: str
    variant: str = ""
    gate: OfflineGate = field(default_factory=OfflineGate)
    outcome: SandboxOutcome | None = None
    online_not_found: bool = False
    """刮削在「所有来源都没给出元数据」处失败 (``未找到元数据``): 结构化标志, 重算据此判 ``no_online_source``, 不看错误文案."""
    side_effects_blocked: list[str] = field(default_factory=list)
    """沙盒里跳过的写操作 (名字去重保序); 只记这次真的会走到的."""
    blocked_writes: list[str] = field(default_factory=list)
    """被 ``SandboxRepo`` 拒绝的仓库方法 (不该出现; 出现说明 ``_handle`` 里有写操作没挂保护)."""
    _guard: SandboxRepo | None = None

    @property
    def needs_model(self) -> list[str]:
        return self.gate.needs_model

    def block(self, name: str) -> None:
        if name not in self.side_effects_blocked:
            self.side_effects_blocked.append(name)

    def guard(self, repo: Repository) -> Repository:
        if self._guard is None or self._guard.real is not repo:
            self._guard = SandboxRepo(repo, self)
        return cast("Repository", self._guard)


_SANDBOX: ContextVar[Sandbox | None] = ContextVar("scrape_sandbox", default=None)


def current_sandbox() -> Sandbox | None:
    return _SANDBOX.get()


@contextmanager
def sandbox(sb: Sandbox) -> Generator[Sandbox]:
    token = _SANDBOX.set(sb)
    try:
        yield sb
    finally:
        _SANDBOX.reset(token)


class SandboxRepo:
    """沙盒里的 ``Repository``: 只读方法照常转给真仓库, 这部片的快照换成 ``Sandbox.raw``, 其余方法一律拒绝."""

    def __init__(self, repo: Repository, sb: Sandbox) -> None:
        self.real = repo
        self._sb = sb

    def _swap(self, row: Metadata | None) -> Metadata | None:
        if row is None:
            return None
        if row.number.casefold() != self._sb.number.casefold() or (row.variant or "") != self._sb.variant:
            return row
        return row.model_copy(update={"raw": self._sb.raw})

    async def get_metadata_by_number(self, number: str, variant: str = "") -> Metadata | None:
        return self._swap(await self.real.get_metadata_by_number(number, variant))

    async def list_metadata_by_number(self, number: str) -> list[Metadata]:
        rows = await self.real.list_metadata_by_number(number)
        return [swapped for row in rows if (swapped := self._swap(row)) is not None]

    def __getattr__(self, name: str) -> Any:
        attr = getattr(self.real, name)
        if name.startswith("_") or not callable(attr):
            return attr
        if name.startswith(READ_PREFIXES) or name in READ_METHODS:
            return attr
        self._sb.blocked_writes.append(name)

        def refuse(*args: Any, **kwargs: Any) -> Any:
            raise SandboxWriteBlocked(f"离线重算的沙盒里不允许调用仓库方法 {name}")

        return refuse


@dataclass
class SandboxRaw:
    raw: dict[str, dict[str, Any]]
    raw_only_sites: list[str] = field(default_factory=list)
    """库里 ``raw`` 有、来源库没有当前行的站 (沙盒用库里的快照)."""
    sources_only_sites: list[str] = field(default_factory=list)
    """来源库有、库里 ``raw`` 没有的站 (例如被删过的)."""
    changed_sites: list[str] = field(default_factory=list)
    """两处都有、但内容不同的站 (沙盒用来源库的)."""


async def current_snapshots(
    store: Any, repo: Any, metadata_id: int, number: str, *, reparsed: dict[str, list[dict[str, Any]]] | None = None
) -> dict[str, dict[str, Any]]:
    """来源库里这部片的当前快照 (离线重算与离线采用共用): 同号有多个条目时只认明确归属这部片的快照行 (没有 metadata_id 的按番号行可能是兄弟条目的)."""
    by_number = len(await repo.list_metadata_by_number(number)) < 2
    # (fork) 库里 raw 记着这部片各站现用的详情页: 同站有几页 (一致性核对改取过另一部片) 时先取现用的那页, 不让错的那页因重新抓到而变成「最新」
    meta = await repo.get_metadata(metadata_id)
    prefer = {
        key: str(snap["source_url"])
        for key, snap in ((meta.raw if meta is not None else None) or {}).items()
        if isinstance(snap, Mapping) and snap.get("source_url")
    }
    return await store.current_movie_raw(
        metadata_id, number, by_number=by_number, prefer_urls=prefer, reparsed=reparsed
    )


def build_sandbox_raw(db_raw: Mapping[str, Any] | None, sources: Mapping[str, Mapping[str, Any]]) -> SandboxRaw:
    """沙盒的快照集合: 站集合以库里 ``raw`` 为准, 每站内容取来源库当前行 (没有就用 ``raw`` 的), 再叠加 ``raw`` 上的内部标记;
    来源库里有而 ``raw`` 里没有的站也放进来."""
    from ..db.raw_archive import payload_sha256
    from ..lineage.first_layer import loose_payload

    db_raw = db_raw or {}
    out = SandboxRaw(raw={})
    for key, snapshot in db_raw.items():
        if not isinstance(snapshot, Mapping):
            continue  # 存量里的非字典快照不当快照
        stored = sources.get(key)
        if stored is None:
            payload = dict(snapshot)
            out.raw_only_sites.append(key)
        else:
            payload = dict(stored)
            if payload_sha256(payload) != payload_sha256(snapshot):
                out.changed_sites.append(key)
            for mark in MARK_KEYS:
                if mark in snapshot:
                    payload[mark] = snapshot[mark]
            # (fork) 来源库按「只差核对记号」认成同一份时没有这个记号: 沿用库里的, 免得缓存模式又为它重新请求
            if (note := snapshot.get("same_number_check")) and loose_payload(payload) == loose_payload(snapshot):
                payload["same_number_check"] = note
        out.raw[key] = payload
    for key, stored in sources.items():
        if key not in out.raw and key not in db_raw:
            out.raw[key] = dict(stored)
            out.sources_only_sites.append(key)
    return out

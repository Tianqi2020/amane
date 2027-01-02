"""站点这次没取到时, 库里保留下来的旧快照的「旧数据」标记.

数据三层: ``Metadata.raw`` / ``Actor.raw`` 的站点快照是外部原始数据, 某站这次没取到 (网络、登录墙、限流、超时、被拦截、
查无此片, 或没查: 路由里删掉了、按番号前缀跳过、同号多条目分不清、结果与线索对不上) 不能让旧快照消失; 只有站级身份核对排除
(``excluded_sources``) 才删 (待数据三层第 0 期的「覆盖 / 删除前先归档」合入后改成先归档再删).

保留下来的快照多一个内部键 ``_stale: {at, reason, http_status?, detail?}``: ``at`` 是这次任务的时间, ``reason`` 是失败原因
(``FailureReason`` 的值) 或 ``skipped_by_prefix`` / ``not_in_route`` / ``not_fetched`` / ``ambiguous`` / ``clue_mismatch``.
它不是 ``MediaMetadata`` 字段 (反序列化时被忽略, 与 ``rescue.RESCUE_MARK`` 同类); 站点下次取到时整份快照被新的取代, 标记随之消失.

**读库的地方一律经 ``current_sources``**: 带 ``_stale`` 的快照是「最后一次取到的数据」, 可能已经过时或属于另一部片,
不能当作这部片现在的证据 (审核比对、完整性、分类 / 标签统计、评分人数、系列文件夹审核)、也不应让用户当现值去选.
唯一的例外是缓存复用: 重刮复用库里快照时, 带 ``_stale`` 的快照照常可用 (理由: 它是最后一次真正取到的数据, 总好过没有; 复用后
任务结果把它记为缓存命中, 库里的标记不被冲掉, 见 ``handlers/scrape.py``).

站级身份核对排除 (``excluded_sources``) 的站不再删快照, 而是保留并打 ``_identity`` 标记 (``identity_mark``): 快照记的是
「另一部片」的数据, 留着是为了事后能追溯 (谁排的、依据哪几维、当时的原值), 但它不是这部片的证据. ``current_sources`` 跳过它,
缓存模式遇到它一律重新请求 (``retry_decision`` 返回 ``refetch``): 站点可能这次就给对了 (带上文件时长挑到实体版等).
与数据三层第 0 期 (覆盖 / 删除前先归档, PR 124) 的关系: 本机制只是不再删除, 第 0 期合入后「覆盖旧快照前先归档」对它照常生效,
不需要为排除站另开分支.
"""

from __future__ import annotations

from collections.abc import Collection, Iterable, Mapping, Sequence
from dataclasses import dataclass, field
from datetime import UTC, datetime, timedelta
from typing import Any

from ..crawlers.models import MediaMetadata
from ..net.errors import BROWSER_PAUSED_DETAIL
from ..observability.models import SiteOutcomeKind, SiteOutcomeRecord

STALE_MARK = "_stale"
IDENTITY_MARK = "_identity"
"""站级身份核对留下的标记 ``{state: excluded | held, at, conflicts_with, dimensions, ...}``: 快照属于另一部片 (excluded) 或
身份尚未判定、不供值 (held). 不是 ``MediaMetadata`` 字段, 反序列化时被忽略; 站点下次取到时整份快照被新的取代, 标记随之消失."""

CONSENSUS_MARK = "_consensus"
"""(fork) 跨站一致性核对把这个站判成选错了片 (同号另一部) 后留的记录 ``{winner: [站...], year, result, at}``: ``result`` 是 ``replaced`` (按胜出那部片的线索
重取到了另一部) / ``kept`` (重取仍不是 / 取不到, 保留原结果) / ``not_refetchable`` (这个站不能按证据挑片, 没有重取). 胜出的片没变时下次核对不再重取;
被判排除的快照 (``_identity``) 带着它时缓存模式也不再为它发请求 (点名重刮除外). 不是 ``MediaMetadata`` 字段, 与 ``_identity`` 同类, 站点下次取到时随整份快照被取代."""

REASON_SKIPPED_BY_PREFIX = "skipped_by_prefix"
REASON_NOT_IN_ROUTE = "not_in_route"
REASON_NOT_FETCHED = "not_fetched"
REASON_AMBIGUOUS = "ambiguous"
REASON_CLUE_MISMATCH = "clue_mismatch"
REASON_NFO_NOT_FOUND = "nfo_not_found"

#: 不是「请求失败」的原因: 这类旧快照缓存模式下不会触发重新请求 (没查 / 路由外 / 不是这部片 / NFO 没读到).
NON_FAILURE_REASONS = frozenset(
    {
        REASON_SKIPPED_BY_PREFIX,
        REASON_NOT_IN_ROUTE,
        REASON_NOT_FETCHED,
        REASON_AMBIGUOUS,
        REASON_CLUE_MISMATCH,
        REASON_NFO_NOT_FOUND,
    }
)


#: 同号分不清 / 线索对不上: 旧快照可能属于另一部片, 永不当缓存复用、永不作为回退快照进聚合; 重新请求再失败也保留这个原因.
PINNED_REASONS = frozenset({REASON_AMBIGUOUS, REASON_CLUE_MISMATCH})

_HOUR = timedelta(hours=1)
#: 失败类原因的重试冷却: 自上次**真的发出请求**起这么久之内, 缓存模式照常复用旧快照、不再请求. 不在表里的失败原因取 ``DEFAULT_COOLDOWN``.
RETRY_COOLDOWN: dict[str, timedelta] = {
    "login_required": 24 * _HOUR,
    "account_suspended": 24 * _HOUR,
    "cloudflare_challenge": 24 * _HOUR,
    "cloudflare_blocked": 24 * _HOUR,
    "ip_banned": 24 * _HOUR,
    "geo_restricted": 24 * _HOUR,
    "age_verification": 24 * _HOUR,
    "parse_error": 24 * _HOUR,
    "no_usable_metadata": 7 * 24 * _HOUR,
    "not_found": 7 * 24 * _HOUR,
    "timeout": _HOUR,
    "network": _HOUR,
}
DEFAULT_COOLDOWN = _HOUR


def retry_decision(snapshot: object, now: datetime | None = None) -> str:
    """缓存模式下怎样对待库里的快照: ``refetch`` 也适用于带 ``_identity`` 的快照 (另一部片 / 身份未定); ``reuse`` (没标记, 当缓存) / ``cooling`` (失败类且在冷却期内: 复用旧快照、不请求) /
    ``retry`` (先重新请求一次, 请求不到才退回旧快照: 失败类冷却已过, 或没查 / 路由外这类非失败原因 — 站点现在回到路由里了) /
    ``refetch`` (同号分不清 / 线索对不上: 不当缓存, 重新请求, 失败也不退回) / ``skip`` (带 ``_identity`` 又在失败冷却期内: 不请求、不复用, 当空)."""
    if is_identity_marked(snapshot) or needs_refetch_mark(snapshot):
        # 另一部片 / 身份未定的快照不当缓存: 重新请求. 但它同时带 _stale 且仍在失败冷却期内时, 站点刚请求失败过 —
        # 不发请求, 也不复用这份可能属于另一部片的旧快照, 本次当空结果 (``skip``).
        if isinstance(snapshot, Mapping) and is_stale(snapshot):
            bare = {k: v for k, v in snapshot.items() if k != IDENTITY_MARK}
            if retry_decision(bare, now) == "cooling":
                return "skip"
        return "refetch"
    reason = stale_reason(snapshot)
    if reason is None:
        # (fork) 上次有页面没取到 (``MediaMetadata.partial``): 不当定论, 再请求一次, 请求不到仍用这份
        return "retry" if isinstance(snapshot, Mapping) and snapshot.get("partial") else "reuse"
    if reason in PINNED_REASONS:
        return "refetch"
    if not is_failure_reason(reason):
        return "retry"
    mark = snapshot.get(STALE_MARK) if isinstance(snapshot, Mapping) else None
    tried = mark.get("tried_at") if isinstance(mark, Mapping) else None
    try:
        tried_at = datetime.fromisoformat(str(tried))
    except ValueError:
        return "retry"  # 没有 tried_at (旧标记): 视为冷却已过
    if tried_at.tzinfo is None:
        tried_at = tried_at.replace(tzinfo=UTC)
    if (now or datetime.now(UTC)) - tried_at < RETRY_COOLDOWN.get(reason, DEFAULT_COOLDOWN):
        return "cooling"
    return "retry"


def is_failure_reason(reason: str) -> bool:
    """``_stale.reason`` 是请求失败类 (``FailureReason`` 的值或 ``unknown``): 缓存模式下值得重新请求一次."""
    return reason not in NON_FAILURE_REASONS


def stale_reason(snapshot: object) -> str | None:
    """快照的 ``_stale.reason``; 没有标记返回 None."""
    mark = snapshot.get(STALE_MARK) if isinstance(snapshot, Mapping) else None
    if isinstance(mark, Mapping):
        return str(mark.get("reason") or "unknown")
    return "unknown" if mark is not None else None


def is_stale(snapshot: object) -> bool:
    return isinstance(snapshot, Mapping) and STALE_MARK in snapshot


NARROWED_REASON = "nfo_narrowed"
"""窄化重聚合丢掉的站的排除理由 (旧 NFO 与几个站一致、这些站与它们判为不同片; 没有逐维冲突, 理由只能是这个). 现行代码不再写这种标记,
只有旧库里留下的. (fork) 依据里掺了旧 NFO (清单 A-16: 不能决定是不是同一部), 按旧 NFO 证人标记处理: 离线重判时去掉、只按站与站之间重新核对,
不拿它挡回重判结果 (``identity.is_nfo_witness_mark``)."""

IDENTITY_DEMOTED = "demoted"
"""``_identity.state`` 的取值之一: 同作品、不同商品的站 (片长与文件差很远): 站点数据当证据照常用, 但商品字段不取; 缓存模式重新请求."""
IDENTITY_DISPUTED = "disputed"
"""``_identity.state`` 的取值之一: 存疑的站 (没有足够把握排除): 站点数据照常用, 但缓存模式重新请求 (复用缓存修不好错商品)."""
_RECORD_STATES = frozenset({"released", IDENTITY_DEMOTED, IDENTITY_DISPUTED})

IDENTITY_RELEASED = "released"
"""``_identity.state`` 的取值之一: 身份未定 (held) 的站后来被判为同一部 (大模型确认, 或用户在待审上确认): 站点数据照常当证据用,
标记只留作记录 (``build_file_witness`` 据此不再把它们 held)."""


def is_identity_marked(snapshot: object) -> bool:
    """快照带有效的 ``_identity`` 标记 (被站级身份核对排除, 或身份未定而不供值). ``released`` 的只是记录, 不算."""
    if not isinstance(snapshot, Mapping) or IDENTITY_MARK not in snapshot:
        return False
    mark = snapshot[IDENTITY_MARK]
    return not (isinstance(mark, Mapping) and mark.get("state") in _RECORD_STATES)


def needs_refetch_mark(snapshot: object) -> bool:
    """快照带 ``demoted`` / ``disputed`` 记录: 数据照常当证据, 但缓存模式不复用它 (``released`` 的才复用)."""
    mark = snapshot.get(IDENTITY_MARK) if isinstance(snapshot, Mapping) else None
    return isinstance(mark, Mapping) and mark.get("state") in (IDENTITY_DEMOTED, IDENTITY_DISPUTED)


REJUDGEABLE_REASONS = frozenset({"", "rescue_unsure", "rescue_no_reference"})
"""兜底结果被丢弃但没有冲突维度的理由 (没有理由 = 旧标记, 见 ``engine._mark_details``): 一致维度不足, 不是「另一部片」的证据."""


def is_rescue_rejudgeable(snapshot: object) -> bool:
    """快照是被排除的兜底结果、且排除只因「一致维度不足 / 没有参照」(没有冲突站、没有冲突维度): 比对不出冲突, 只是证据不够.

    只读快照的重新合并 (``ScrapePart.metadata`` / 只补抓别的站) 遇到它时拿库里的数据按现行规则重新判一遍, 而不是整个丢掉;
    旧标记没有 ``reason`` 字段 (N 个快照就是这样), 同样按这类处理.
    (fork) 离线重判另外把没有 ``reason`` 的旧标记全部重判一次, 带冲突的也算 (``identity.is_legacy_mark``).
    """
    mark = snapshot.get(IDENTITY_MARK) if isinstance(snapshot, Mapping) else None
    return (
        isinstance(mark, Mapping)
        and mark.get("state") == "excluded"
        and not mark.get("conflicts_with")
        and not mark.get("dimensions")
        and str(mark.get("reason") or "") in REJUDGEABLE_REASONS
        and not mark.get("basis")
    )


NFO_RELEASE_REASON_PREFIX = "旧 NFO 导入的身份判定"
"""(fork) 旧版本把旧 NFO 导入时的判定记成放行 (``released``). 旧 NFO 不是依据 (用户定), 这样的记录作废: 不当放行, 重算时按现在的证据重判."""


def _is_release_mark(mark: object) -> bool:
    return (
        isinstance(mark, Mapping)
        and mark.get("state") == IDENTITY_RELEASED
        and not str(mark.get("reason") or "").startswith(NFO_RELEASE_REASON_PREFIX)
    )


def is_identity_released(snapshot: object) -> bool:
    return isinstance(snapshot, Mapping) and _is_release_mark(snapshot.get(IDENTITY_MARK))


def released_dims(snapshot: object) -> dict[str, Any] | None:
    """``released`` 标记里记的比对维度 (放行时这个站的日期、片长、演员、标题); 没有或不是 released 为 None."""
    mark = snapshot.get(IDENTITY_MARK) if isinstance(snapshot, Mapping) else None
    if isinstance(mark, Mapping) and _is_release_mark(mark) and isinstance(mark.get("dims"), Mapping):
        return dict(mark["dims"])
    return None


def release_identity_marks(
    raw: Mapping[str, Any], sites: Collection[str], at: str, reason: str, *, include_excluded: bool = False
) -> dict[str, Any]:
    """``raw`` 里 ``sites`` (站名, 不含语言后缀) 的快照 (带 held 标记或没标记的) 改记 ``released``, 并记下该站当前内容的指纹; 返回新的 ``raw``.

    默认不动被排除 (``excluded``) 的快照; ``include_excluded`` 时一并放行 (用户选「是网上那部」: 被文件证据排除的站也算支持方).
    """
    targets = {
        key
        for key, snap in raw.items()
        if isinstance(snap, Mapping)
        and key.split(":", 1)[0] in sites
        and (
            include_excluded
            or not (isinstance(snap.get(IDENTITY_MARK), Mapping) and snap[IDENTITY_MARK].get("state") == "excluded")
        )
    }
    items: list[tuple[str, MediaMetadata | None]] = []
    for key in sorted(targets):
        try:
            items.append((key, MediaMetadata.model_validate(raw[key])))
        except ValueError:
            continue
    from .identity import site_dims  # 延后导入: identity 顶层引用本模块的 NARROWED_REASON, 这里顶层导入会循环

    prints = site_dims(items)
    out: dict[str, Any] = {}
    for key, snap in raw.items():
        if key in targets:
            detail: dict[str, Any] = {"reason": reason}
            dims = prints.get(key.split(":", 1)[0])
            if dims is not None:
                detail["dims"] = dims
            out[key] = {**snap, IDENTITY_MARK: identity_mark(IDENTITY_RELEASED, at, detail)}
        else:
            out[key] = snap
    return out


def clear_released_marks(
    raw: Mapping[str, Any], only: Collection[str] | None = None
) -> tuple[dict[str, Any], list[str]]:
    """撤销放行: 去掉 ``released`` 标记 (快照数据不动, 下次刮削重新核对); 返回新的 ``raw`` 与被撤销的快照键.

    ``only`` 给出时只撤销这些快照键 (用户的这一次点击放行的站), 别的原因留下的 ``released`` 不动."""
    out: dict[str, Any] = {}
    cleared: list[str] = []
    for key, snap in raw.items():
        if is_identity_released(snap) and (only is None or key in only):
            out[key] = {k: v for k, v in snap.items() if k != IDENTITY_MARK}
            cleared.append(key)
        else:
            out[key] = snap
    return out, sorted(cleared)


def identity_mark(state: str, at: str, details: Mapping[str, Any] | None = None) -> dict[str, Any]:
    """``_identity`` 标记的内容; ``state`` 是 ``excluded`` / ``held``, ``details`` 一般是 ``SiteExclusion.to_dict()`` 的摘要."""
    return {"state": state, "at": at, **(dict(details) if details else {})}


def current_sources(raw: Mapping[str, Any] | None) -> dict[str, Any]:
    """``raw`` 去掉带 ``_stale`` 与 ``_identity`` 的快照: 读库证据一律用它."""
    return {key: snap for key, snap in (raw or {}).items() if not is_stale(snap) and not is_identity_marked(snap)}


def vote_sources(raw: Mapping[str, Any] | None) -> dict[str, Any]:
    """``raw`` 去掉带 ``_stale`` 的快照, 但保留带 ``_identity`` 的 (被排除 / 定不下的站): 窄化重聚合按全部站点投票.

    被身份核对排除的站正是「与旧 NFO 不一致」的那一票; 只数留下来的站会把窄化的前提 (几个站与旧 NFO 一致、另有不一致的站) 数歪.
    """
    return {key: snap for key, snap in (raw or {}).items() if not is_stale(snap)}


def stale_marks(
    failed_sites: Iterable[str],
    outcomes: Sequence[SiteOutcomeRecord],
    *,
    skipped_by_prefix: Collection[str] = (),
    clue_mismatch: Collection[str] = (),
    undecided: Collection[str] = (),
    fallback_sites: Collection[str] = (),
    at: datetime | None = None,
) -> dict[str, dict[str, Any]]:
    """站名 (去掉语言后缀) -> 旧数据标记. 同一站有多个理由时: 线索对不上 > 同号分不清 > 失败原因 > 前缀跳过; 一个站有多个节点失败取先到的."""
    stamp = (at or datetime.now(UTC)).isoformat()
    by_key = {row.site: row for row in outcomes if row.outcome is SiteOutcomeKind.FAILED}
    marks: dict[str, dict[str, Any]] = {}
    for key in skipped_by_prefix:
        marks.setdefault(key.split(":", 1)[0], {"at": stamp, "reason": REASON_SKIPPED_BY_PREFIX})
    for key in [*failed_sites, *fallback_sites]:
        site = key.split(":", 1)[0]
        row = by_key.get(key)
        # tried_at: 这次真的发出了请求 (冷却期从它算起); 只在发出请求时写, 复用旧快照时 ``_refreshed`` 只动 ``at``.
        mark: dict[str, Any] = {
            "at": stamp,
            "tried_at": stamp,
            "reason": str(row.reason) if row and row.reason else "unknown",
        }
        if row is not None and row.detail == BROWSER_PAUSED_DETAIL:
            # (fork, Q229) 浏览器被失败暂停 = 没发请求: 不写 tried_at, 缓存模式不会因它冷却 24 小时 (没有 tried_at 视为冷却已过)
            del mark["tried_at"]
        if row is not None and row.http_status is not None:
            mark["http_status"] = row.http_status
        if row is not None and row.detail:
            mark["detail"] = row.detail[:300]
        if marks.get(site, {}).get("reason") in (None, REASON_SKIPPED_BY_PREFIX):
            marks[site] = mark
    for key in undecided:
        marks[key.split(":", 1)[0]] = {"at": stamp, "tried_at": stamp, "reason": REASON_AMBIGUOUS}
    for key in clue_mismatch:
        marks[key.split(":", 1)[0]] = {"at": stamp, "tried_at": stamp, "reason": REASON_CLUE_MISMATCH}
    return marks


def stale_sites(raw: Mapping[str, Any] | None, stamp: str) -> list[str]:
    """``raw`` 里 ``_stale.at`` 等于 ``stamp`` 的快照键 (本次任务沿用旧快照的站, 含失败与没查的)."""
    out: list[str] = []
    for key, snap in (raw or {}).items():
        mark = snap.get(STALE_MARK) if isinstance(snap, Mapping) else None
        if isinstance(mark, Mapping) and mark.get("at") == stamp:
            out.append(key)
    return out


@dataclass(frozen=True)
class StalePlan:
    """保存 ``raw`` 时怎样处理库里有、而本次没带来新快照的站."""

    at: str
    """这次任务的时间 (ISO); 写进 ``_stale.at``, ``stale_sites`` 凭它认出本次沿用的快照."""
    marks: Mapping[str, Mapping[str, Any]] = field(default_factory=dict)
    """站名 -> 明确的旧数据标记 (失败原因 / 前缀跳过 / 线索对不上)."""
    default_reason: str = REASON_NOT_FETCHED
    """没有明确标记的站的原因 (同号多条目分不清时为 ``ambiguous``)."""
    routed_sites: Collection[str] | None = None
    """本次路由里的站名; 给出时, 不在其中的站原因记 ``not_in_route``."""
    untouched_sites: Collection[str] = ()
    """本次是缓存命中的节点键: 库里的快照整份保留 (含内部键), 不打标记 (本来就带 ``_stale`` 的只更新 ``at``)."""
    retained_sites: Collection[str] = ()
    """本次重新请求失败、聚合退回使用旧快照的节点键: 库里的旧快照内容与内部键整份保留, ``_stale`` 换成本次的 ``marks``."""
    frozen_sites: Collection[str] = ()
    """这次没发请求的站名 (只补抓别的站 / 登录熔断跳过 / 兜底没触发): 库里这些站的快照整份原样保留, 不打标记、不改 ``_stale``.
    (fork, Q329) 例外: 原因是 ``not_fetched`` 的标记撤掉 — 没发请求不说明快照旧了, 这种标记是以前把没请求的站当成没取到时打的."""
    exempt_sites: Collection[str] = ()
    """没有明确标记时不打默认标记的站名 (如 ``local_nfo``: 不带文件的刮削没去读 NFO, 它的快照保持原样)."""
    rejudged_sites: Collection[str] = ()
    """(fork) 离线重判去掉旧 ``_identity`` 标记重新核对过的节点键 (``AggregateResult.rejudged_keys``): 这次判为可用 (副本没带标记) 就去掉旧标记."""


def _pinned_or(snap: Mapping[str, Any], explicit: Mapping[str, Any], plan: StalePlan) -> dict[str, Any]:
    """新标记; 旧快照是 ambiguous / clue_mismatch 时保留原因, 本次的失败另记在 ``last_failure`` (这类快照不是这部片, 失败原因不能顶掉它)."""
    old = snap.get(STALE_MARK)
    if (
        isinstance(old, Mapping)
        and old.get("reason") in PINNED_REASONS
        and explicit.get("reason") not in PINNED_REASONS
    ):
        return {**old, "at": plan.at, "last_failure": dict(explicit)}
    return dict(explicit)


def _refreshed(snap: Mapping[str, Any], plan: StalePlan) -> dict[str, Any]:
    """已带 ``_stale`` 的快照本次仍没取到: 保留原因, ``at`` 更新为本次."""
    old = snap.get(STALE_MARK)
    return {**snap, STALE_MARK: {**(old if isinstance(old, Mapping) else {}), "at": plan.at}}


def merge_raw_keep_stale(kept: Mapping[str, Any], incoming: Mapping[str, Any], plan: StalePlan) -> dict[str, Any]:
    """本次真正取到的站整份取代旧快照; 其余旧快照保留并带 ``_stale`` (本次的 ``at``):

    - 缓存命中 (``untouched_sites``): 以旧快照为底, 本次聚合产出的副本逐键叠上去 (``{**旧, **新}``): 旧快照的内容与 ``_`` 开头的内部键
      (``_stale`` / ``_restored_from`` / ``_rescue`` / ``_identity``) 保留 — 副本经 ``model_dump`` 抹掉了它们, 不能整份覆盖; 本次对快照的有意修改
      (如演员的 ``identity_unchecked``、本次新打的 ``_rescue``) 仍生效. 选这个办法而不是「只保留内部键」, 因为字段的归一化与有意修改
      都出在副本的同名键上, 叠加既不丢旧内容也不吞本次修改; 本来就带 ``_stale`` 的只更新 ``at``;
    - 离线重判过的 (``rejudged_sites``): 身份标记以本次判定为准, 副本没带标记就去掉旧的;
    - 退回旧快照 (``retained_sites``): 同样叠加, ``_stale`` 换成本次的明确标记;
    - 其余没取到的: 有明确标记用明确标记, 否则 (``exempt_sites`` 除外) 补默认原因; 已带标记的只更新 ``at``.
    """
    frozen = set(plan.frozen_sites)
    frozen_keys = {key for key in kept if key.split(":", 1)[0] in frozen}
    untouched = set(plan.untouched_sites) | frozen_keys
    retained = set(plan.retained_sites)
    exempt = set(plan.exempt_sites)
    rejudged = set(plan.rejudged_sites)
    merged: dict[str, Any] = {}
    for key, snap in kept.items():
        site = key.split(":", 1)[0]
        if key in incoming and key not in untouched and key not in retained:
            continue  # 被本次新快照取代 (下面 update)
        if not isinstance(snap, Mapping):
            merged[key] = snap
            continue
        explicit = plan.marks.get(site)
        if key in untouched:
            base = {**snap, **(incoming.get(key) or {})}
            if key in rejudged and key in incoming and IDENTITY_MARK not in incoming[key]:
                # (fork) 离线重判判为可用、聚合用了它: 不能留着旧的排除 / 搁置标记, 否则字段取自「被排除的站」, 来源追溯自相矛盾.
                # 没重判的 (存疑快照照常当证据用) 副本同样不带标记, 旧标记得原样留着.
                base.pop(IDENTITY_MARK, None)
            if key in frozen_keys:
                # 没发请求: 本次身份核对叠上来的内容 (``_identity`` / ``_rescue`` 等) 照常生效, 但 ``_stale`` 连原因与时间都不动.
                if STALE_MARK in snap and stale_reason(snap) != REASON_NOT_FETCHED:  # (fork, Q329)
                    base[STALE_MARK] = snap[STALE_MARK]
                else:
                    base.pop(STALE_MARK, None)
                merged[key] = base
            else:
                merged[key] = _refreshed(base, plan) if STALE_MARK in snap else base
        elif key in retained:
            base = {**snap, **(incoming.get(key) or {})}
            merged[key] = {**base, STALE_MARK: dict(explicit or {"at": plan.at, "reason": "unknown"})}
        elif explicit is not None:
            merged[key] = {**snap, STALE_MARK: _pinned_or(snap, explicit, plan)}
        elif site in exempt and STALE_MARK not in snap:
            merged[key] = snap
        elif STALE_MARK in snap:
            merged[key] = _refreshed(snap, plan)
        else:
            reason = (
                REASON_NOT_IN_ROUTE
                if plan.routed_sites is not None and site not in plan.routed_sites
                else plan.default_reason
            )
            merged[key] = {**snap, STALE_MARK: {"at": plan.at, "reason": reason}}
    merged.update({key: snap for key, snap in incoming.items() if key not in kept or key not in (untouched | retained)})
    return merged

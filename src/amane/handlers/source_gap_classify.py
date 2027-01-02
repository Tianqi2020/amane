"""(fork) 一部片的每个资料项是不是「暂时找不到 (无源)」的判定 (纯函数, 不读库; 业务见 ``handlers/source_gaps.py``).

简介例外: 取自旧 NFO 的 (``plot_from_nfo``) 在这里仍按缺判 (完整度照旧算「有」), 好让能给简介的站照常补问.
每个候选站对这一项的结果从库里现有记录现算 (``raw`` 快照、来源库的答复 / 出错记录、``online_checks``、``rescue_failures``);
图片与预告另看地址自己的下载记录. 汇总顺序 (先中先停): 有 → 暂时失败 → 还没问完 → 暂时找不到 (问全了 / 没问全).
不问任何站.
"""

from __future__ import annotations

from dataclasses import dataclass, field
from datetime import UTC, datetime
from typing import TYPE_CHECKING, Any

from ..aggregate.reconcile import base_site
from ..aggregate.stale import STALE_MARK, current_sources
from ..crawlers.site_roles import RESCUE_SOURCE_IDS
from ..db.completeness import (
    IMAGE_ITEMS,
    INTERNAL_URL_PREFIX,
    CompletenessState,
    archive_key_of,
    evaluate,
    image_urls,
    raw_keys,
    snapshot_items,
    snapshots_lack,
)
from ..db.repos.rescue_failures import NO_REQUEST_REASONS
from ..enums import CompletenessItem, MetadataField, SiteName
from ..media.archive_still import archive_key
from ..media.trailer_fallback import ARCHIVE_FALLBACK, archive_originals
from ..parsing import ContentType
from ..rescue_permanent import is_permanent_row
from ..sources.answered import SiteAnswer, invalid_before
from .online_check import ITEM_FIELDS, OPTIONAL_ITEMS, accepted_sites, sites_for

if TYPE_CHECKING:
    from collections.abc import Collection, Iterable, Mapping

    from ..config.manager import HotSettings
    from ..db.models import Metadata
    from ..db.online_check_models import OnlineCheck
    from ..db.rescue_failure_models import RescueFailure

ALWAYS_MANAGED: tuple[CompletenessItem, ...] = (
    CompletenessItem.THUMB,
    CompletenessItem.POSTER,
    CompletenessItem.EXTRAFANART,
    CompletenessItem.TRAILER,
)
"""管的项 = 这四个图片 / 预告项, 加设置里的必需项 (用户 2026-12-27 定)."""

RESOURCE_FALLBACKS: dict[CompletenessItem, tuple[tuple[str, str], ...]] = {
    CompletenessItem.EXTRAFANART: (("wayback_stills", "1"),),
    CompletenessItem.TRAILER: ((ARCHIVE_FALLBACK, "1"),),
}
"""按「取文件步骤」接的资源兜底 ``(名字, 版本)``: 现在只有剧照的网页存档副本; 以后接预告兜底在这里加一条 (或版本加一),
只有那一项「暂时找不到」的片会再试一次."""
RESOURCE_PREFIX = "res:"

PRESENT = "present"
FAILED = "failed"
"""暂时失败 (请求出错 / 限速 / 没发出请求), 现有机制到时候自动重试."""
PENDING = "pending"
"""还没问完 (有地址没下过, 或还有站没问且补问会去问)."""
UNADOPTED = "unadopted"
"""有站给过值但库里没采用, 不归「找不到」."""
NOSOURCE = "nosource"
PARTIAL = "partial"

SITE_FAILED = frozenset({"failed", "not_sent", "url_failed"})
_NO_SUCH_FILM = frozenset({"not_found", "no_usable_metadata"})
"""站点记成失败、其实是答复了「没有这部片」的原因. ``crawler_unavailable`` (站没配好, 如没配过盾服务) 不在里面: 请求没发出去, 归暂时失败."""
_OK_OUTCOMES = frozenset({"ok", "redownloaded", "content_unchanged", "restored"})
_REJECTED = frozenset({"placeholder_rejected", "suspect_rejected", "not_image", "size_mismatch", "archive_missing"})
_GONE_STATUSES = frozenset({404, 410})


def managed_items(required: Collection[CompletenessItem]) -> list[CompletenessItem]:
    return list(dict.fromkeys((*ALWAYS_MANAGED, *required)))


@dataclass(frozen=True)
class UrlResult:
    url: str
    state: str
    """``ok`` 下到了 / ``dead`` 不能用 / ``transient`` 一时失败 / ``untried`` 没下过."""
    label: str
    """``gone`` 404/410 或下架 / ``placeholder`` / ``rejected`` / ``archive_missing`` / ``error`` / ``ok`` / ``untried``."""
    site: str | None = None
    method: str | None = None
    http_status: int | None = None
    at: datetime | None = None


@dataclass(frozen=True)
class SiteResult:
    site: str
    outcome: str
    """``has_value`` / ``url_dead`` / ``url_failed`` / ``url_untried`` / ``empty_page`` / ``not_found`` / ``mismatch`` /
    ``permanent`` / ``failed`` / ``not_sent`` / ``not_asked``."""
    at: datetime | None = None
    reason: str | None = None


@dataclass
class ItemGap:
    item: CompletenessItem
    state: str
    kind: str | None = None
    """``no_url`` / ``dead_urls``."""
    sites: list[SiteResult] = field(default_factory=list)
    urls: list[UrlResult] = field(default_factory=list)
    resources: list[tuple[str, str]] = field(default_factory=list)
    """``(资源兜底名, ok / dead / transient / unasked)``."""
    considered: list[list[str]] = field(default_factory=list)
    nfo_fallback: bool = False
    """这一项现在的值取自旧 NFO (``plot_from_nfo``): 补问不会问它 (完整度是「有」), 没问过的站只能由再试排."""

    @property
    def unasked(self) -> list[str]:
        return [s.site for s in self.sites if s.outcome == "not_asked"] + [
            f"{RESOURCE_PREFIX}{name}" for name, status in self.resources if status == "unasked"
        ]


@dataclass
class FilmFacts:
    """判定一部片要的记录."""

    meta: Metadata
    answers: Mapping[str, SiteAnswer] = field(default_factory=dict)
    fetches: Mapping[str, list[dict[str, Any]]] = field(default_factory=dict)
    usable: Collection[str] = ()
    placeholders: Collection[str] = ()
    check: OnlineCheck | None = None
    rescue: Mapping[str, RescueFailure] = field(default_factory=dict)
    mgs_archive: bool = False
    """这部片现在是否满足引擎请 ``wayback_mgstage`` 的条件 (``rescue.runtime_unmatched``); 不满足时引擎一定跳过它, 不列为候选."""


def _when(value: str | None) -> datetime | None:
    if not value:
        return None
    moment = datetime.fromisoformat(value)
    return moment if moment.tzinfo else moment.replace(tzinfo=UTC)


def _row_result(url: str, row: Mapping[str, Any]) -> UrlResult:
    outcome = row["outcome"]
    status = row.get("http_status")
    detail = row.get("detail") or {}
    method = row.get("method") or "GET"
    common = {"site": row.get("site_key"), "method": method, "http_status": status, "at": _when(row.get("fetched_at"))}
    gone = status in _GONE_STATUSES or detail.get("check") == "source_gone"
    if outcome == "placeholder_rejected":
        return UrlResult(url, "dead", "placeholder", **common)
    if outcome == "archive_missing":
        return UrlResult(url, "dead", "archive_missing", **common)
    if outcome in _REJECTED:
        return UrlResult(url, "dead", "rejected", **common)
    if outcome == "source_gone" or (method != "GET" and outcome == "size_missing" and gone):
        return UrlResult(url, "dead", "gone", **common)
    if method == "GET":
        if outcome in _OK_OUTCOMES:
            return UrlResult(url, "ok", "ok", **common)
        if gone:
            return UrlResult(url, "dead", "gone", **common)
        return UrlResult(url, "transient", "error", **common)
    return UrlResult(url, "untried", "untried", **common)


def url_result(url: str, rows: Iterable[Mapping[str, Any]], *, placeholder: bool = False) -> UrlResult:
    """这个地址现在的结果: 以整份下载 (GET) 为准, 之后的核对 (HEAD / 读文件头) 说不能用时认核对."""
    results = sorted((_row_result(url, r) for r in rows), key=lambda r: r.at or datetime.min.replace(tzinfo=UTC))
    get = next((r for r in reversed(results) if r.method == "GET"), None)
    latest_dead = next((r for r in reversed(results) if r.state == "dead"), None)
    if placeholder:
        base = get or (results[-1] if results else None)
        site, at = (base.site, base.at) if base else (None, None)
        return UrlResult(url, "dead", "placeholder", site=site, method="GET", at=at)
    if latest_dead is not None and (get is None or (latest_dead.at and get.at and latest_dead.at >= get.at)):
        return latest_dead
    if get is None:
        return UrlResult(url, "untried", "untried")
    if get.state == "ok":
        # 下到过但现在资源表里没有可用的行 (文件被删过等): 当没下过, 不当「不能用」
        return UrlResult(url, "untried", "untried", site=get.site, method="GET", at=get.at)
    return get


def _merged_answer(answers: Mapping[str, SiteAnswer], site: str) -> SiteAnswer:
    out = SiteAnswer()

    def later(a: datetime | None, b: datetime | None) -> datetime | None:
        return b if a is None or (b is not None and b > a) else a

    for key, found in answers.items():
        if base_site(key) != site:
            continue
        out.snapshot_at = later(out.snapshot_at, found.snapshot_at)
        out.miss_at = later(out.miss_at, found.miss_at)
        out.no_at = later(out.no_at, found.no_at)
        if found.error_at is not None and (out.error_at is None or found.error_at > out.error_at):
            out.error_at, out.error_reason = found.error_at, found.error_reason
    return out


def _open_failure(facts: FilmFacts, site: str) -> SiteResult | None:
    """(fork, Q333) 这个站对这部片还没结的失败; 没有为 ``None``. 固定失败另按 ``permanent`` 报."""
    row = facts.rescue.get(site)
    if row is None or row.resolved_at is not None or is_permanent_row(row.status):
        return None
    outcome = "not_sent" if row.reason in NO_REQUEST_REASONS else "failed"
    return SiteResult(site, outcome, row.last_failed_at, row.reason)


def _site_result(facts: FilmFacts, site: str, item: CompletenessItem, urls: Mapping[str, UrlResult]) -> SiteResult:
    meta = facts.meta
    answer = _merged_answer(facts.answers, site)
    floor = invalid_before(site)
    no_at = answer.no_at if answer.no_at is not None and answer.no_at >= floor else None
    answered_at = max((t for t in (answer.snapshot_at, no_at) if t is not None), default=None)
    failed = (
        answer.error_at is not None
        and answer.error_reason not in _NO_SUCH_FILM
        and (answered_at is None or answer.error_at > answered_at)
    )
    snaps = [s for key, s in current_sources(meta.raw or {}).items() if base_site(key) == site and isinstance(s, dict)]
    if snaps:
        given = [s for s in snaps if item in snapshot_items(s)]
        if given:
            if item not in IMAGE_ITEMS:
                return SiteResult(site, "has_value", answered_at)
            mine = [urls[u] for s in given for key in raw_keys(item) for u in _urls_in(s.get(key)) if u in urls]
            if any(r.state == "transient" for r in mine):
                return SiteResult(site, "url_failed", answered_at)
            if mine and all(r.state == "dead" for r in mine):
                return SiteResult(site, "url_dead", answered_at)
            return SiteResult(site, "url_untried", answered_at)
        if failed:
            return SiteResult(site, "failed", answer.error_at, answer.error_reason)
        return _open_failure(facts, site) or SiteResult(site, "empty_page", answered_at)
    row = facts.rescue.get(site)
    if row is not None and is_permanent_row(row.status):
        return SiteResult(site, "permanent", row.last_failed_at, row.reason)
    if failed:
        return SiteResult(site, "failed", answer.error_at, answer.error_reason)
    # (fork, Q333) 有没结的失败时下面的「查无 / 认错 / 空页」都不能算数
    if (unresolved := _open_failure(facts, site)) is not None:
        return unresolved
    if answer.miss_at is not None and answer.miss_at >= floor:
        return SiteResult(site, "not_found", answer.miss_at)
    if no_at is not None:
        return SiteResult(site, "mismatch", no_at)
    stored = [s for key, s in (meta.raw or {}).items() if base_site(key) == site and isinstance(s, dict)]
    if stored or answer.snapshot_at is not None:
        stale = next((s.get(STALE_MARK) for s in stored if isinstance(s.get(STALE_MARK), dict)), None)
        if stale is not None and stale.get("reason") in ("clue_mismatch", "ambiguous"):
            return SiteResult(site, "mismatch", answer.snapshot_at, stale.get("reason"))
        return SiteResult(site, "empty_page", answer.snapshot_at)
    check = facts.check
    if check is not None and site in check.sites:
        stamp = check.checked_at or check.queued_at
        if stamp is None or (stamp if stamp.tzinfo else stamp.replace(tzinfo=UTC)) >= floor:
            return SiteResult(site, "empty_page", stamp)
    return SiteResult(site, "not_asked")


def _urls_in(value: Any) -> list[str]:
    if isinstance(value, dict):
        return [u for group in value.values() if isinstance(group, list) for u in group if isinstance(u, str)]
    return [u for u in value or () if isinstance(u, str)] if isinstance(value, list) else []


def wanted_urls(meta: Metadata, items: Collection[CompletenessItem]) -> set[str]:
    """判这些图片项要查下载记录的地址: 条目的地址、快照给过的地址, 剧照再加存档副本的键."""
    out: set[str] = set()
    for item in items:
        if item not in IMAGE_ITEMS:
            continue
        out.update(image_urls(meta, item))
        for snap in current_sources(meta.raw or {}).values():
            if isinstance(snap, dict):
                for key in raw_keys(item):
                    out.update(_urls_in(snap.get(key)))
    if CompletenessItem.EXTRAFANART in items:
        out.update(k for u in list(out) if (k := archive_key_of(u)) is not None)
    if CompletenessItem.TRAILER in items:
        out.update(archive_key(u) for u in archive_originals(image_urls(meta, CompletenessItem.TRAILER)))
    return {u for u in out if not u.startswith(INTERNAL_URL_PREFIX)}


def _resource_status(facts: FilmFacts, name: str, urls: list[str]) -> str | None:
    """资源兜底对这部片现在的结果; 用不上 (没有它认得的地址) 返回 ``None``. 不认识的兜底名当没问过."""
    if name == ARCHIVE_FALLBACK:
        keys = [archive_key(u) for u in archive_originals(urls)]
    elif name == "wayback_stills":
        keys = [k for u in urls if (k := archive_key_of(u)) is not None]
    else:
        return "unasked"
    if not keys:
        return None
    results = [url_result(k, facts.fetches.get(k, ()), placeholder=k in facts.placeholders) for k in keys]
    if any(r.state == "ok" or r.url in facts.usable for r in results):
        return "ok"
    if any(r.state == "transient" for r in results):
        return "transient"
    if any(r.state == "untried" for r in results):
        return "unasked"
    return "dead"


def site_version(site: str, now: datetime) -> str:
    """这个站的解析 / 检索版本 (``ANSWERS_INVALID_BEFORE`` 登记且已生效的时间); 没登记为空."""
    moment = invalid_before(site)
    return moment.isoformat() if datetime.min.replace(tzinfo=UTC) < moment <= now else ""


def plot_from_nfo(meta: Metadata) -> bool:
    """简介取自旧 NFO: 网上一个值都没给时的兜底, 网上一给值就换 (清单 A-16 / A-17), 所以网上的仍当缺."""
    return str((meta.field_sources or {}).get(str(MetadataField.PLOT), "")).startswith(str(SiteName.LOCAL_NFO))


def _given_online(meta: Metadata, item: CompletenessItem) -> bool:
    return any(
        base_site(key) != str(SiteName.LOCAL_NFO) and isinstance(snap, dict) and item in snapshot_items(snap)
        for key, snap in current_sources(meta.raw or {}).items()
    )


def classify(
    facts: FilmFacts,
    hot: HotSettings,
    *,
    downloaded: Collection[CompletenessItem],
    backfill: bool,
    now: datetime,
    items: Collection[CompletenessItem] | None = None,
) -> dict[CompletenessItem, ItemGap]:
    """``items`` 默认是管的项 (``managed_items``); 锁定的字段不判."""
    meta = facts.meta
    required = set(hot.completeness.required)
    states = evaluate(meta, downloaded=downloaded, usable=facts.usable)
    out: dict[CompletenessItem, ItemGap] = {}
    for item in items if items is not None else managed_items(hot.completeness.required):
        if item not in ITEM_FIELDS or ITEM_FIELDS[item] in meta.locked_fields:
            continue
        present = states[item] is CompletenessState.PRESENT
        nfo_fallback = present and item is CompletenessItem.PLOT and plot_from_nfo(meta)
        if present and not nfo_fallback:
            out[item] = ItemGap(item, PRESENT)
            continue
        own = (
            [u for u in image_urls(meta, item) if not u.startswith(INTERNAL_URL_PREFIX)] if item in IMAGE_ITEMS else []
        )
        urls = {
            u: url_result(u, facts.fetches.get(u, ()), placeholder=u in facts.placeholders)
            for u in wanted_urls(meta, [item])
        }
        # (fork, Q625) 爬虫不收这个番号的站点名问也不发请求, 不算「能给这一项的站」 (与 ``plan_online_checks`` 同一判断)
        routed = sites_for(hot, ContentType(meta.content_type), [item], meta.number)
        candidates = sorted(accepted_sites(hot, meta, routed))
        if not facts.mgs_archive:
            candidates = [site for site in candidates if site != SiteName.WAYBACK_MGSTAGE]
        # 给过地址的站即使现在不算候选也列出 (兜底站给的预告等)
        givers = sorted(
            {
                base_site(key)
                for key, snap in current_sources(meta.raw or {}).items()
                if isinstance(snap, dict) and item in snapshot_items(snap)
            }
            - set(candidates)
        )
        gap = ItemGap(item, NOSOURCE, nfo_fallback=nfo_fallback)
        gap.urls = [urls[u] for u in own]
        gap.sites = [_site_result(facts, site, item, urls) for site in (*candidates, *givers)]
        for name, _version in RESOURCE_FALLBACKS.get(item, ()):
            status = _resource_status(facts, name, own)
            if status is not None:
                gap.resources.append((name, status))
        gap.considered = [[site, site_version(site, now)] for site in candidates]
        gap.considered += [
            [f"{RESOURCE_PREFIX}{name}", version]
            for name, version in RESOURCE_FALLBACKS.get(item, ())
            if any(n == name for n, _s in gap.resources)
        ]
        out[item] = gap
        if own:
            gap.kind = "dead_urls"
            if any(r.state == "transient" for r in gap.urls):
                gap.state = FAILED
                continue
            if any(r.state in ("untried", "ok") for r in gap.urls):
                gap.state = PENDING
                continue
        elif (_given_online(meta, item)) if nfo_fallback else not snapshots_lack(meta.raw, item):
            gap.state = UNADOPTED if current_sources(meta.raw or {}) else PENDING
            continue
        else:
            gap.kind = "no_url"
        if any(s.outcome in SITE_FAILED for s in gap.sites) or any(st == "transient" for _n, st in gap.resources):
            gap.state = FAILED
        elif gap.unasked:
            asking = item in required or (backfill and item in OPTIONAL_ITEMS)
            unasked_sites = any(s.outcome == "not_asked" for s in gap.sites)
            # 旧 NFO 兜底的项补问不会问 (完整度是「有」), 不能记成「还没问完」
            pending = gap.kind == "no_url" and unasked_sites and asking and not nfo_fallback
            gap.state = PENDING if pending else PARTIAL
        else:
            gap.state = NOSOURCE
    return out


def role_of(hot: HotSettings, content_type: ContentType, site: str) -> str:
    """``archive`` 网页存档 / ``on_demand`` 按需 / ``main`` 主路由 / ``rescue`` 兜底 / ``other`` 不在路由里."""
    scraping = hot.scraping
    if site.startswith("wayback"):
        return "archive"
    if any(str(s) == site and cfg.on_demand for s, cfg in scraping.site_config.items()):
        return "on_demand"
    if site not in RESCUE_SOURCE_IDS and any(str(s) == site for s in scraping.content_routes.get(content_type, ())):
        return "main"
    if any(str(s) == site for s in scraping.rescue_routes.get(content_type, ())) or site in RESCUE_SOURCE_IDS:
        return "rescue"
    return "other"

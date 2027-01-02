"""(fork) 下架片剧照兜底: 剧照下载全部落空后的「只补剧照」回合 (问题台账 Q46).

下架片的剧照地址聚合后「不为空」(全是 DMM 地址, 下架后 302 到占位图 / 404), 按字段为空触发的第三段 (``engine._guarded_rescue``)
不会跑. 刮削下载完图片后, 若剧照一张都没下到且试过的地址全部判「已下架 / 占位 / 不可用」(``media.stills_round.ExtrafanartReport.all_gone``,
含存档兜底), 刮削处理器 (``handlers/scrape_stills``) 调这里的 ``rescue_stills`` 再找一轮剧照, 找到就重下.

规则 (都沿用第三段现有的口径, 不另立一套):

* **来源**: 先是用户这一类型的 ``rescue_routes`` 里的真兜底来源, 按路由顺序: ``rescue_fields`` 允许补剧照的站 (调用方已减去字段黑名单与锁定字段),
  以及 ``STILLS_ONLY_SOURCES`` (avbase: 常规第三段只补演员, 剧照只在本回合用; 字段黑名单里剧照列了它就不用); 再接上 ``rescue_fields`` 允许补剧照的
  按需站 (javdb: 剧照存在自己的图床上, 不随 DMM 下架). 剧照全部失效等同第三段的「缺剧照」触发, 按需站本来就该在这时请求, 排在最后是让免费的兜底站先试. 失效的地址里有 DMM 主机的图时, 剧照只有 DMM 地址的兜底站
  (``DMM_STILLS_SOURCES``: 网页存档里的 DMM 旧页、javtrailers) 不请求 —— 它们给的还是同一批已失效的 DMM 图 (DMM 图的存档副本由
  ``media/archive_still`` 处理).
* **主路由里的官网场景图** (``SCENE_IMAGE_SOURCES``, D): aurora 的场景图在快照的独立字段 ``scene_images`` 里 (不进聚合, 不改主路由的剧照顺序),
  本回合最先试 (不发请求; 它是主路由的站, 已过站级身份核对, 快照带 ``_identity`` 标记的不用).
* **请求**: 经 ``engine._fetch_one`` (限速、主机门、熔断 / 账号停用 / 预算、缓存快照复用、第一层观测都与第三段相同), 每站时限
  ``engine.RESCUE_TIMEOUT`` 秒 (不含在共享门前排队的时间). 这次刮削第三段已请求过的站不再请求: 通过了身份核对的直接用它的快照,
  被丢弃 / 没查到 / 出错的不再试. 限定范围的刮削 (只补抓某个站 / 只重做图片) 里不许请求的站 (``stored_only``) 只读库里的快照
  (``stored_rescue_data``): 以前补到的图照常能再用, 不发请求, 没过核对也不改标记、不记报告.
* **身份核对**: ``rescue.judge_rescue``, 参照是聚合结束时第三段用的那组 (``engine._rescue_references``, 由 ``capture_stills_context`` 在
  ``aggregate`` 返回前存进 ``AggregateResult.stills_context``). 没过的站快照打 ``_identity`` (excluded) 进 ``identity_raw``、记 ``excluded_sources``.
* **只补不覆盖**: 已试过 (失效) 的地址不再用; 失效地址里有 DMM 图时 DMM 主机的候选也不用; 剧照字段里已有的站键不动, 新站键接在最后
  (``extrafanart_urls`` 按站分组, 之后整理时 ``acquire_extrafanart`` 仍按顺序先试前面的站, 轮到新站时命中缓存). 逐站下载、首张下不到就弃该站
  (``media.stills_round.acquire_probe_first``), 第一个下到的站胜出, 后面的站不再请求.
* **留痕**: 请求过且取回了数据的兜底站快照照第三段口径进 ``raw`` 并打 ``_rescue`` 标记; 每站结果进 ``rescue_report`` (触发原因
  ``STILLS_GONE_TRIGGER``), 胜出的站记 ``accepted`` (``fields = ["extrafanart"]``) 并进 ``rescue_accepted``. 剧照不是「补上的空字段」,
  所以不记 ``field_sources`` / ``rescue_fields`` (同 ``engine._append_rescue_stills``); 第二层剧照的来源按站键分组记 (``lineage``).
"""

from __future__ import annotations

import asyncio
import dataclasses
from collections.abc import Awaitable, Callable, Collection, Mapping, Sequence
from dataclasses import dataclass, field
from datetime import UTC, datetime
from typing import TYPE_CHECKING, Any, Protocol
from urllib.parse import urlsplit

import structlog

from .. import task_issues  # (fork)
from ..crawlers.models import FilmActor, MediaMetadata, SearchQuery
from ..crawlers.queue_clock import QueueClock, bind_queue_clock
from ..enums import MetadataField, SiteName
from ..net.errors import BROWSER_PAUSED_DETAIL, FailureReason
from .engine import (
    RESCUE_TIMEOUT,
    CrawlerLike,
    ExecutionState,
    FetchGraph,
    FetchNode,
    _comparable,
    _fetch_one,
    _gate_abort_reason,
    _gender_sources,
    _mark_details,
    _rescue_references,
)
from .identity import SiteView
from .models import AggregatedMetadata, AggregateResult, FetchAttempt, SiteObservation
from .rescue import (
    RESCUE_MARK,
    RESOLVED_VIEW,
    RescueSiteReport,
    RescueStatus,
    is_rescue_snapshot,
    judge_rescue,
    known_male_keys,
    resolved_view,
)
from .stale import IDENTITY_MARK, identity_mark, is_identity_marked, retry_decision

if TYPE_CHECKING:
    from pathlib import Path

logger = structlog.get_logger()

STILLS_GONE_TRIGGER = "extrafanart_gone"
"""``rescue_report[].triggers`` 里本回合的触发原因: 剧照地址全部失效 (已下架 / 占位 / 不可用)."""
STILLS_ONLY_SOURCES: frozenset[str] = frozenset({str(SiteName.AVBASE)})
"""常规第三段不补剧照 (``rescue_fields`` 没有剧照)、只在本回合提供剧照的兜底来源. avbase 的核对过品番的非 DMM 剧照 (duga 等) 在快照独立字段 ``verified_stills``."""
DMM_STILLS_SOURCES: frozenset[str] = frozenset({str(SiteName.WAYBACK_DMM), str(SiteName.JAVTRAILERS)})
"""剧照只有 DMM 地址的兜底来源 (2026-12-15 审计: javtrailers gallery 全是 pics.dmm.co.jp, 存档里的 DMM 旧页给的也是 DMM 原址)."""
SCENE_IMAGE_SOURCES: tuple[str, ...] = (str(SiteName.AURORA),)
"""快照独立字段 ``scene_images`` 里有官网场景图的主路由站; 本回合最先试, 不发请求."""
_EXTRAFANART = str(MetadataField.EXTRAFANART)
_DMM_HOSTS = ("dmm.co.jp", "dmm.com")


def is_dmm_url(url: str) -> bool:
    host = (urlsplit(url).hostname or "").lower()
    return any(host == h or host.endswith(f".{h}") for h in _DMM_HOSTS)


@dataclass(frozen=True)
class StillsContext:
    """聚合结束时第三段的身份核对参照 (见 ``engine._rescue_references``) 与借性别用的名单, 供本回合沿用."""

    references: tuple[SiteView, ...]
    male_groups: tuple[tuple[FilmActor, ...], ...] = ()

    def known_male(self, data: MediaMetadata) -> frozenset[str]:
        return known_male_keys(*self.male_groups, data.actors)


_RESOLVED_FIELDS: dict[str, tuple[str, ...]] = {
    "title": ("title",),
    "release": ("release", "release_physical", "release_digital"),
    "runtime": ("runtime",),
    "actors": ("actors",),
}


def _without_rescue_fields(
    result: AggregatedMetadata, rescue_fields: Mapping[str, Sequence[str]]
) -> AggregatedMetadata:
    """复制聚合结果, 清掉兜底站补上的那几项 (只管 ``resolved_view`` 用到的标题 / 日期 / 时长 / 演员)."""
    updates: dict[str, Any] = {}
    for name, attrs in _RESOLVED_FIELDS.items():
        if rescue_fields.get(name):
            for attr in attrs:
                updates[attr] = [] if attr == "actors" else None
    return dataclasses.replace(result, **updates) if updates else result


def capture_stills_context(graph: FetchGraph, state: ExecutionState) -> StillsContext | None:
    """``aggregate`` 返回前调用 (引擎里带 ``# (fork)`` 的接入点); 任何异常都只记日志返回 ``None`` (本回合因此跳过), 不影响聚合."""
    try:
        refs = tuple(_rescue_references(graph, state))
        if any(view.site == RESOLVED_VIEW for view in refs):
            # 主群没有任何站视图时, 引擎用已定值合成参照; 此刻已是第三段采用之后, 合成值里含兜底站补的字段 (演员也未剔除), 回合里的站
            # 就拿别的兜底站的值当参照核对自己. 换成「去掉兜底站补的字段」的合成视图, 与第三段当时用的参照一致.
            refs = (
                *resolved_view(_without_rescue_fields(state.result, state.rescue_field_sources)),
                *(view for view in refs if view.site != RESOLVED_VIEW),
            )
        groups = (
            tuple(state.result.actors),
            *(tuple(m.actors) for m in _gender_sources(state).values() if m is not None),
        )
        return StillsContext(refs, groups)
    except Exception as exc:
        task_issues.warn("剧照兜底", state.number, exc)
        logger.exception("stills rescue context capture failed", number=state.number)
        return None


def round_sources(
    rescue_sites: Sequence[str],
    rescue_fields: Mapping[str, Collection[MetadataField]],
    *,
    rescue_ids: Collection[str],
    on_demand: Collection[str] = (),
    blacklist: Mapping[Any, Collection[Any]] | None = None,
    dmm_gone: bool = False,
) -> tuple[list[str], dict[str, str]]:
    """本回合可以请求的站与不请求的站及原因: 真兜底站按 ``rescue_sites`` 的顺序在前, 能补剧照的按需站在后."""
    banned = {str(s) for name, sites in (blacklist or {}).items() if str(name) == _EXTRAFANART for s in sites}
    picked: list[str] = []
    late: list[str] = []
    skipped: dict[str, str] = {}
    for site in dict.fromkeys(str(s) for s in rescue_sites):
        allowed = MetadataField.EXTRAFANART in rescue_fields.get(site, ())
        if site in on_demand:
            if allowed:
                late.append(site)
            continue
        if site not in rescue_ids:
            continue  # 主路由的站不在本回合
        if not allowed and not (site in STILLS_ONLY_SOURCES and site not in banned):
            continue  # 不提供剧照的兜底站, 不进报告
        if dmm_gone and site in DMM_STILLS_SOURCES:
            skipped[site] = "dmm_stills_only"
            continue
        picked.append(site)
    return [*picked, *late], skipped


def scene_sources(blacklist: Mapping[Any, Collection[Any]] | None = None) -> list[str]:
    """本回合可以取场景图的主路由站 (字段黑名单里剧照列了的除外)."""
    banned = {str(s) for name, sites in (blacklist or {}).items() if str(name) == _EXTRAFANART for s in sites}
    return [site for site in SCENE_IMAGE_SOURCES if site not in banned]


class RoundTrail(Protocol):
    """回合里真请求到的观测与尝试 (之后另写一次第一层); 剧照与封面两种回合的结果都带这两项."""

    observations: list[SiteObservation]
    attempts: list[FetchAttempt]


@dataclass
class StillsRound:
    """本回合的结果: 胜出的站键与下到的文件、各站报告、要写进第一层的观测与尝试."""

    winner: str | None = None
    paths: list[Path] = field(default_factory=list)
    reports: list[RescueSiteReport] = field(default_factory=list)
    observations: list[SiteObservation] = field(default_factory=list)
    attempts: list[FetchAttempt] = field(default_factory=list)


type Download = Callable[[str, list[str]], Awaitable[list["Path"]]]


async def rescue_stills(
    query: SearchQuery,
    crawlers: Mapping[str, CrawlerLike],
    result: AggregateResult,
    *,
    sites: Sequence[str],
    scenes: Sequence[str] = (),
    skipped: Mapping[str, str] | None = None,
    snapshots: Mapping[str, dict] | None = None,
    attempted: Collection[str] = (),
    download: Download,
    stored_only: Collection[str] = (),
) -> StillsRound:
    """找一轮剧照并下载 (见模块说明); 直接改 ``result`` (剧照、raw、兜底报告), 返回本回合的结果. 下载经 ``download(站键, 地址)``."""
    out = StillsRound()
    tried = set(attempted)
    dmm_gone = any(is_dmm_url(u) for u in tried)

    def usable(urls: Sequence[str]) -> list[str]:
        return [u for u in dict.fromkeys(urls) if u not in tried and not (dmm_gone and is_dmm_url(u))]

    # 主路由里的官网场景图: 不发请求, 最先试.
    for site in scenes:
        snap = result.raw.get(site)
        if not isinstance(snap, Mapping) or is_identity_marked(snap) or site in result.metadata.extrafanart_urls:
            continue
        urls = usable([u for u in snap.get("scene_images") or [] if isinstance(u, str)])
        if not urls:
            continue
        paths = await download(site, urls)
        tried.update(urls)
        if paths:
            result.metadata.extrafanart_urls[site] = urls
            out.winner, out.paths = site, paths
            logger.info("extrafanart restored from scene images", number=query.number, site=site, count=len(paths))
            return out

    for site, why in (skipped or {}).items():
        out.reports.append(_report(site, site, RescueStatus.SKIPPED, why, triggered=False))
    ctx: StillsContext | None = result.stills_context
    if sites and (ctx is None or not _comparable(ctx.references)):
        for site in sites:
            out.reports.append(_report(site, site, RescueStatus.SKIPPED, "no_reference", triggered=False))
        _merge_reports(result, out.reports)
        logger.info("stills rescue skipped: no comparable reference", number=query.number, sites=list(sites))
        return out
    earlier = {str(r.get("key")): r for r in result.rescue_report if isinstance(r, Mapping)}
    for site in sites:
        node = FetchNode(site=site, lang=None)
        key = node.cache_key
        crawler = crawlers.get(site)
        if crawler is None or key in result.metadata.extrafanart_urls:
            continue  # 没建出来的站 / 已有这个站的剧照 (失效的那批里就有它)
        accepts = getattr(crawler, "accepts", None)
        if callable(accepts) and not accepts(query):
            if site not in stored_only:
                out.reports.append(_report(site, key, RescueStatus.SKIPPED, "number_routing", triggered=False))
            continue
        prior = earlier.get(key)
        prior_status = str(prior.get("status")) if prior is not None else None
        data: MediaMetadata | None
        if prior_status in (RescueStatus.ACCEPTED, RescueStatus.UNUSED) and isinstance(result.raw.get(key), Mapping):
            data = _from_snapshot(result.raw[key])  # 第三段刚取回且已过身份核对: 不重复请求
            if data is None:
                continue
        elif site in stored_only:
            assert ctx is not None  # 上面没有可比参照时已整体跳过
            data = stored_rescue_data(key, snapshots, ctx)
            if data is None:
                continue
        elif prior_status not in (None, RescueStatus.SKIPPED):
            continue  # 这次刮削里已被丢弃 / 没查到 / 出错 / 超时: 不再试
        else:
            report, data = await _fetch(node, query, crawlers, snapshots or {}, out, result)
            if data is None:
                out.reports.append(report)
                continue
            assert ctx is not None  # 上面没有可比参照时已整体跳过
            verdict = judge_rescue(site, data, ctx.references, ctx.known_male(data))
            if not verdict.accepted:
                exclusion = verdict.to_exclusion()
                exclusion.cache_keys.append(key)
                result.excluded_sources.append(exclusion.to_dict())
                result.metadata.withdraw_refs(key)  # (fork, Q316) 聚合时照记过的链接一并撤掉
                result.identity_raw[key] = {
                    **data.model_dump(),
                    IDENTITY_MARK: identity_mark("excluded", datetime.now(UTC).isoformat(), _mark_details(exclusion)),
                }
                out.reports.append(_report(site, key, RescueStatus.DISCARDED, str(verdict.reason)))
                logger.warning(
                    "stills rescue result discarded", site=site, number=query.number, reason=str(verdict.reason)
                )
                continue
            result.raw[key] = {**data.model_dump(), RESCUE_MARK: True}
            report.status = RescueStatus.UNUSED
            out.reports.append(report)
        urls = usable(_site_stills(site, data))
        if not urls:
            continue
        paths = await download(key, urls)
        tried.update(urls)
        if not paths:
            continue
        result.metadata.extrafanart_urls[key] = urls
        keep_stored_snapshot(result, key, snapshots)
        if data.source_url:
            result.metadata.source_urls.setdefault(key, data.source_url)
        if key not in result.rescue_accepted:
            result.rescue_accepted.append(key)
        won = next((r for r in out.reports if r.key == key), None)
        if won is None:  # 沿用第三段的结果: 在它原来的报告上记
            won = _report(site, key, RescueStatus.ACCEPTED, None)
            won.fields = list(dict.fromkeys([*(prior or {}).get("fields", []), _EXTRAFANART]))
            out.reports.append(won)
        else:
            won.status, won.fields = RescueStatus.ACCEPTED, [_EXTRAFANART]
        out.winner, out.paths = key, paths
        logger.info("extrafanart restored from rescue source", number=query.number, site=key, count=len(paths))
        break
    _merge_reports(result, out.reports)
    return out


def round_added_keys(urls_by_site: Mapping[str, Sequence[str]], raw: Mapping[str, Any]) -> list[str]:
    """(fork) 剧照字段里「兜底来源 / 回合新加」的站键 (按字段顺序): 兜底站 (快照带 ``_rescue`` 或站名在内置兜底集合里), 以及地址恰好等于快照
    ``scene_images`` 的主路由站 (aurora 场景图, 回合才接进剧照字段). 整理时源目录有旧剧照就不用这些站的图 (见 ``handlers/file``)."""
    out: list[str] = []
    for key, urls in urls_by_site.items():
        snap = raw.get(key)
        snap = snap if isinstance(snap, Mapping) else {}
        if is_rescue_snapshot(key, snap) or (
            urls and list(snap.get("scene_images") or []) == list(urls) and not snap.get("extrafanart")
        ):
            out.append(key)
    return out


def _site_stills(site: str, data: MediaMetadata) -> list[str]:
    """本站在回合里可用的剧照: 只补剧照的站 (avbase) 只取快照独立字段 ``verified_stills`` (商品编号核对过的非 DMM 剧照); 它的 ``extrafanart``
    是上游语义 (可含挂错商品的图), 旧快照也只有它, 一律不用. 其余站取 ``extrafanart``."""
    return data.verified_stills if site in STILLS_ONLY_SOURCES else data.extrafanart


def _report(
    site: str,
    key: str,
    status: RescueStatus,
    reason: str | None,
    *,
    triggered: bool = True,
    trigger: str = STILLS_GONE_TRIGGER,
) -> RescueSiteReport:
    report = RescueSiteReport(site, key, status, reason)
    if triggered:
        report.triggers = [trigger]
    return report


def _merge_reports(result: AggregateResult, reports: Sequence[RescueSiteReport]) -> None:
    """本回合的站报告并进 ``rescue_report``: 同一站键的旧报告 (第三段没请求它 / 它的结果没用上) 换成本回合的, 其余追加."""
    index = {str(r.get("key")): i for i, r in enumerate(result.rescue_report) if isinstance(r, Mapping)}
    for report in reports:
        entry = report.to_dict()
        if (i := index.get(report.key)) is not None:
            old = result.rescue_report[i]
            entry["triggers"] = list(dict.fromkeys([*(old.get("triggers") or []), *entry["triggers"]]))
            if old.get("queue_seconds") and not entry.get("queue_seconds"):
                entry["queue_seconds"] = old["queue_seconds"]
            result.rescue_report[i] = entry
        else:
            index[report.key] = len(result.rescue_report)
            result.rescue_report.append(entry)


def stored_rescue_data(key: str, snapshots: Mapping[str, dict] | None, ctx: StillsContext) -> MediaMetadata | None:
    """不许请求的兜底站 (``stored_only``) 库里的快照: 没被判成别的片 / 身份未定 (``retry_decision`` 不是 skip / refetch)、按这次的参照
    仍过身份核对才用. 只读不写: 没过核对的不打标记、不记排除 (这次没向它请求, 不是它这次的答复)."""
    snap = (snapshots or {}).get(key)
    if not isinstance(snap, Mapping) or retry_decision(snap) in ("skip", "refetch"):
        return None
    data = _from_snapshot(snap)
    if data is None:
        return None
    site = key.split(":", 1)[0]
    if not judge_rescue(site, data, ctx.references, ctx.known_male(data)).accepted:
        logger.info("stored rescue snapshot not used: identity check failed", site=key)
        return None
    return data


def keep_stored_snapshot(result: AggregateResult, key: str, snapshots: Mapping[str, dict] | None) -> None:
    """胜出的站这次没请求 (只读库里的快照) 时, 把那份快照带 ``_rescue`` 放进 ``raw``: 图出自它, 来源要留在库里."""
    snap = (snapshots or {}).get(key)
    if key not in result.raw and isinstance(snap, Mapping):
        result.raw[key] = {**snap, RESCUE_MARK: True}


def _from_snapshot(snap: Mapping[str, Any]) -> MediaMetadata | None:
    try:
        return MediaMetadata(**{k: v for k, v in snap.items() if not str(k).startswith("_")})
    except TypeError, ValueError:
        return None


async def _fetch(
    node: FetchNode,
    query: SearchQuery,
    crawlers: Mapping[str, CrawlerLike],
    snapshots: Mapping[str, dict],
    out: RoundTrail,
    result: AggregateResult,
    trigger: str = STILLS_GONE_TRIGGER,
) -> tuple[RescueSiteReport, MediaMetadata | None]:
    """请求一个兜底站 (``engine._fetch_one``, 与第三段同口径), 限时 ``RESCUE_TIMEOUT`` 秒 (不含共享门前排队); 返回报告与数据.
    ``trigger`` 是报告里的触发原因 (封面回合 ``cover_rescue`` 也用它)."""
    site, key = node.site, node.cache_key
    failures: dict[str, FailureReason] = {}
    circuit: set[str] = set()
    skip_reasons: dict[str, str] = {}
    clock = QueueClock()
    with bind_queue_clock(clock):
        task = asyncio.create_task(
            _fetch_one(
                node,
                query,
                crawlers,
                snapshots,
                None,
                failures=failures,
                circuit=circuit,
                skip_reasons=skip_reasons,
                live=True,
                observations=out.observations,
                attempts=out.attempts,
            )
        )
    loop = asyncio.get_running_loop()
    started = loop.time()
    try:
        while not task.done():
            now = loop.time()
            deadline = started + RESCUE_TIMEOUT + clock.waited(now)
            if deadline <= now:
                task.cancel()
                break
            wait = max(deadline - now, 1.0) if clock.queueing else deadline - now
            await asyncio.wait({task}, timeout=wait)
    finally:
        if not task.done():
            task.cancel()
        await asyncio.gather(task, return_exceptions=True)
    queued = round(clock.waited(), 1) or None
    if task.cancelled():
        report = _report(site, key, RescueStatus.TIMEOUT, "fetch_timeout", trigger=trigger)
        report.queue_seconds = queued
        return report, None
    if key in circuit:
        result.sites_queried.append(key)
        return _report(site, key, RescueStatus.SKIPPED, skip_reasons.get(site), trigger=trigger), None
    result.sites_queried.append(key)
    if key not in result.rescue_sources:
        result.rescue_sources.append(key)
    error = task.exception()
    data = None if error is not None else task.result()[1]
    if error is not None:
        logger.warning("stills rescue source raised", site=site, number=query.number, error=repr(error))
    if data is not None:
        report = _report(site, key, RescueStatus.UNUSED, None, trigger=trigger)
        report.queue_seconds = queued
        return report, data
    missing = failures.get(key) is FailureReason.NOT_FOUND
    if not missing:
        result.failed_sites.append(key)
    gate = _gate_abort_reason(clock, failures.get(key))
    if gate == "queue_timeout":
        report = _report(site, key, RescueStatus.TIMEOUT, "queue_timeout", trigger=trigger)
    elif gate in ("cooldown", BROWSER_PAUSED_DETAIL):
        report = _report(site, key, RescueStatus.FAILED, gate, trigger=trigger)
    else:
        report = _report(
            site,
            key,
            RescueStatus.NOT_FOUND if missing else RescueStatus.FAILED,
            None if missing else (str(failures[key]) if key in failures else None),
            trigger=trigger,
        )
    report.queue_seconds = queued
    return report, None

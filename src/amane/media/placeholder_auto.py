"""(fork) 占位图的自动校准与自动裁决 (第六批). 接入点: ``placeholder_scan.scan_stored_resources`` (``mark=True`` 时) 与启动后台任务.

三条规则, 都不进人工, 裁决写 ``"by": "auto:<规则名>"`` 与依据, 可按规则名撤销 (``PlaceholderLedger.revert_auto`` + ``revert_marks``):

1. ``calibrated`` 按数据校准图源: 同一主机、同一类别已存的图 >= ``CALIBRATION_MIN_COUNT`` 张, 且 1% 分位的大小 >= 类别下限的
   ``CALIBRATION_FACTOR`` 倍, 就算校准过 (写进清单的 ``calibrated_hosts``): 之后这里低于下限的小图和手测校准过的站一样直接拒绝.
   手测的 ``HostRule.size_calibrated`` 优先 (不重复登记).
2. ``same_as_other_site`` 小图先和同片别站的封面比: dHash 距离 < ``MISMATCH_DISTANCE`` 判正常图; 都不相近 (而且有可比的图, 且同类 (封面 / 海报) 里还有别的候选) 判占位;
   没有可比的图、或同类里没有别的候选时留着请用户裁决.
3. ``shared_url`` 同一网址被 >= 2 个番号当影片图 (海报 / 封面 / 剧照) 用: 判占位 (演员图不算).
"""

import asyncio
from collections import defaultdict
from collections.abc import Collection, Iterable, Mapping
from dataclasses import dataclass, field
from datetime import UTC, datetime
from typing import TYPE_CHECKING, Literal
from urllib.parse import urlsplit

import structlog

from .cover_hash import CoverFacts, distance, mismatch_distance, read_cover
from .placeholder_scan import RowInfo, ScanHit, ScanReport, Usage
from .placeholders import REASON_UNCALIBRATED, SizePolicy, calibration_key, size_calibrated
from .resource_store import META_PLACEHOLDER

if TYPE_CHECKING:
    from ..db.repository import Repository
    from .resource_store import ResourceStore

logger = structlog.get_logger()

CALIBRATION_MIN_COUNT = 100
CALIBRATION_FACTOR = 2.0
RULE_CALIBRATED = "calibrated"
RULE_SAME_AS_OTHER_SITE = "same_as_other_site"
RULE_SHARED_URL = "shared_url"
MOVIE_KINDS = frozenset({"cover", "poster", "fanart"})


def _host(url: str) -> str:
    return (urlsplit(url).hostname or "").lower()


def _percentile_1(sizes: list[int]) -> int:
    ordered = sorted(sizes)
    return ordered[int(0.01 * (len(ordered) - 1))]


def compute_calibration(
    rows: Iterable[RowInfo], usages: Mapping[str, list[Usage]], policy: SizePolicy, *, now: str | None = None
) -> dict[str, dict[str, object]]:
    """规则 1: ``主机|类别`` -> ``{n, p1, floor, at}``. 只数引用它的字段能定类别的图 (多个类别时取下限最大的那个), 已经手测校准的站不登记."""
    sizes: dict[str, list[int]] = defaultdict(list)
    for row in rows:
        if row.size is None or row.url.startswith("derived:"):
            continue
        used = [u for u in usages.get(row.url, []) if policy.min_bytes.get(u.kind, 0) > 0]
        if not used:
            continue
        kind = max(used, key=lambda u: policy.min_bytes[u.kind]).kind
        sizes[calibration_key(_host(row.url), kind)].append(row.size)
    stamp = now or datetime.now(UTC).isoformat()
    out: dict[str, dict[str, object]] = {}
    for key, values in sizes.items():
        host, kind = key.split("|", 1)
        floor = policy.min_bytes[kind]
        if len(values) < CALIBRATION_MIN_COUNT or size_calibrated(f"https://{host}/"):
            continue
        p1 = _percentile_1(values)
        if p1 >= floor * CALIBRATION_FACTOR:
            out[key] = {"n": len(values), "p1": p1, "floor": floor, "at": stamp}
    return out


def shared_url_hits(rows: Iterable[RowInfo], usages: Mapping[str, list[Usage]]) -> list[ScanHit]:
    """规则 3 (网址): 同一网址被 >= 2 个不同番号当影片图用. 演员图不算."""
    out: list[ScanHit] = []
    for row in rows:
        used = [u for u in usages.get(row.url, []) if u.kind in MOVIE_KINDS]
        owners = {u.number for u in used if u.number}
        if len(owners) >= 2:
            out.append(
                ScanHit(
                    row.url,
                    RULE_SHARED_URL,
                    used[0].kind,
                    row.size,
                    row.content_hash,
                    used,
                    by=f"auto:{RULE_SHARED_URL}",
                )
            )
    return out


@dataclass(frozen=True)
class AutoVerdict:
    rule: str
    sha256: str
    url: str
    verdict: Literal["placeholder", "normal"]
    basis: str


@dataclass
class AutoReport:
    calibrated: dict[str, dict[str, object]] = field(default_factory=dict)
    verdicts: list[AutoVerdict] = field(default_factory=list)


async def _facts(store: ResourceStore, url: str) -> CoverFacts | None:
    path = await store.resolve(url)
    if path is None or not path.is_file():
        return None
    return await asyncio.to_thread(read_cover, path)


async def judge_small_by_other_sites(
    store: ResourceStore, repo: Repository, usages: Mapping[str, list[Usage]]
) -> list[AutoVerdict]:
    """规则 2: 待审清单里的未校准小图 (封面 / 海报), 与同片别站的图比 dHash."""
    ledger = store.ledger
    out: list[AutoVerdict] = []
    for entry in (await asyncio.to_thread(ledger.snapshot))["suspects"].values():
        if not isinstance(entry, dict) or entry.get("reason") != REASON_UNCALIBRATED:
            continue
        url, sha = entry.get("url"), entry.get("sha256")
        if not isinstance(url, str) or not isinstance(sha, str) or entry.get("kind") not in ("cover", "poster"):
            continue
        if url not in usages:  # 没有影片引用: 不打开
            continue
        mine = await _facts(store, url)
        if mine is None:
            continue
        numbers = sorted({u.number for u in usages.get(url, []) if u.number})
        distances: list[int] = []
        alternatives = 0  # 同一类 (封面 / 海报) 里别的站的候选: 判占位后这一槽还有图可用
        for number in numbers:
            meta = await repo.get_metadata_by_number(number)
            if meta is None:
                continue
            for other in (*meta.thumb_urls, *meta.poster_urls):
                if other not in usages or other == url or _host(other) == _host(url):
                    continue
                theirs = await _facts(store, other)
                if theirs is not None:
                    distances.append(distance(mine, theirs))
                    if other in (meta.thumb_urls if entry.get("kind") == "cover" else meta.poster_urls):
                        alternatives += 1
        if not distances:
            continue  # 没有可比的图: 留着请用户裁决
        if min(distances) < mismatch_distance():
            out.append(
                AutoVerdict(
                    RULE_SAME_AS_OTHER_SITE, sha, url, "normal", f"dhash<{mismatch_distance()}:{min(distances)}"
                )
            )
        elif alternatives:  # 判占位要求同类里还有别的候选 (别站的另一张可用), 只有跨类可比的图时留给用户裁决
            out.append(
                AutoVerdict(
                    RULE_SAME_AS_OTHER_SITE, sha, url, "placeholder", f"dhash>={mismatch_distance()}:{min(distances)}"
                )
            )
    return out


async def auto_adjudicate(
    store: ResourceStore,
    repo: Repository,
    rows: list[RowInfo],
    usages: Mapping[str, list[Usage]],
    report: ScanReport,
    auto: AutoReport,
    *,
    policy: SizePolicy,
    apply: bool,
) -> None:
    """三条规则的总入口, 结果写进 ``auto``. ``apply`` 为真才写清单; 规则 3 的命中并进 ``report.placeholders`` (why = ``shared_url``)."""

    def judge() -> list[ScanHit]:
        auto.calibrated = compute_calibration(rows, usages, policy)
        known = {h.url for h in report.placeholders}
        return [hit for hit in shared_url_hits(rows, usages) if hit.url not in known]

    report.placeholders.extend(await asyncio.to_thread(judge))  # 几十万行, 放线程
    if apply:
        await asyncio.to_thread(store.ledger.set_calibrated_hosts, auto.calibrated)
        await _lift_shared_marks(store, repo, rows, usages, report)
    auto.verdicts = await judge_small_by_other_sites(store, repo, usages)
    if apply:
        for verdict in auto.verdicts:
            await asyncio.to_thread(
                store.ledger.confirm,
                verdict.sha256,
                verdict.verdict,
                url=verdict.url,
                by=f"auto:{verdict.rule}",
                basis=verdict.basis,
            )


async def _lift_shared_marks(
    store: ResourceStore, repo: Repository, rows: list[RowInfo], usages: Mapping[str, list[Usage]], report: ScanReport
) -> None:
    """``shared_url`` 打过标记、现在不再有两个番号用它的行: 撤掉标记 (只撤这条规则自己打的).

    打了标记之后那些片重刮会不再采用这张图, 只看现用字段会撤了又打; 所以快照里还列着它的番号也算.
    """
    still = {h.url for h in report.placeholders}
    lifted = 0
    marked = await asyncio.to_thread(lambda: [r for r in rows if r.mark_by == f"auto:{RULE_SHARED_URL}"])
    for row in marked:
        if row.url in still:
            continue
        numbers = {u.number for u in usages.get(row.url, []) if u.kind in MOVIE_KINDS and u.number}
        numbers |= await repo.numbers_with_snapshot_url(row.url)
        if len(numbers) < 2 and await store.patch_meta(row.url, remove=[META_PLACEHOLDER]):
            lifted += 1
    if lifted:
        logger.info("shared url placeholder marks lifted", count=lifted)


async def marked_urls(store: ResourceStore, rule: str, hashes: Collection[str] = ()) -> list[str]:
    """(fork) 带着这条规则 (或这些哈希) 的占位标记的资源网址."""
    tag = f"auto:{rule}"
    found: list[str] = []
    for row in await store.list_all():
        mark = (row.meta or {}).get(META_PLACEHOLDER)
        if isinstance(mark, dict) and (mark.get("by") == tag or mark.get("sha256") in hashes):
            found.append(row.url)
    return found


async def revert_marks(
    store: ResourceStore, rule: str, hashes: Collection[str] = (), only: Collection[str] | None = None
) -> int:
    """去掉资源行里 ``meta["placeholder"]`` 中 ``by == "auto:<规则>"`` 或哈希在 ``hashes`` (被撤销的自动裁决) 里的标记 (不动文件); 返回去掉的行数."""
    tag = f"auto:{rule}"
    count = 0
    unmarked: list[str] = []
    for row in await store.list_all():
        mark = (row.meta or {}).get(META_PLACEHOLDER)
        if (
            (only is None or row.url in only)
            and isinstance(mark, dict)
            and (mark.get("by") == tag or mark.get("sha256") in hashes)
            and await store.patch_meta(row.url, remove=[META_PLACEHOLDER])
        ):
            count += 1
            unmarked.append(row.url)
    if unmarked:
        logger.info("placeholder marks removed", rule=rule, count=count, urls=unmarked)
    return count


async def undo_targets(store: ResourceStore, rule: str) -> tuple[list[str], list[str]]:
    """(fork) 撤销这条规则会动的: (裁决表里的哈希, 要去标记的资源网址)."""
    hashes = store.ledger.auto_hashes(rule)
    return hashes, await marked_urls(store, rule, set(hashes))


async def undo_rule(
    store: ResourceStore, rule: str, only: tuple[list[str], list[str]] | None = None
) -> tuple[int, int]:
    """撤销一条自动规则: 清单里它的自动裁决移回待审 (``shared_url`` / ``calibrated`` 没有裁决条目), 资源行上它打的标记去掉.
    ``calibrated`` 还要清掉 ``calibrated_hosts``. 返回 ``(撤销的裁决数, 去掉标记的行数)``."""
    reverted = store.ledger.revert_auto(rule, None if only is None else set(only[0]))
    if rule == RULE_CALIBRATED:
        store.ledger.set_calibrated_hosts({})
    unmarked = await revert_marks(store, rule, set(reverted), None if only is None else set(only[1]))
    logger.info(
        "placeholder auto rule undone", rule=rule, reverted=len(reverted), sha256=reverted, unmarked_rows=unmarked
    )
    return len(reverted), unmarked

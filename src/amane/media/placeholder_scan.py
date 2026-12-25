"""一次性扫描: 按占位图表查已存的资源, 出清单 (网址 / 用到它的影片番号与字段 / 演员), 并可打标记.

- 内容哈希命中占位表 (内置已知占位图, 或用户确认过的哈希) 的行: 打 ``meta["placeholder"]`` (只追加: 不删行、不删文件).
  运行时的 ``resolve`` / ``acquire`` 不依赖这次扫描, 扫描是为了出清单、提前打标记.
- 同一内容哈希出现在不同番号名下的行 (``shared_hash``): 占位图的典型特征 (不同番号不会有同一张图), 作为待审线索列出. (fork) 演员头像不算一个使用者.
- 小于所属类别大小下限的图 (类别取自引用它的字段: 封面 / 海报 / 剧照 / 演员头像): 记进待审清单, 不当占位图处理.
  没有任何影片 / 演员引用的行类别未知, 不按大小判.
"""

import asyncio
import gc
from collections.abc import Awaitable, Callable, Collection, Generator, Iterable, Mapping
from contextlib import contextmanager
from dataclasses import dataclass, field
from datetime import UTC, datetime
from typing import TYPE_CHECKING, Any, cast

from .. import failures  # (fork)
from .placeholders import (
    REASON_UNCALIBRATED,
    SizePolicy,
    extrafanart_kind,
    is_no_image_name,
    is_placeholder_sha256,
    size_calibrated,
)
from .resource_store import META_PLACEHOLDER

if TYPE_CHECKING:
    from ..db.repository import Repository
    from .placeholders import PlaceholderLedger
    from .resource_store import ResourceStore

_BATCH = 2000
_FIELD_KIND = {"poster_urls": "poster", "thumb_urls": "cover", "extrafanart_urls": "fanart"}


@dataclass(frozen=True)
class RowInfo:
    url: str
    size: int | None
    content_hash: str | None
    mark_by: str | None = None  # (fork) 行上占位标记的 ``by`` (自动规则打的才有)


@dataclass(frozen=True)
class Usage:
    """一处引用: 影片 (番号 + 字段) 或演员 (名字)."""

    kind: str
    field: str
    number: str | None = None
    actor: str | None = None


@dataclass
class ScanHit:
    url: str
    why: str
    """``known_placeholder`` (哈希命中占位表) / ``min_bytes`` (小于所属类别的下限, 疑似) /
    ``shared_hash`` (同一哈希用在不同影片 / 演员名下, 线索)."""
    kind: str | None
    size: int | None
    sha256: str | None
    usages: list[Usage] = field(default_factory=list)
    marked: bool = False
    by: str | None = (
        None  # (fork) 自动规则命中 (``placeholder_auto``): 打标记时写进 ``meta["placeholder"]["by"]``, 供按规则撤销
    )


@dataclass
class ScanReport:
    scanned: int = 0
    placeholders: list[ScanHit] = field(default_factory=list)
    suspects: list[ScanHit] = field(default_factory=list)
    shared: list[ScanHit] = field(default_factory=list)
    """同一哈希出现在不同番号 / 演员名下的行 (已排除命中占位表与按大小疑似的)."""


def evaluate_rows(
    rows: Iterable[RowInfo],
    usages: Mapping[str, list[Usage]],
    *,
    policy: SizePolicy,
    confirmed_placeholder: frozenset[str] = frozenset(),
    confirmed_normal: frozenset[str] = frozenset(),
) -> ScanReport:
    """纯判定 (不读盘、不写库): 哪些行是已知占位图, 哪些按大小疑似."""
    report = ScanReport()
    rows_seen: list[RowInfo] = []
    flagged: set[str] = set()
    for row in rows:
        if row.url.startswith("derived:"):
            continue
        report.scanned += 1
        rows_seen.append(row)
        used = usages.get(row.url, [])
        if is_placeholder_sha256(row.content_hash, confirmed_placeholder) or is_no_image_name(
            row.url
        ):  # (fork) 「无图」名字的网址也打占位标记
            kind = used[0].kind if used else None
            report.placeholders.append(ScanHit(row.url, "known_placeholder", kind, row.size, row.content_hash, used))
            flagged.add(row.url)
            continue
        if row.size is None or (row.content_hash and row.content_hash in confirmed_normal):
            continue
        # 同一张图被不同字段引用时取最严的 (下限最大的) 类别判.
        small = [u for u in used if policy.min_bytes.get(u.kind, 0) > 0 and row.size < policy.min_bytes[u.kind]]
        if small:
            report.suspects.append(ScanHit(row.url, "min_bytes", small[0].kind, row.size, row.content_hash, used))
            flagged.add(row.url)
    report.shared = _shared_hash_hits(report, rows_seen, usages, flagged, confirmed_normal)
    return report


def _owners(used: list[Usage]) -> set[str]:
    """(fork) 有影片用到时只数番号 (同一张图既是某个演员的头像又是本片剧照是正常的); 纯头像才按演员名数."""
    return {u.number for u in used if u.number} or {u.actor for u in used if u.actor}


def _shared_hash_hits(
    report: ScanReport,
    rows: list[RowInfo],
    usages: Mapping[str, list[Usage]],
    flagged: set[str],
    confirmed_normal: frozenset[str],
) -> list[ScanHit]:
    """同一内容哈希落在 >= 2 个资源行、且用到这些行的番号有 >= 2 个不同的 (纯演员头像则演员有 >= 2 个): 占位图的典型特征, 列为线索.
    已命中占位表 / 已按大小疑似的行不重复列; 用户判过正常图的哈希不列."""
    by_hash: dict[str, list[RowInfo]] = {}
    for row in rows:
        if row.content_hash and row.content_hash not in confirmed_normal and row.url not in flagged:
            by_hash.setdefault(row.content_hash, []).append(row)
    out: list[ScanHit] = []
    for sha, group in by_hash.items():
        if len(group) < 2:
            continue
        owners = _owners([u for row in group for u in usages.get(row.url, [])])
        if len(owners) < 2:
            continue
        for row in group:
            used = usages.get(row.url, [])
            out.append(ScanHit(row.url, "shared_hash", used[0].kind if used else None, row.size, sha, used))
    return out


async def _all(page: Callable[[int, int], Awaitable[list[Any]]]) -> list[Any]:
    """(fork) 按 id 分批取完; 批与批之间让出事件循环."""
    out: list[Any] = []
    after = 0
    while batch := await page(after, _BATCH):
        out.extend(batch)
        after = batch[-1][0]
    return out


def _usages(films: list[Any], actors: list[Any]) -> dict[str, list[Usage]]:
    out: dict[str, list[Usage]] = {}
    for _, number, posters, thumbs, stills in films:
        fields = {"poster_urls": posters, "thumb_urls": thumbs, "extrafanart_urls": stills}
        for fname, kind in _FIELD_KIND.items():
            value = fields[fname]
            urls = [u for site in (value or {}).values() for u in site] if fname == "extrafanart_urls" else value or []
            for u in urls:
                out.setdefault(u, []).append(
                    Usage(extrafanart_kind(u) if kind == "fanart" else kind, fname, number=number)
                )
    for _, name, images in actors:
        for u in images or []:
            out.setdefault(u, []).append(Usage("actor", "image_urls", actor=name))
    return out


async def collect_usages(repo: Repository) -> dict[str, list[Usage]]:
    """网址 -> 引用它的影片 (番号, 字段) 与演员; 类别按字段定. (fork) 只取用得到的列, 组装放线程."""
    films = await _all(repo.image_url_rows)
    actors = await _all(repo.actor_image_rows)
    return await asyncio.to_thread(_usages, films, actors)


@contextmanager
def _gc_paused() -> Generator[None]:
    """(fork) 暂停循环垃圾回收: 扫描一次建几十万个对象, 期间触发的全量回收每次停住整个进程 (事件循环在内) 两百多毫秒.
    这些对象不成环, 靠引用计数就能释放."""
    enabled = gc.isenabled()
    gc.disable()
    try:
        yield
    finally:
        if enabled:
            gc.enable()


Augment = Callable[[list[RowInfo], dict[str, list[Usage]], ScanReport], Awaitable[None]]
"""(fork) 判完后、打标记前追加判定 (自动规则, 见 ``placeholder_auto``): 可往 ``report.placeholders`` 里加命中."""


async def scan_stored_resources(
    store: ResourceStore,
    repo: Repository,
    *,
    policy: SizePolicy,
    mark: bool = False,
    augment: Augment | None = None,
    skip: Collection[str] = (),
) -> ScanReport:
    """扫全部资源行. ``mark``: 命中占位表的行打 ``meta["placeholder"]``、大小疑似与同哈希线索记进待审清单; 默认 (假) 只出清单, 不写任何东西.

    (fork) 几十万行: 分批读, 判定放线程, 待审清单一次写完, 不长时间占住事件循环.
    """
    with _gc_paused():
        return await _scan(store, repo, policy=policy, mark=mark, augment=augment, skip=skip)


async def _scan(
    store: ResourceStore,
    repo: Repository,
    *,
    policy: SizePolicy,
    mark: bool,
    augment: Augment | None,
    skip: Collection[str],
) -> ScanReport:
    rows = await _all(store.scan_rows)
    usages = await collect_usages(repo)
    ledger = store.ledger

    def judge() -> tuple[list[RowInfo], dict[str, list[Usage]], ScanReport, set[str]]:
        # (fork) 暂停处理的片引用的图 (及由它裁出的派生图) 不判、不打标记、不打开
        kept = [r for r in rows if r[1] not in skip and r[6] not in skip] if skip else rows
        used = {url: found for url, found in usages.items() if url not in skip} if skip else usages
        infos = [RowInfo(url, size, sha, by) for _, url, size, sha, _, by, _ in kept]
        report = evaluate_rows(
            infos,
            used,
            policy=policy,
            confirmed_placeholder=ledger.confirmed_placeholder(),
            confirmed_normal=ledger.confirmed_normal(),
        )
        return infos, used, report, {r[1] for r in kept if r[4] is not None}

    infos, usages, report, already = await asyncio.to_thread(judge)
    if augment is not None:
        await augment(infos, usages, report)
    if mark:
        now = datetime.now(UTC).isoformat()
        for hit in report.placeholders:
            if hit.url in already:
                hit.marked = True  # 已标过, 不覆盖 detected_at
                continue
            hit.marked = await store.patch_meta(
                hit.url,
                set_={
                    META_PLACEHOLDER: {"sha256": hit.sha256, "detected_at": now, **({"by": hit.by} if hit.by else {})}
                },
            )
        await asyncio.to_thread(_record_suspects, ledger, [*report.suspects, *report.shared])
    return report


def _record_suspects(ledger: PlaceholderLedger, hits: list[ScanHit]) -> None:
    listed = [hit for hit in hits if hit.sha256 and hit.size is not None]
    entries = [
        # 未校准主机上的小图只请用户裁决 (照常采用), 与取图时一致.
        (
            hit.url,
            hit.kind,
            cast("int", hit.size),
            cast("str", hit.sha256),
            REASON_UNCALIBRATED if hit.why == "min_bytes" and not size_calibrated(hit.url) else hit.why,
        )
        for hit in listed
    ]
    try:
        ledger.add_suspects(entries)
    except OSError as exc:  # 清单写不进去 (见 ``LedgerUnwritable``): 不标记, 其余照常出清单
        failures.note("placeholder_ledger", "占位图待审清单写不进, 这次停止标记", exc, threshold=1)  # (fork)
        return
    for hit in listed:
        hit.marked = True

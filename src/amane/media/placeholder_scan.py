"""一次性扫描: 按占位图表查已存的资源, 出清单 (网址 / 用到它的影片番号与字段 / 演员), 并可打标记.

- 内容哈希命中占位表 (内置已知占位图, 或用户确认过的哈希) 的行: 打 ``meta["placeholder"]`` (只追加: 不删行、不删文件).
  运行时的 ``resolve`` / ``acquire`` 不依赖这次扫描, 扫描是为了出清单、提前打标记.
- 同一内容哈希出现在不同番号名下的行 (``shared_hash``): 占位图的典型特征 (不同番号不会有同一张图), 作为待审线索列出. (fork) 演员头像不算一个使用者.
- 小于所属类别大小下限的图 (类别取自引用它的字段: 封面 / 海报 / 剧照 / 演员头像): 记进待审清单, 不当占位图处理.
  没有任何影片 / 演员引用的行类别未知, 不按大小判.
"""

from collections.abc import Awaitable, Callable, Collection, Iterable, Mapping
from dataclasses import dataclass, field
from datetime import UTC, datetime
from typing import TYPE_CHECKING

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
    from ..db.models import Resource
    from .resource_store import ResourceStore

_PAGE = 500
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


def _info(row: Resource) -> RowInfo:
    mark = (row.meta or {}).get(META_PLACEHOLDER)
    return RowInfo(row.url, row.size, row.content_hash, mark.get("by") if isinstance(mark, dict) else None)


async def collect_usages(repo: Repository) -> dict[str, list[Usage]]:
    """网址 -> 引用它的影片 (番号, 字段) 与演员; 类别按字段定."""
    out: dict[str, list[Usage]] = {}
    offset = 0
    while True:
        batch, _total = await repo.list_metadata(offset=offset, limit=_PAGE)
        if not batch:
            break
        for meta in batch:
            for fname, kind in _FIELD_KIND.items():
                urls = (
                    [u for site in meta.extrafanart_urls.values() for u in site]
                    if fname == "extrafanart_urls"
                    else getattr(meta, fname)
                )
                for u in urls:
                    out.setdefault(u, []).append(
                        Usage(extrafanart_kind(u) if kind == "fanart" else kind, fname, number=meta.number)
                    )
        offset += len(batch)
        if len(batch) < _PAGE:
            break
    offset = 0
    while True:
        actors = await repo.list_actors(offset=offset, limit=_PAGE)
        if not actors:
            break
        for actor in actors:
            for u in actor.image_urls or []:
                out.setdefault(u, []).append(Usage("actor", "image_urls", actor=actor.name))
        offset += len(actors)
        if len(actors) < _PAGE:
            break
    return out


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
    """扫全部资源行. ``mark``: 命中占位表的行打 ``meta["placeholder"]``、大小疑似与同哈希线索记进待审清单; 默认 (假) 只出清单, 不写任何东西."""
    rows = await store.list_all()
    usages = await collect_usages(repo)
    if skip:  # (fork) 暂停处理的片引用的图 (及由它裁出的派生图) 不判、不打标记、不打开
        rows = [r for r in rows if r.url not in skip and (r.meta or {}).get("src") not in skip]
        usages = {url: used for url, used in usages.items() if url not in skip}
    ledger = store.ledger
    report = evaluate_rows(
        (_info(r) for r in rows),
        usages,
        policy=policy,
        confirmed_placeholder=ledger.confirmed_placeholder(),
        confirmed_normal=ledger.confirmed_normal(),
    )
    if augment is not None:
        await augment([_info(r) for r in rows], usages, report)
    if mark:
        now = datetime.now(UTC).isoformat()
        existing = {r.url: r for r in rows}
        for hit in report.placeholders:
            if isinstance((existing[hit.url].meta or {}).get(META_PLACEHOLDER), dict):
                hit.marked = True  # 已标过, 不覆盖 detected_at
                continue
            hit.marked = await store.patch_meta(
                hit.url,
                set_={
                    META_PLACEHOLDER: {"sha256": hit.sha256, "detected_at": now, **({"by": hit.by} if hit.by else {})}
                },
            )
        for hit in (*report.suspects, *report.shared):
            if hit.sha256 and hit.size is not None:
                try:
                    # 未校准主机上的小图只请用户裁决 (照常采用), 与取图时一致.
                    why = REASON_UNCALIBRATED if hit.why == "min_bytes" and not size_calibrated(hit.url) else hit.why
                    ledger.add_suspect(hit.url, hit.kind, hit.size, hit.sha256, why)
                except OSError as exc:
                    failures.note(
                        "placeholder_ledger", "占位图待审清单写不进, 这次停止标记", exc, threshold=1
                    )  # (fork)
                    break  # 清单写不进去 (见 ``LedgerUnwritable``): 不标记, 其余照常出清单
                hit.marked = True
    return report

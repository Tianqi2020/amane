"""一次性扫描: 按占位图表查已存的资源, 出清单 (网址 / 用到它的影片番号与字段 / 演员), 并可打标记.

- 内容哈希命中占位表 (内置已知占位图, 或用户确认过的哈希) 的行: 打 ``meta["placeholder"]`` (只追加: 不删行、不删文件).
  运行时的 ``resolve`` / ``acquire`` 不依赖这次扫描, 扫描是为了出清单、提前打标记.
- 小于所属类别大小下限的图 (类别取自引用它的字段: 封面 / 海报 / 剧照 / 演员头像): 记进待审清单, 不当占位图处理.
  没有任何影片 / 演员引用的行类别未知, 不按大小判.
"""

from collections.abc import Iterable, Mapping
from dataclasses import dataclass, field
from datetime import UTC, datetime
from typing import TYPE_CHECKING

from .placeholders import SizePolicy, extrafanart_kind, is_placeholder_sha256
from .resource_store import META_PLACEHOLDER

if TYPE_CHECKING:
    from ..db.repository import Repository
    from .resource_store import ResourceStore

_PAGE = 500
_FIELD_KIND = {"poster_urls": "poster", "thumb_urls": "cover", "extrafanart_urls": "fanart"}


@dataclass(frozen=True)
class RowInfo:
    url: str
    size: int | None
    content_hash: str | None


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
    """``known_placeholder`` (哈希命中占位表) / ``min_bytes`` (小于所属类别的下限, 疑似)."""
    kind: str | None
    size: int | None
    sha256: str | None
    usages: list[Usage] = field(default_factory=list)
    marked: bool = False


@dataclass
class ScanReport:
    scanned: int = 0
    placeholders: list[ScanHit] = field(default_factory=list)
    suspects: list[ScanHit] = field(default_factory=list)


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
    for row in rows:
        if row.url.startswith("derived:"):
            continue
        report.scanned += 1
        used = usages.get(row.url, [])
        if is_placeholder_sha256(row.content_hash, confirmed_placeholder):
            kind = used[0].kind if used else None
            report.placeholders.append(ScanHit(row.url, "known_placeholder", kind, row.size, row.content_hash, used))
            continue
        if row.size is None or (row.content_hash and row.content_hash in confirmed_normal):
            continue
        # 同一张图被不同字段引用时取最严的 (下限最大的) 类别判.
        small = [u for u in used if policy.min_bytes.get(u.kind, 0) > 0 and row.size < policy.min_bytes[u.kind]]
        if small:
            report.suspects.append(ScanHit(row.url, "min_bytes", small[0].kind, row.size, row.content_hash, used))
    return report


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


async def scan_stored_resources(
    store: ResourceStore, repo: Repository, *, policy: SizePolicy, mark: bool = True
) -> ScanReport:
    """扫全部资源行. ``mark``: 命中占位表的行打 ``meta["placeholder"]``、大小疑似的记进待审清单; 否则只出清单."""
    rows = await store.list_all()
    usages = await collect_usages(repo)
    ledger = store.ledger
    report = evaluate_rows(
        (RowInfo(r.url, r.size, r.content_hash) for r in rows),
        usages,
        policy=policy,
        confirmed_placeholder=ledger.confirmed_placeholder(),
        confirmed_normal=ledger.confirmed_normal(),
    )
    if mark:
        now = datetime.now(UTC).isoformat()
        existing = {r.url: r for r in rows}
        for hit in report.placeholders:
            if isinstance((existing[hit.url].meta or {}).get(META_PLACEHOLDER), dict):
                hit.marked = True  # 已标过, 不覆盖 detected_at
                continue
            hit.marked = await store.patch_meta(
                hit.url, set_={META_PLACEHOLDER: {"sha256": hit.sha256, "detected_at": now}}
            )
        for hit in report.suspects:
            if hit.sha256 and hit.size is not None:
                ledger.add_suspect(hit.url, hit.kind, hit.size, hit.sha256, hit.why)
                hit.marked = True
    return report

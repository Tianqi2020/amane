"""(fork) 海报体检: 找出该按新规则重取海报的影片 (``media/poster_pick.py``). 只读, 尺寸当场读资源文件, 不联网."""

from dataclasses import dataclass, field
from typing import TYPE_CHECKING

from .placeholders import is_placeholder_url
from .poster_pick import HIRES_HEIGHT, is_aws_ps
from .resource_store import RESOURCE_URL_PREFIX, unscaled_size

if TYPE_CHECKING:
    from ..db.models import Metadata
    from ..db.repository import Repository
    from .resource_store import ResourceStore

REASON_BELOW_MIN = "below_min"
REASON_HIRES = "hires_candidate"
REASON_PLACEHOLDER_URL = "placeholder_url"
_PAGE = 500


@dataclass
class AuditItem:
    metadata_id: int
    number: str
    variant: str
    height: int | None
    reasons: list[str] = field(default_factory=list)


@dataclass
class AuditReport:
    scanned: int = 0
    items: list[AuditItem] = field(default_factory=list)


async def _poster_height(store: ResourceStore, url: str) -> int | None:
    if not url.startswith(f"{RESOURCE_URL_PREFIX}/"):
        return None
    got = await store.get_by_url_hash(url.rsplit("/", 1)[-1])
    if got is None:
        return None
    record, path = got
    size = unscaled_size(record, path)
    return size[1] if size else None


async def _audit_one(store: ResourceStore, meta: Metadata, *, min_height: int, prefer_hires: bool) -> AuditItem | None:
    urls = meta.poster_urls
    reasons: list[str] = []
    height = await _poster_height(store, urls[0]) if urls else None
    if min_height > 0 and height is not None and height < min_height:
        reasons.append(REASON_BELOW_MIN)
    if prefer_hires and height is not None and height < HIRES_HEIGHT:
        # 候选里有没试过的 aws ps (没有资源行 = 没下载过)
        for url in urls[1:]:
            if is_aws_ps(url) and await store.get_by_url(url) is None:
                reasons.append(REASON_HIRES)
                break
    if any(is_placeholder_url(u) for u in (*urls, *meta.thumb_urls)):
        reasons.append(REASON_PLACEHOLDER_URL)
    if not reasons or meta.id is None:
        return None
    return AuditItem(meta.id, meta.number, meta.variant, height, reasons)


async def audit_posters(store: ResourceStore, repo: Repository, *, min_height: int, prefer_hires: bool) -> AuditReport:
    report = AuditReport()
    offset = 0
    while True:
        batch, _total = await repo.list_metadata(offset=offset, limit=_PAGE)
        if not batch:
            break
        for meta in batch:
            report.scanned += 1
            if (item := await _audit_one(store, meta, min_height=min_height, prefer_hires=prefer_hires)) is not None:
                report.items.append(item)
        offset += len(batch)
        if len(batch) < _PAGE:
            break
    return report

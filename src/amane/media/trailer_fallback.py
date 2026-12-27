"""(fork) 预告片备用来源 (用户 2026-12-27 05:12: 网页存档与 javdb 两个都加; 清单 A-12).

没有可用的预告地址时 (一个也下不到, 含地址还在但文件已 404) 依次试:

1. 各站给的地址 (javdb 的除外), 与原来一样;
2. DMM 同一部片的其它清晰度地址;
3. 网页存档里这些 DMM 地址的副本 (清晰度从高到低, 高的都没有才轮到低的);
4. javdb 给的地址 (R-29: javdb 排最后; 可能有水印).

存档副本照剧照存档兜底 (``archive_still``) 的做法: 资源键是合成地址 ``web.archive.org/web/id_/<原址>``, 经存档门查与下, 查无记
``archive_missing`` 负缓存. 键本身写进影片的预告片地址表 (界面据此标「来自网页存档」), 之后不对它发通用请求.
"""

from __future__ import annotations

import re
from typing import TYPE_CHECKING, cast
from urllib.parse import urlsplit

import structlog

from ..crawlers.http import HttpClient
from ..net.errors import SourceError
from ..sources import resource_context as rc
from ..utils.trailer_quality import DMM_WIDE_TIERS, best_first, trailer_quality
from .archive_still import (
    ARCHIVE_SERVICE,
    META_ARCHIVE,
    SnapshotDownloader,
    archive_key,
    find_snapshot_200,
    known_missing,
)
from .cover_watermark import is_watermarked_url
from .stills_round import is_archive_key

if TYPE_CHECKING:
    from collections.abc import Awaitable, Callable, Sequence

    from ..net.http import WebClient
    from .resource_store import ResourceStore

__all__ = [
    "ARCHIVE_FALLBACK",
    "USE_JAVDB_WHEN_ONLY",
    "USE_LOW_RES_ARCHIVE",
    "archive_originals",
    "find_trailer",
    "trailer_base",
]

# ---- 两个开关, 要改只改这里 ----
USE_JAVDB_WHEN_ONLY = False
"""只有 javdb 一个来源有预告时用不用 (用的话界面标「来自 javdb, 可能有水印」). 用户 2026-12-27: 要看有没有水印才能定, 有水印就不用;
看过结果之前按「不用」."""
USE_LOW_RES_ARCHIVE = True
"""网页存档只有低清 (``LOW_RES_MAX`` 线及以下) 时用不用 (有更高清的来源时本来就不会轮到它). 用户 2026-12-27 同意用."""

LOW_RES_MAX = 360
ARCHIVE_FALLBACK = "wayback_trailer"
"""资源兜底登记名 (``handlers/source_gap_classify.RESOURCE_FALLBACKS``)."""
ARCHIVE_MAX = 8
"""一部片最多向存档查几个地址."""

_DMM_HOSTS = ("dmm.co.jp", "dmm.com")
_TIERED = re.compile(r"^(?P<stem>.+?)(?P<sep>_?)(?P<tier>hhbs|hhb|mhb|dmb|dm|sm)(?P<frame>_[wsn])?\.mp4$")

logger = structlog.get_logger()


def _is_dmm(url: str) -> bool:
    host = (urlsplit(url).hostname or "").lower()
    return any(host == h or host.endswith(f".{h}") for h in _DMM_HOSTS)


def dmm_variants(url: str) -> list[str]:
    """同一个文件名写法的其它清晰度地址 (只认 DMM 的档位后缀写法; 认不出为空)."""
    if not _is_dmm(url) or "?" in url:
        return []
    head, _, name = url.rpartition("/")
    found = _TIERED.match(name)
    if found is None or not any(c.isdigit() for c in found["stem"]):
        return []
    frame = found["frame"] or ""
    names = [f"{found['stem']}{found['sep']}{tier}{frame}.mp4" for tier in DMM_WIDE_TIERS]
    return [f"{head}/{n}" for n in names if n != name]


def _live_variants(urls: Sequence[str]) -> list[str]:
    seen = set(urls)
    return best_first(dict.fromkeys(v for u in urls for v in dmm_variants(u) if v not in seen))


def archive_originals(urls: Sequence[str]) -> list[str]:
    """要到存档里查的原址: 各 DMM 地址和它们的其它清晰度, 清晰度从高到低."""
    own = [u for u in urls if _is_dmm(u) and not is_archive_key(u)]
    found = best_first(dict.fromkeys([*own, *_live_variants(own)]))
    if not USE_LOW_RES_ARCHIVE:
        found = [u for u in found if (trailer_quality(u) or LOW_RES_MAX + 1) > LOW_RES_MAX]
    return found[:ARCHIVE_MAX]


def trailer_base(found: str, urls: Sequence[str]) -> str | None:
    """备用来源用上的 ``found`` (其它清晰度或存档副本) 是从 ``urls`` 里哪个地址推出来的."""
    return next(
        (u for u in urls if any(found in (v, archive_key(v)) for v in (u, *dmm_variants(u)))),
        None,
    )


async def _from_archive(
    originals: Sequence[str], store: ResourceStore, client: WebClient, *, max_bytes: int, recheck_hours: float | None
) -> str | None:
    for original in originals:  # 下过的副本先认, 不发请求
        if await store.resolve(archive_key(original)) is not None:
            return archive_key(original)
    http = HttpClient(web=client)
    for original in originals:
        key = archive_key(original)
        if await known_missing(key, recheck_hours):
            continue
        try:
            snapshot = await find_snapshot_200(http, original)
            if snapshot is None:
                await rc.note_resource_fetch(
                    key, rc.OUTCOME_ARCHIVE_MISSING, kind="video", detail={"original_url": original}
                )
                continue
            downloader = cast("WebClient", SnapshotDownloader(client, http, snapshot.raw_url))
            if await store.acquire(key, downloader, max_bytes=max_bytes, kind="video") is None:
                continue
        except (SourceError, TimeoutError) as exc:  # 存档限速 / 不可达: 这次放弃, 不记「没有」, 下次照常查
            logger.warning(
                "trailer web archive fallback aborted",
                error=f"{type(exc).__name__}: {exc}",
            )
            return None
        await store.patch_meta(
            key,
            set_={
                META_ARCHIVE: {
                    "service": ARCHIVE_SERVICE,
                    "original_url": original,
                    "snapshot_url": snapshot.page_url,
                    "raw_url": snapshot.raw_url,
                    "archived_at": snapshot.archived_at,
                    "quality": trailer_quality(original),
                }
            },
        )
        logger.info("trailer restored from web archive", original=original, quality=trailer_quality(original))
        return key
    return None


async def find_trailer(
    urls: Sequence[str],
    store: ResourceStore,
    client: WebClient,
    first_hit: Callable[[list[str]], Awaitable[str | None]],
    *,
    max_bytes: int,
    recheck_hours: float | None = None,
    javdb_preview: Callable[[], Awaitable[str | None]] | None = None,
) -> str | None:
    """按上面的顺序找一个能用的预告, 返回用上的地址; 都没有为 ``None``. ``first_hit`` 是按序下载命中即停."""
    own = [u for u in urls if not is_archive_key(u) and not is_watermarked_url(u)]
    javdb = [u for u in urls if is_watermarked_url(u)]
    if winner := await first_hit(own):
        return winner
    if winner := await first_hit(_live_variants(own)):
        return winner
    originals = archive_originals(own)
    archived = None
    if originals:
        archived = await _from_archive(originals, store, client, max_bytes=max_bytes, recheck_hours=recheck_hours)
    if archived:
        return archived
    if javdb and USE_JAVDB_WHEN_ONLY and (winner := await first_hit(javdb)):
        return winner
    # javdb 详情页里没有视频地址, 走到这里才另外去要 (开关关着时只记地址, 返回 None)
    if javdb_preview is not None and (url := await javdb_preview()) and USE_JAVDB_WHEN_ONLY:
        return await first_hit([url])
    return None

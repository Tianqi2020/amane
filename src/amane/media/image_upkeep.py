"""(fork) 图片存量的一次性体检与补齐: 启动后在后台做, 按批走, 进度记在数据目录的 ``image_upkeep.json``, 每个版本只做一遍.

取图规则改了以后, 库里已经下过的文件和已经定下的图不会自己变, 这里补上:

1. 已登记的资源逐批体检: 网页 / 播放列表当文件存下来的、截断的图打上标记 (之后当作没有) 并立即按原网址重取; 头像上误打的水印标记去掉;
2. 需要重做图片的影片排一次「只重做图片」的刮削 (用缓存快照, 联网只为下载): 剧照还够不上一套 (见 ``still_choice``)、有预告片网址却从没下到或网址挂错、
   官网封面没下过或合格却没在用、海报是从竖版封面上裁的. 每部只排这一次, 每天最多 ``DAILY_FILMS`` 部, 有正常刮削时让位; 下载失败的原因记在资源下载记录里, 不反复重试.

javdb 不是官方站, 存量补下先不碰它: 不重取 javdb 头像和坏掉的 javdb 图, 要下 javdb 图的影片不排.

暂停处理的影片整部跳过, 它们的图片不打开. 图片体检只读文件尾部, 缺结束标记的才整张解码.
"""

from __future__ import annotations

import asyncio
import json
from collections.abc import Collection, Mapping
from dataclasses import dataclass
from datetime import UTC, datetime
from typing import TYPE_CHECKING
from urllib.parse import urlsplit

import structlog

from .. import failures
from ..aggregate.actor_merge import OFFICIAL_ACTOR_SITES
from ..aggregate.media_urls import known_ids, trailer_matches
from ..db.models import TaskStatus, TaskType
from ..enums import DownloadableResource
from ..handlers.models import ScrapePart, ScrapePayload
from .content_check import quick_defect
from .cover_check import is_front_shape
from .cover_watermark import is_watermarked_url
from .images import probe_oriented_size
from .resource_store import META_BROKEN, META_PLACEHOLDER, META_STAMP, RESOURCE_URL_PREFIX
from .still_choice import needs_better

if TYPE_CHECKING:
    from pathlib import Path

    from ..config.manager import HotSettings
    from ..db.models import Metadata, Resource
    from ..db.repository import Repository
    from ..net.http import WebClient
    from .resource_store import ResourceStore

__all__ = ["STATE_FILE", "UPKEEP_VERSION", "UpkeepState", "image_redo_reasons", "queue_batch", "run_image_upkeep"]

logger = structlog.get_logger()

STATE_FILE = "image_upkeep.json"
UPKEEP_VERSION = 1
BATCH = 500
PAUSE_SECONDS = 1.0
REDO_PRIORITY = -1
DAILY_FILMS = 200
"""补图任务每天 (UTC) 最多排这么多部."""
POLL_SECONDS = 600.0
"""没排完时隔这么久再看一次 (换了日子、正常刮削跑完了)."""
_IMAGE_KEYS = ("thumb_urls", "poster_urls", "trailer_urls", "extrafanart", "scene_images", "verified_stills")
START_DELAY_SECONDS = 60.0
"""启动后等这么久再开始, 不拖启动."""
_NOT_MAKER = frozenset({"dmm", "r18dev", "wayback_dmm", "mgstage", "javlibrary"})
"""官方名单来源里不是片商官网的: DMM 一系与商城."""
_MAKER_SITES = frozenset(str(site) for site in OFFICIAL_ACTOR_SITES) - _NOT_MAKER


@dataclass
class UpkeepState:
    version: int = UPKEEP_VERSION
    cursor: int = 0
    scanned: bool = False
    queued: bool = False
    queue_cursor: int = 0
    """排到哪一部影片 (id)."""
    day: str = ""
    queued_today: int = 0

    @classmethod
    def load(cls, path: Path) -> UpkeepState:
        try:
            raw = json.loads(path.read_text(encoding="utf-8"))
            state = cls(**raw)
        except OSError, ValueError, TypeError:
            return cls()
        return state if state.version == UPKEEP_VERSION else cls()

    def save(self, path: Path) -> None:
        tmp = path.with_name(f"{path.name}.tmp")
        tmp.write_text(json.dumps(self.__dict__), encoding="utf-8")
        tmp.replace(path)


def _official_covers(meta: Metadata) -> list[str]:
    """片商官网 (不含 DMM 一系) 快照给的封面网址; 身份核对排除 / 存疑的快照不算."""
    out: list[str] = []
    for key, snap in (meta.raw or {}).items():
        if key.split(":", 1)[0] not in _MAKER_SITES or not isinstance(snap, Mapping):
            continue
        mark = snap.get("_identity")
        if isinstance(mark, Mapping) and mark.get("state") in ("excluded", "held"):
            continue
        out.extend(u for u in snap.get("thumb_urls") or [] if isinstance(u, str) and u.startswith("http"))
    return out


def _known_numbers(meta: Metadata) -> set[str]:
    numbers = [meta.number, *(str(v) for v in (meta.external_ids or {}).values())]
    images = [*(meta.thumb_urls or []), *(meta.poster_urls or [])]
    for urls in (meta.extrafanart_urls or {}).values():
        images.extend(urls)
    for snap in (meta.raw or {}).values():
        if not isinstance(snap, Mapping):
            continue
        numbers.extend(str(snap[k]) for k in ("number", "external_id") if snap.get(k))
        for field in ("thumb_urls", "poster_urls", "extrafanart"):
            images.extend(u for u in snap.get(field) or [] if isinstance(u, str))
    return known_ids(numbers, images)


async def image_redo_reasons(
    meta: Metadata, store: ResourceStore, *, kinds: Collection[str], poster_ratio: float, tolerance: float
) -> list[str]:
    """这部片为什么要重做图片; 空 = 不用."""
    stills = {key: urls for key, urls in (meta.extrafanart_urls or {}).items() if urls}
    official = _official_covers(meta)
    thumbs, posters, trailers = meta.thumb_urls or [], meta.poster_urls or [], meta.trailer_urls or []
    wanted = [*trailers, *thumbs[:1], *official, *(u for urls in stills.values() for u in urls)]
    rows = await store.rows_for(wanted)
    reasons: list[str] = []
    if DownloadableResource.extrafanart in kinds and needs_better(stills, rows):
        reasons.append("stills_incomplete")
    if DownloadableResource.trailer in kinds and trailers:
        known = _known_numbers(meta)
        if not all(trailer_matches(u, known) for u in trailers):
            reasons.append("trailer_mismatch")
        elif not any(u in rows for u in trailers):
            reasons.append("trailer_missing")
    if not thumbs or thumbs[0] not in rows:
        if DownloadableResource.thumb in kinds and thumbs and thumbs[0].startswith("http"):
            reasons.append("cover_missing")
        return reasons
    current = await _size(store, rows[thumbs[0]])
    if (
        DownloadableResource.thumb in kinds
        and official
        and thumbs[0] not in official
        and current is not None
        and "thumb_urls" not in (meta.locked_fields or [])
    ):
        for url in official:
            if url not in rows:
                reasons.append("official_cover_untried")
                break
            size = await _size(store, rows[url])
            if size is not None and abs((size[0] / size[1]) / (current[0] / current[1]) - 1) <= tolerance:
                reasons.append("official_cover_unused")
                break
    if (
        DownloadableResource.poster in kinds
        and posters
        and posters[0].startswith(f"{RESOURCE_URL_PREFIX}/")
        and current is not None
        and is_front_shape(current, poster_ratio=poster_ratio)
    ):
        reasons.append("poster_cropped_from_front")
    return reasons


def _is_javdb(url: str) -> bool:
    return (urlsplit(url).hostname or "").endswith("jdbstatic.com")


async def _would_fetch_javdb(meta: Metadata, store: ResourceStore) -> bool:
    """重做这部片的图片会不会向 javdb 发请求: 有没下过的 javdb 图片地址, 或没有封面候选又没有 javdb 快照 (会去请求它)."""
    stills = [u for urls in (meta.extrafanart_urls or {}).values() for u in urls]
    urls = [*(meta.thumb_urls or []), *(meta.poster_urls or []), *(meta.trailer_urls or []), *stills]
    for snap in (meta.raw or {}).values():
        if isinstance(snap, Mapping):
            urls.extend(u for k in ("thumb_urls", "poster_urls") for u in snap.get(k) or [] if isinstance(u, str))
    wanted = [u for u in urls if _is_javdb(u)]
    if not meta.thumb_urls and "javdb" not in (meta.raw or {}):
        return True
    return len(await store.rows_for(wanted)) < len(set(wanted))


async def _size(store: ResourceStore, row: Resource) -> tuple[int, int] | None:
    path = store.full_path(row)
    return await asyncio.to_thread(probe_oriented_size, path)


async def _held(repo: Repository) -> tuple[list[int], set[str]]:
    """``(没被暂停的影片 id, 暂停影片引用的全部网址)``."""
    ids = sorted(await repo.live_metadata_ids())
    held = await repo.held_metadata_ids(ids)
    urls: set[str] = set()
    for metadata_id in held:
        if (meta := await repo.get_metadata(metadata_id)) is None:
            continue
        for items in (meta.thumb_urls, meta.poster_urls, meta.trailer_urls, *(meta.extrafanart_urls or {}).values()):
            urls.update(items or [])
        for snap in (meta.raw or {}).values():  # 快照里的候选图同样不打开
            if isinstance(snap, Mapping):
                for key in _IMAGE_KEYS:
                    urls.update(u for u in snap.get(key) or [] if isinstance(u, str))
    return [i for i in ids if i not in held], urls


async def _check_row(row: Resource, store: ResourceStore, client: WebClient | None) -> bool:
    """体检一行; 返回是不是坏文件."""
    mark = (row.meta or {}).get(META_PLACEHOLDER)
    if isinstance(mark, Mapping) and META_STAMP in mark and not is_watermarked_url(row.url):
        await store.patch_meta(row.url, remove=(META_PLACEHOLDER,))
    path = store.full_path(row)
    try:
        defect = await asyncio.to_thread(quick_defect, path)
    except OSError:
        return False  # 文件不在: 取图时自会重下
    if defect is None:
        return False
    logger.warning("stored resource is broken", url=row.url, defect=defect)
    now = datetime.now(UTC).isoformat()
    await store.patch_meta(
        row.url, set_={META_PLACEHOLDER: {META_BROKEN: defect, "sha256": row.content_hash, "detected_at": now}}
    )
    if client is not None and urlsplit(row.url).scheme in ("http", "https") and not _is_javdb(row.url):
        video = store.is_video(row)  # 按这一行原来的类型决定要不要限定图片
        await store.acquire(row.url, client, image_only=not video, kind="video" if video else None)
    return True


async def _scan(state: UpkeepState, path: Path, store: ResourceStore, client: WebClient | None, skip: set[str]) -> None:
    broken = 0
    while rows := await store.rows_after(state.cursor, BATCH):
        for row in rows:
            # 由暂停片的图裁出来的派生图也不打开
            if row.url not in skip and (row.meta or {}).get("src") not in skip:
                broken += await _check_row(row, store, client)
        state.cursor = rows[-1].id or state.cursor
        state.save(path)
        await asyncio.sleep(PAUSE_SECONDS)
    state.scanned = True
    state.save(path)
    logger.info("stored resources checked", broken=broken)


async def queue_batch(
    repo: Repository,
    store: ResourceStore,
    config: HotSettings,
    ids: Collection[int],
    state: UpkeepState,
    path: Path,
    today: str,
) -> dict[str, int]:
    """从记下的位置接着排, 当天不超过 ``DAILY_FILMS`` 部; 有正常优先级的刮削在排队或运行时这次不排."""
    if state.day != today:
        state.day, state.queued_today = today, 0
    room = DAILY_FILMS - state.queued_today
    active = (TaskStatus.PENDING, TaskStatus.RUNNING)
    if room <= 0 or await repo.count_tasks(active, (TaskType.SCRAPE,), min_priority=0):
        return {"films": 0}
    scraping = config.scraping
    # 上次排完没来得及记位置就停了的, 不重复排
    waiting = await repo.list_tasks(statuses=active, task_types=(TaskType.SCRAPE,), limit=10_000)
    queued = {(t.payload.get("number"), t.payload.get("variant") or "") for t in waiting}
    payloads: list[ScrapePayload] = []
    counts: dict[str, int] = {}
    cursor, finished = state.queue_cursor, True
    for index, metadata_id in enumerate((i for i in sorted(ids) if i > state.queue_cursor), 1):
        if len(payloads) >= room:
            finished = False
            break
        if index % BATCH == 0:
            await asyncio.sleep(PAUSE_SECONDS)
        cursor = metadata_id
        if (meta := await repo.get_metadata(metadata_id)) is None or (meta.number, meta.variant or "") in queued:
            continue
        reasons = await image_redo_reasons(
            meta,
            store,
            kinds=set(scraping.download_resources),
            poster_ratio=scraping.poster_ratio,
            tolerance=scraping.cover_ratio_tolerance,
        )
        if not reasons:
            continue
        if await _would_fetch_javdb(meta, store):
            counts["left_for_javdb"] = counts.get("left_for_javdb", 0) + 1
            continue
        for reason in reasons:
            counts[reason] = counts.get(reason, 0) + 1
        payloads.append(
            ScrapePayload(
                number=meta.number,
                content_type=meta.content_type,
                variant=meta.variant or "",
                parts={ScrapePart.images},
                no_organize=True,
            )
        )
    if payloads:
        await repo.create_tasks(TaskType.SCRAPE, payloads, priority=REDO_PRIORITY)
    state.queue_cursor, state.queued = cursor, finished
    state.queued_today += len(payloads)
    state.save(path)
    return {**counts, "films": len(payloads)}


async def run_image_upkeep(
    repo: Repository,
    store: ResourceStore,
    client: WebClient | None,
    config: HotSettings,
    data_dir: Path,
    *,
    delay: float = START_DELAY_SECONDS,
) -> None:
    """做完还没做的几步; 中途被取消下次启动接着做. 没有网络栈时只体检, 不重取也不排任务. (fork) 出错进告警栏, 不往外抛."""
    try:
        with failures.watch("image_upkeep", "图片体检停了", threshold=1, hint=failures.NEXT_START):
            await _upkeep(repo, store, client, config, data_dir, delay=delay)
    except Exception:
        logger.error("image upkeep failed", exc_info=True)


async def _upkeep(
    repo: Repository,
    store: ResourceStore,
    client: WebClient | None,
    config: HotSettings,
    data_dir: Path,
    *,
    delay: float,
) -> None:
    path = data_dir / STATE_FILE
    state = UpkeepState.load(path)
    if state.scanned and state.queued:
        return
    await asyncio.sleep(delay)
    ids, skip = await _held(repo)
    if not state.scanned:
        await _scan(state, path, store, client, skip)
    if client is None:
        return
    while not state.queued:
        counts = await queue_batch(repo, store, config, ids, state, path, datetime.now(UTC).date().isoformat())
        if counts["films"]:
            logger.info("image redo queued", **counts)
        if not state.queued:
            await asyncio.sleep(POLL_SECONDS)
            ids, _ = await _held(repo)  # 暂停名单可能变了

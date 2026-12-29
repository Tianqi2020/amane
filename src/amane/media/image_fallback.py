"""(fork) 在用的那张图坏了而后面的候选还没下过: 排一次「只重做图片」的刮削, 按候选顺序改下后一张.

下载时的挑图本来就逐个试候选; 但一张图下到之后才被认出是坏的 / 占位的 (``image_upkeep`` 体检、占位图扫描、取图时认出) 时,
没有刮削发生, 后面的候选永远没人下. 这里挂在图片每日维护上 (``daily_upkeep``, 启动后就做一遍), 存量与以后新认出的同一条路:

- 对象: 没弃置的影片里, 开着下载且没锁定的封面 / 海报 / 预告片首个网址对应的资源行不可用, 或首组剧照里有这样的行;
  并且其余候选里还有没下过的, 或 (封面 / 海报 / 预告片) 已经下到可用的、只差换到首位;
- 同一组「坏的与没下过的网址」排过后记在数据目录 ``image_fallback.json`` (指纹与排任务的时间), 有效期内
  (``scraping.image_fallback_retry_days``) 不重排; 过期还没换成就再排: 当时可能只是一时下不到 (503、超时、任务出错、排队被清空);
- 和存量补下 (``image_upkeep``) 一样不碰 javdb: 重做会向 javdb 发请求的片不排, 也不记下 (javdb 的图别处下到后再查);
- 不设部数上限, 查到的一次排完; 有正常优先级的刮削在排队或运行时照常排 (优先级低, 排在它们后面).

任务用库里的快照, 不为它请求资料页; 下载照常受各图床限速.
"""

from __future__ import annotations

import hashlib
import json
import time
from collections.abc import Collection, Mapping
from typing import TYPE_CHECKING

import structlog

from ..db.models import TaskStatus, TaskType
from ..enums import DownloadableResource, MetadataField
from ..handlers.models import ScrapePart, ScrapePayload
from .image_upkeep import would_fetch_javdb

if TYPE_CHECKING:
    from pathlib import Path

    from ..db.models import Metadata
    from ..db.repository import Repository
    from .resource_store import ResourceStore

__all__ = ["STATE_FILE", "queue_image_fallbacks"]

logger = structlog.get_logger()

STATE_FILE = "image_fallback.json"
_PRIORITY = -1

_SINGLE = (
    (DownloadableResource.thumb, MetadataField.THUMB_URLS, "thumb_urls"),
    (DownloadableResource.poster, MetadataField.POSTER_URLS, "poster_urls"),
    (DownloadableResource.trailer, MetadataField.TRAILER_URLS, "trailer_urls"),
)


async def _pending(meta: Metadata, store: ResourceStore, kinds: Collection[DownloadableResource]) -> list[str]:
    """这部片里「坏图 + 还能改下的候选」的网址; 空 = 不用重做."""
    locked = set(meta.locked_fields or [])
    found: list[str] = []
    for kind, field, attr in _SINGLE:
        urls: list[str] = getattr(meta, attr) or []
        if kind not in kinds or str(field) in locked or not urls:
            continue
        bad = await store.unusable_urls(urls)
        if urls[0] not in bad:
            continue
        rest = [u for u in urls[1:] if u.startswith("http") and u not in bad]
        if rest:
            found.extend((urls[0], *rest))
    groups: Mapping[str, list[str]] = meta.extrafanart_urls or {}
    stills = [u for urls in groups.values() for u in urls]
    if DownloadableResource.extrafanart in kinds and str(MetadataField.EXTRAFANART) not in locked and stills:
        bad = await store.unusable_urls(stills)
        shown = next((urls for urls in groups.values() if urls), [])
        if broken := [u for u in shown if u in bad]:
            have = await store.rows_for(stills)
            if untried := [u for u in stills if u.startswith("http") and u not in bad and u not in have]:
                found.extend((*broken, *untried))
    return found


def _signature(urls: list[str]) -> str:
    return hashlib.sha1(json.dumps(sorted(set(urls))).encode(), usedforsecurity=False).hexdigest()


def _load(path: Path) -> dict[str, tuple[str, float]]:
    """条目 → (网址指纹, 排任务的时间); 读不出或写法不认识的当没排过."""
    try:
        raw = json.loads(path.read_text(encoding="utf-8"))
    except OSError, ValueError:
        return {}
    if not isinstance(raw, dict):
        return {}
    return {
        str(k): (str(v[0]), float(v[1]))
        for k, v in raw.items()
        if isinstance(v, list) and len(v) == 2 and isinstance(v[1], int | float)
    }


def _save(path: Path, state: dict[str, tuple[str, float]]) -> None:
    tmp = path.with_name(f"{path.name}.tmp")
    tmp.write_text(json.dumps(state), encoding="utf-8")
    tmp.replace(path)


async def queue_image_fallbacks(
    repo: Repository,
    store: ResourceStore,
    kinds: Collection[DownloadableResource],
    *,
    retry_days: int,
    now: float | None = None,
) -> int:
    """查一遍并排任务; 返回排了几部. 记录超过 ``retry_days`` 天的再排一次."""
    now = time.time() if now is None else now
    ids = await repo.metadata_ids_with_marked_images()
    path = store.data_dir / STATE_FILE
    done = _load(path)
    active = (TaskStatus.QUEUED, TaskStatus.RUNNING)
    waiting = await repo.list_tasks(statuses=active, task_types=(TaskType.SCRAPE,), limit=10_000) if ids else []
    queued = {(t.payload.get("number"), t.payload.get("variant") or "") for t in waiting}
    state: dict[str, tuple[str, float]] = {}
    payloads: list[ScrapePayload] = []
    for metadata_id in ids:
        key = str(metadata_id)
        meta = await repo.get_metadata(metadata_id)
        urls = await _pending(meta, store, kinds) if meta is not None else []
        if meta is None or not urls:
            continue
        mark = _signature(urls)
        previous = done.get(key)
        if previous is not None and previous[0] == mark and now - previous[1] < retry_days * 86400:
            state[key] = previous
        elif await would_fetch_javdb(meta, store):
            continue
        elif (meta.number, meta.variant or "") not in queued:
            state[key] = (mark, now)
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
        await repo.create_tasks(TaskType.SCRAPE, payloads, priority=_PRIORITY)
        logger.info("broken image fallback queued", films=len(payloads), numbers=[p.number for p in payloads][:50])
    if state != done:  # 元组经 JSON 存成两项的列表
        _save(path, state)
    return len(payloads)

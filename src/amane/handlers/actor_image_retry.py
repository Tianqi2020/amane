"""(fork) 演员头像没下到之后补下: 只取图, 不请求任何资料站. 挂在演员重试的定时检查上 (``actor_retry.py``).

图片体检与影片补图都只管已有资源行或影片的图, 从没下到过的头像没有资源行, 没人会再去取.

- 对象: 首选头像 (``image_urls`` 第一个网址) 没有可用资源行的演员; 头像字段锁定的不动. (fork) xslist 的网址不当首选,
  只在她别的站没有够大的头像时才另外取 (``aggregate/actor_avatar.py``); 它带过盾记录下载, 403 按暂时失败退避;
- 首选头像下到了但认出是坏图 / 占位图的, 按顺序改用后一个候选: 已经下到的直接换到首位, 没下过的现在下;
  下不到的 (不会再退避重试的) 接着看再后面的, 直到有一张好的或候选用完;
- 上次的结果取自来源库的下载记录: 429、超时 / 连不上、5xx 按 1 / 6 / 24 小时退避重试, 这三次用完为止;
  404、下到的不是图等不重试; 当作带水印拒收过、而现行规则下这个网址不带水印的 (javdb 头像), 再给一次; 来源库没启用时看不出上次结果, 整个不做;
  没留下记录的失败 (本机写盘 / 写库出错) 在本次程序运行里按同样的间隔与次数退避;
- 每轮最多 ``BATCH`` 张, 各图床轮着来, 同一图床两次之间隔 ``HOST_GAP`` 秒 (一口气连着下会被限流);
- 下到后按现行规则重排头像 (``aggregate/actor_avatar.py``). 不排推送任务: 下次推送时服务器上没有主图的会带上.
"""

from __future__ import annotations

import asyncio
from collections.abc import Awaitable, Callable, Mapping, MutableMapping, Sequence
from datetime import UTC, datetime
from itertools import chain, zip_longest
from typing import TYPE_CHECKING, Any
from urllib.parse import urlsplit

import structlog

from ..aggregate.actor_avatar import bad_avatar, is_xslist_image, order_avatars, xslist_wanted
from ..db.repo_types import WriteMode
from ..media.cover_watermark import is_watermarked_url
from ..media.images import probe_oriented_size
from ..media.placeholders import size_policy_from_config
from ..sources.resource_context import OUTCOME_HTTP_ERROR, OUTCOME_SUSPECT_REJECTED, ResourceSites, resource_context
from .rescue_backoff import BACKOFF

if TYPE_CHECKING:
    from ..config.manager import HotSettings
    from ..db.repository import Repository
    from ..media.resource_store import ResourceStore
    from ..net.http import WebClient

logger = structlog.get_logger(__name__)

__all__ = ["BATCH", "retry_missing_avatars"]

BATCH = 20
HOST_GAP = 10.0

type History = Callable[[str], Awaitable[Sequence[dict[str, Any]]]]
"""一个网址历次的下载记录, 旧的在前 (``SourcesStore.resource_fetch_history``)."""


def _temporary(record: dict[str, Any], gated: bool = False) -> bool:
    """过一会再试可能就好: 限流、超时 / 连不上、服务器错误. ``gated``: 要过盾的图, 403 是过盾记录没被认, 同样算."""
    detail = record.get("detail") or {}
    if record.get("outcome") != OUTCOME_HTTP_ERROR or detail.get("download") != "failed":
        return False
    status = record.get("http_status")
    return status is None or status < 400 or status == 429 or status >= 500 or (gated and status == 403)


def _stamped(record: dict[str, Any]) -> bool:
    return record.get("outcome") == OUTCOME_SUSPECT_REJECTED and (record.get("detail") or {}).get("suspect") == "stamp"


def _waiting(records: Sequence[dict[str, Any]]) -> bool:
    """上次是暂时失败、退避重试还没用完: 等它, 不跳到后面的候选."""
    failures = 0
    for record in reversed(records):
        if not _temporary(record):
            break
        failures += 1
    return 0 < failures <= len(BACKOFF)


def _plan(url: str, records: Sequence[dict[str, Any]], now: datetime) -> tuple[bool, float | None]:
    """``(这次要不要取, 传给 acquire 的 recheck_hours)``; 0 = 不沿用上次的拒收结论."""
    if not records:
        return True, None
    last = records[-1]
    if _stamped(last):
        # 现在不算带水印来源的网址: 当时是误判. 重取后不会再记水印拒收, 所以只多这一次
        return not is_watermarked_url(url), 0
    failures = 0
    for record in reversed(records):
        if not _temporary(record, is_xslist_image(url)):
            break
        failures += 1
    if not 0 < failures <= len(BACKOFF):
        return False, None
    at = datetime.fromisoformat(str(last["fetched_at"]))
    at = at if at.tzinfo is not None else at.replace(tzinfo=UTC)
    return now >= at + BACKOFF[failures - 1], None


def _missing_primary(urls: list[str], held: Mapping[str, object]) -> str | None:
    """(fork) 这位演员没下到的首选头像 (不算 xslist 的, 那种由调用方另判); 不用补时为 None."""
    primary = next((url for url in urls if not is_xslist_image(url)), None)
    if primary is not None and primary.startswith(("http://", "https://")) and primary not in held:
        return primary
    return None


async def retry_missing_avatars(
    repo: Repository,
    store: ResourceStore,
    client: WebClient,
    hot: HotSettings,
    *,
    history: History,
    now: datetime | None = None,
    sleep: Callable[[float], Awaitable[object]] = asyncio.sleep,
    unrecorded: MutableMapping[str, tuple[int, datetime]] | None = None,
) -> int:
    """补下一轮; 返回下到几张.

    ``unrecorded``: 失败了但没留下下载记录的网址 -> (次数, 上次时刻), 调用方跨轮持有, 就地更新."""
    if not hot.actor_scraping.download_images:
        return 0
    stamp = now or datetime.now(UTC)
    unrecorded = {} if unrecorded is None else unrecorded
    actors = [
        (actor_id, urls)
        for actor_id, urls in await repo.list_unlocked_actor_images()
        if urls[0].startswith(("http://", "https://"))
    ]
    firsts = [urls[0] for _, urls in actors]
    held_rows = await store.rows_for([url for _, urls in actors for url in urls if url.startswith("http")])
    bad_firsts = await store.unusable_urls(firsts)

    async def due(url: str) -> tuple[bool, float | None]:
        ok, recheck = _plan(url, await history(url), stamp)
        if failed := unrecorded.get(url):
            count, at = failed
            ok = ok and count <= len(BACKOFF) and stamp >= at + BACKOFF[count - 1]
        return ok, recheck

    by_host: dict[str, list[tuple[int, list[str], str, float | None]]] = {}

    def queue(actor_id: int, urls: list[str], url: str, recheck: float | None) -> None:
        by_host.setdefault(urlsplit(url).netloc, []).append((actor_id, urls, url, recheck))

    for actor_id, urls in actors:
        if urls[0] in bad_firsts:  # 首选是坏图: 按顺序找下一个 (xslist 的要过盾, 下面另判)
            have, bad = await store.rows_for(urls), await store.unusable_urls(urls)
            for url in urls[1:]:
                if url in bad or not url.startswith(("http://", "https://")):
                    continue
                if url in have:
                    await _put_first(repo, store, actor_id, urls, url)
                    break
                if is_xslist_image(url):
                    continue
                ok, recheck = await due(url)
                if ok:
                    queue(actor_id, urls, url, recheck)
                    break
                failed = unrecorded.get(url)
                if _waiting(await history(url)) or (failed is not None and failed[0] <= len(BACKOFF)):
                    break
        elif (primary := _missing_primary(urls, held_rows)) is not None:
            ok, recheck = await due(primary)
            if ok:
                queue(actor_id, urls, primary, recheck)
        # (fork) 到期了才量本地头像尺寸 (要读文件)
        if (extra := next((u for u in urls if is_xslist_image(u) and u not in held_rows), None)) is not None:
            ok, recheck = await due(extra)
            if ok and await xslist_wanted(urls, store):
                queue(actor_id, urls, extra, recheck)
    turns = [item for item in chain.from_iterable(zip_longest(*by_host.values())) if item is not None][:BATCH]
    policy = size_policy_from_config(hot.scraping)
    asked: set[str] = set()
    landed = 0
    for actor_id, urls, url, recheck in turns:
        host = urlsplit(url).netloc
        if host in asked:
            await sleep(HOST_GAP)
        asked.add(host)
        before = list(await history(url))[-1:]
        with resource_context(
            subject_kind="actor", subject_key=str(actor_id), actor_id=actor_id, sites=ResourceSites()
        ):
            got = await store.acquire(url, client, kind="actor", size_policy=policy, recheck_hours=recheck)
        if got is None:
            if list(await history(url))[-1:] == before:  # 这次没留下记录
                unrecorded[url] = (unrecorded.get(url, (0, stamp))[0] + 1, stamp)
            else:
                unrecorded.pop(url, None)
            continue
        unrecorded.pop(url, None)
        landed += 1
        await _put_first(repo, store, actor_id, urls, url)
    if turns:
        logger.info("missing actor images retried", asked=len(turns), downloaded=landed)
    return landed


async def _put_first(repo: Repository, store: ResourceStore, actor_id: int, urls: list[str], got: str) -> None:
    """``got`` 已下到: 按现行规则重排; 它顶替的是坏图时放到首位 (前面没下到的候选不挡它, 横图 / 太小的照规则)."""
    ordered = await order_avatars(urls, store)
    if got != urls[0] and urls[0] in await store.unusable_urls(urls[:1]):
        path = await store.resolve(got)
        if path is not None and not bad_avatar(await asyncio.to_thread(probe_oriented_size, path)):
            ordered = [got, *(u for u in ordered if u != got)]
    if ordered != urls:
        actor = await repo.get_actor(actor_id)  # 一轮要几分钟, 期间刮削换过列表就不拿旧的盖掉
        if actor is not None and actor.image_urls == urls:
            await repo.update_actor(actor_id, mode=WriteMode.AUTO, image_urls=ordered)

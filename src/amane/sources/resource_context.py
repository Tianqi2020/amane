"""图片 / 预告下载的第一层记录: 调用方留下的「这是哪部片 / 哪位演员、网址来自哪个站」, 与写入入口.

``ResourceStore`` 的判定逻辑不认识影片, 也不该为了记站点去改: 调用方 (刮削、演员刮削) 在下载前用 ``resource_context(...)`` 把
对象与「网址 -> 站键」的对照放进 ContextVar, ``ResourceStore`` 在下载结果 / HEAD 核对处调 ``note_resource_fetch``,
由它查对照填上站键与对象. 没有上下文 (图片代理、整理落盘等) 时站键与对象记空. 没设置来源库 (单元测试) 时什么也不写.

站键的查法 (``ResourceSites``): 先用 ``item_origins`` 把本地地址还原成原网址, 再查 ``item_sources`` (字段 -> {项: 站键});
``extrafanart_urls`` 本身按站分组, 组名就是站键. 拿不到记空.

本模块只依赖标准库与 ``sources.runtime``, 供 ``media`` 层直接导入而不引入循环.
"""

from __future__ import annotations

from collections.abc import Generator, Iterator, Mapping, Sequence
from contextlib import contextmanager
from contextvars import ContextVar
from dataclasses import dataclass, field
from typing import Any

import structlog

from .. import failures  # (fork)
from ..net.recording import take_exit
from ..observability.recorder import get_task_id
from . import runtime

logger = structlog.get_logger()

OUTCOME_OK = "ok"
"""首次下载并采用."""
OUTCOME_REDOWNLOADED = "redownloaded"
"""已有记录的网址重新下载并换成了新内容 (本地损坏 / 文件丢了 / HEAD 说远端变了 / 占位行换成了正常图)."""
OUTCOME_CONTENT_UNCHANGED = "content_unchanged"
"""重新下载了, 哈希与原来相同 (HEAD 说变了而内容没变, 或本地文件损坏重下)."""
OUTCOME_RESTORED = "restored"
"""早先被就地覆盖的旧资源, 重下回原图并写回."""
OUTCOME_PLACEHOLDER_REJECTED = "placeholder_rejected"
"""下载到的是已知占位图 (内容哈希命中, 或重定向终址是占位标记), 没有采用."""
OUTCOME_SUSPECT_REJECTED = "suspect_rejected"
"""图太小 (低于类别下限或远小于旧文件) 判为疑似占位图, 没有采用."""
OUTCOME_HTTP_ERROR = "http_error"
"""下载失败 (404 / 410 等上游没有, 或连接 / 状态码错误)."""
OUTCOME_NOT_IMAGE = "not_image"
"""要求是图片而下载到的不是, 没有采用."""
OUTCOME_SIZE_MISMATCH = "size_mismatch"
"""取回原图时下载图的尺寸与旧超分标记推得的原图对不上, 没有写回."""
# (fork) 来源取舍读图片尺寸的第一层记录
OUTCOME_SIZE_READ = "size_read"
"""``method = PEEK`` (``media/cover_ratio.py`` 只读文件头取尺寸) 的结果: 读出了尺寸 (``detail`` 记宽高)."""
OUTCOME_SIZE_UNREADABLE = "size_unreadable"
"""拿到了字节 (或终址是占位图) 但读不出尺寸."""
OUTCOME_SIZE_MISSING = "size_missing"
"""上游回了 4xx."""
OUTCOME_SIZE_UNAVAILABLE = "size_unavailable"
"""没拿到应答或 5xx (网络问题)."""
OUTCOME_ARCHIVE_MISSING = "archive_missing"  # (fork) 下架片剧照存档兜底
"""存档 (Wayback ``available`` 接口) 明确答复这个原址没有 HTTP 200 的快照. 网址是存档副本的资源键 (``archive_still.archive_key``);
查询失败、429、门冷却不记. 同一资源键之后下载成功时被 ``ok`` 行取代; 冷却期内存档兜底不再查它 (``archive_still``)."""
HEAD_UNCHANGED = "unchanged"
HEAD_CHANGED = "changed"
HEAD_SOURCE_GONE = "source_gone"
HEAD_UNVERIFIABLE = "unverifiable"
"""HEAD 核对 (``method = HEAD``) 的结果: 一致 / 与库里所知不同 (随后重下) / 上游已下架或改派占位图 / 取不到或没有可比的头."""

_URL_FIELDS = ("poster_urls", "thumb_urls", "trailer_urls", "extrafanart_urls", "image_urls")
"""``item_sources`` 里装图片 / 预告网址的字段名."""


@dataclass(frozen=True)
class ResourceSites:
    """网址 -> 站键. ``origins`` 是本地地址 -> 原网址."""

    sites: Mapping[str, str] = field(default_factory=dict)
    origins: Mapping[str, str] = field(default_factory=dict)

    def site_of(self, url: str) -> str | None:
        original = self.origins.get(url, url)
        return self.sites.get(original) or self.sites.get(url)

    @classmethod
    def build(
        cls,
        item_sources: Mapping[str, Mapping[str, str]] | None = None,
        item_origins: Mapping[str, str] | None = None,
        extrafanart_urls: Mapping[str, Sequence[str]] | None = None,
        extra: Mapping[str, str] | None = None,
    ) -> ResourceSites:
        """``extra`` 是另外已知的 ``{网址: 站键}`` (如降级站的海报 ``poster_fallback``); 不覆盖 ``item_sources`` 里的."""
        sites: dict[str, str] = {}
        for name in _URL_FIELDS:
            sites.update((item_sources or {}).get(name) or {})
        for site, urls in (extrafanart_urls or {}).items():
            for url in urls:
                sites.setdefault(url, site)
        for url, site in (extra or {}).items():
            sites.setdefault(url, site)
        return cls(sites, dict(item_origins or {}))


_SNAPSHOT_URL_KEYS = ("poster_urls", "thumb_urls", "trailer_urls", "extrafanart", "extrafanart_urls", "image_urls")


def snapshot_resource_urls(snapshot: Mapping[str, Any]) -> Iterator[str]:
    """一份站点快照里引用的图片 / 预告原网址 (列表, 或 ``extrafanart_urls`` 那样按站分组的字典)."""
    for key in _SNAPSHOT_URL_KEYS:
        value = snapshot.get(key)
        groups = value.values() if isinstance(value, Mapping) else [value]
        for group in groups:
            if isinstance(group, list):
                yield from (u for u in group if isinstance(u, str) and u)


def sites_from_raw(raw: Mapping[str, Any] | None) -> ResourceSites:
    """从库里存的各站快照 (``Metadata.raw``: 站键 -> 快照) 得出 ``{网址: 站键}``: 整理时没有刮削结果里的 ``item_sources``, 退而用这个.

    同一网址几个站都引用时取先出现的 (与 ``ResourceSites.build`` 的 ``setdefault`` 同一口径); 看不出站的网址不登记."""
    sites: dict[str, str] = {}
    for site_key, snapshot in (raw or {}).items():
        if isinstance(snapshot, Mapping):
            for url in snapshot_resource_urls(snapshot):
                sites.setdefault(url, str(site_key))
    return ResourceSites(sites)


@dataclass(frozen=True)
class ResourceContext:
    subject_kind: str | None = None
    subject_key: str | None = None
    metadata_id: int | None = None
    actor_id: int | None = None
    task_id: int | None = None
    sites: ResourceSites = field(default_factory=ResourceSites)


_ctx: ContextVar[ResourceContext | None] = ContextVar("resource_fetch_context", default=None)


@contextmanager
def resource_context(
    *,
    subject_kind: str,
    subject_key: str,
    metadata_id: int | None = None,
    actor_id: int | None = None,
    task_id: int | None = None,
    sites: ResourceSites | None = None,
) -> Generator[ResourceContext]:
    ctx = ResourceContext(subject_kind, subject_key, metadata_id, actor_id, task_id, sites or ResourceSites())
    token = _ctx.set(ctx)
    try:
        yield ctx
    finally:
        _ctx.reset(token)


def current_context() -> ResourceContext | None:
    return _ctx.get()


async def note_resource_fetch(url: str, outcome: str, **fields: Any) -> None:
    """把一次下载 / 核对结果写进来源库 (``resource_fetches``). 任何失败只记 error, 不抛 (不能影响取图)."""
    store = runtime.get_store()
    if store is None or not url or url.startswith("derived:"):
        return
    try:
        with failures.watch("resource_note", "下载观测没记进来源库"):
            ctx = _ctx.get()
            values: dict[str, Any] = dict(fields)
            if (exit_name := take_exit(url)) is not None:  # (fork) 出口名记在 detail 里, 不改表
                values["detail"] = {**(values.get("detail") or {}), "exit": exit_name}
            if ctx is not None:
                values.setdefault("subject_kind", ctx.subject_kind)
                values.setdefault("subject_key", ctx.subject_key)
                values.setdefault("metadata_id", ctx.metadata_id)
                values.setdefault("actor_id", ctx.actor_id)
                values.setdefault("site_key", ctx.sites.site_of(url))
            if values.get("task_id") is None:
                values["task_id"] = ctx.task_id if ctx is not None and ctx.task_id is not None else get_task_id()
            await store.record_resource_fetch(url=url, outcome=outcome, **values)
    except Exception:
        logger.error("resource fetch note failed", url=url, outcome=outcome, exc_info=True)


async def latest_fetch(url: str) -> dict[str, Any] | None:  # (fork) 下架片剧照存档兜底的负缓存
    """这个网址当前那条 GET 观测 (``outcome`` / ``fetched_at`` / ``detail``); 没有记录、没启用来源库为 ``None``."""
    store = runtime.get_store()
    if store is None or not url:
        return None
    return await store.latest_resource_fetch(url)


async def fetch_history(url: str) -> list[dict[str, Any]]:
    """(fork) 这个网址历次的 GET 观测, 旧的在前 (``media/fetch_backoff.py`` 用); 读不出、没启用来源库为空 (即照常下载)."""
    store = runtime.get_store()
    if store is None or not url:
        return []
    try:
        return await store.resource_fetch_history(url)
    except Exception as exc:
        failures.note("sources_read", "来源库一直读不出", exc)  # (fork)
        logger.warning("resource fetch history lookup failed", url=url, exc_info=True)
        return []


async def inherited_kind(url: str) -> str | None:
    """这个网址最近一条 GET 观测的 ``kind``: 取回原图 (不再知道当初是海报还是预告) 的记录沿用它; 没有记录、没启用来源库为 ``None``."""
    store = runtime.get_store()
    if store is None or not url or url.startswith("derived:"):
        return None
    return await store.latest_resource_kind(url)

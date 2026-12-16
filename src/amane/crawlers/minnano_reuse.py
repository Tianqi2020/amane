"""(fork) みんなのAV 已抓过的演员页不再重抓.

www.minnano-av.com 的演员页 (``actress<数字>.html``) 有两处在抓: 演员资料来源 (``MinnanoActorCrawler``) 与作品兜底来源
(``MinnanoFilmCrawler``, 经女优页的「おすすめ」列表找作品页). 同一主机一道门, 每 6 秒一次; 兜底来源每部片未命中也要花最多 3 次请求
(搜索 + 女优页 + 作品页), 而它搜的女优页和演员刮削抓的是同一种页面. 这里把已有的记录接给兜底来源:

1. 按名字 (展示名或别名) 找库里的演员, 取 ``Actor.raw['minnano']`` 里记的演员页网址;
2. 该演员当前快照留存的页面原文 (演员刮削时存进第一层, 见 ``handlers/actor_scrape.py``) 在有效期内就直接用, 不发请求;
3. 没有留存 (或过期) 但网址已知: 只取演员页, 跳过搜索;
4. 兜底来源自己取过的演员页放进一份进程内的小缓存 (同一位演员出演的几部片共用一页).

计数写进日志 (``minnano reuse``): ``page_reuse`` 复用留存页 / 缓存页次数, ``url_reuse`` 只复用网址次数, ``saved_requests`` 估计少发的请求数
(留存页 = 少搜索 + 少取演员页 = 2; 只复用网址 = 少一次搜索 = 1; 搜索精确命中时站点直接给演员页, 实际少的可能更少, 所以是上限估计).
设置 ``scraping.minnano_film_page_reuse_days`` = 0 时整个对象不建, 走原来的流程.
"""

from __future__ import annotations

import re
import time
from collections import OrderedDict
from dataclasses import dataclass
from datetime import UTC, datetime
from typing import TYPE_CHECKING, Any

import structlog

from ..sources import runtime as sources_runtime

if TYPE_CHECKING:
    from collections.abc import Mapping

    from ..db.repository import Repository

logger = structlog.get_logger("amane.crawlers.minnano_reuse")

SITE_KEY = "minnano"
"""演员资料来源在 ``Actor.raw`` 与第一层里的站点键."""

_ACTRESS_URL = re.compile(r"^https?://www\.minnano-av\.com/actress\d+\.html$", re.IGNORECASE)
_MEMORY_PAGES = 128
"""进程内缓存的页数上限 (LRU); 一页约几十到两百 KB."""
_MAX_ACTORS_PER_NAME = 4
"""一个名字最多看几位库内同名演员 (再多说明名字太泛, 不按库里的记录走)."""


def known_minnano_url(raw: Mapping[str, Any] | None) -> str | None:
    """``Actor.raw`` 里 minnano 快照记的演员页网址 (``source_url``, 其次 ``provider_ids``); 不是演员页的形态返回 ``None``."""
    snapshot = (raw or {}).get(SITE_KEY)
    if not isinstance(snapshot, dict):
        return None
    ids = snapshot.get("provider_ids")
    candidates = [snapshot.get("source_url"), ids.get(SITE_KEY) if isinstance(ids, dict) else None]
    for url in candidates:
        if isinstance(url, str):
            clean = url.split("?", 1)[0].split("#", 1)[0].strip()
            if _ACTRESS_URL.match(clean):
                return clean
    return None


@dataclass(frozen=True)
class KnownActress:
    """库里已知的 minnano 演员页: 网址与对应的演员 id (按它找留存页面)."""

    url: str
    actor_id: int | None


@dataclass(frozen=True)
class ReusedPage:
    text: str
    fetched_at: datetime


class MinnanoReuse:
    """兜底来源用的复用入口; 会话级对象由 ``CrawlerFactory`` 持有 (热重载时随工厂重建, 计数从零开始)."""

    def __init__(self, repo: Repository, *, days: int) -> None:
        self._repo = repo
        self.days = days
        self._memory: OrderedDict[str, tuple[float, str, datetime]] = OrderedDict()
        self.page_reuse = 0
        self.url_reuse = 0
        self.saved_requests = 0

    @property
    def enabled(self) -> bool:
        return self.days > 0

    async def known(self, name: str) -> list[KnownActress]:
        """名字 (展示名或别名) 对应的库内演员里, 已记有 minnano 演员页网址的; 同一网址只列一次."""
        try:
            actors = await self._repo.find_actors_like_name(name)
        except Exception:
            logger.warning("minnano reuse: actor lookup failed", exc_info=True)
            return []
        if not actors or len(actors) > _MAX_ACTORS_PER_NAME:
            return []
        out: dict[str, KnownActress] = {}
        for actor in actors:
            url = known_minnano_url(actor.raw)
            if url is not None and url not in out:
                out[url] = KnownActress(url=url, actor_id=actor.id)
        return list(out.values())

    async def stored_page(self, known: KnownActress) -> ReusedPage | None:
        """有效期内的页面原文: 先看进程内缓存, 再看第一层留存; 没有或过期返回 ``None``."""
        cached = self._memory.get(known.url)
        if cached is not None:
            stamp, text, fetched_at = cached
            if time.monotonic() - stamp <= self.days * 86400:
                self._memory.move_to_end(known.url)
                return ReusedPage(text, fetched_at)
            del self._memory[known.url]
        store = sources_runtime.get_store()
        if store is None or known.actor_id is None:
            return None
        found = await store.stored_detail_page(
            subject_kind="actor", subject_key=str(known.actor_id), site_key=SITE_KEY, detail_url=known.url
        )
        if found is None:
            return None
        body, fetched_at = found
        if fetched_at.tzinfo is None:
            fetched_at = fetched_at.replace(tzinfo=UTC)
        if (datetime.now(UTC) - fetched_at).total_seconds() > self.days * 86400:
            return None
        return ReusedPage(body.decode("utf-8", errors="replace"), fetched_at)

    def remember(self, url: str, text: str) -> None:
        """兜底来源自己取到的演员页放进缓存 (同一位演员的几部片共用)."""
        self._memory[url] = (time.monotonic(), text, datetime.now(UTC))
        self._memory.move_to_end(url)
        while len(self._memory) > _MEMORY_PAGES:
            self._memory.popitem(last=False)

    def note_page_reuse(self, *, url: str, number: str, found: bool) -> None:
        self.page_reuse += 1
        self.saved_requests += 2
        self._log("page", url=url, number=number, listed=found)

    def note_url_reuse(self, *, url: str, number: str) -> None:
        self.url_reuse += 1
        self.saved_requests += 1
        self._log("url", url=url, number=number)

    def _log(self, kind: str, **fields: object) -> None:
        logger.info(
            "minnano reuse",
            kind=kind,
            page_reuse=self.page_reuse,
            url_reuse=self.url_reuse,
            saved_requests=self.saved_requests,
            **fields,
        )

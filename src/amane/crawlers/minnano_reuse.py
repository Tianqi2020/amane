"""(fork) みんなのAV 已抓过的演员页不再重抓.

www.minnano-av.com 的演员页 (``actress<数字>.html``) 有两处在抓: 演员资料来源 (``MinnanoActorCrawler``) 与作品兜底来源
(``MinnanoFilmCrawler``, 经女优页的「おすすめ」列表找作品页). 同一主机一道门, 每 6 秒一次; 兜底来源每部片未命中也要最多 3 次请求
(搜索 + 女优页 + 作品页), 而它搜的女优页和演员刮削抓的是同一种页面. 这里把已有的记录接给兜底来源:

1. 按名字 (展示名或别名) 找库里的演员, **只认身份判定为 accepted 的 minnano 记录** (held / suspect / foreign 的页面可能是别人的),
   取 ``Actor.raw['minnano']`` 里记的演员页网址;
2. 该演员当前快照留存的页面原文 (演员刮削时存进第一层, 见 ``handlers/actor_scrape.py``) 在有效期内就直接用, 不发请求. 有效期按快照
   **最后一次观测** 的时刻算 (含 ``snapshot_seen``: 内容没变 = 资料没变, 作品列表就没变);
3. 没有留存 (或过期) 但网址已知: 只取演员页. 搜索几乎总是精确命中、应答就是演员页 (抽样 400/400), 所以这一步省不下请求,
   只是不依赖搜索结果的挑选;
4. 兜底来源自己取过的演员页放进一份进程内的小缓存 (12 小时), 同一位演员出演的几部片共用.

新片不拿旧页判未命中: 片的发售日不早于「页面观测时刻 − 7 天」时页面可能还没列到它, 调用方改取实时页 (``MinnanoFilmCrawler._by_known``).

计数写进日志 (``minnano reuse``): ``page_reuse`` 复用留存 / 缓存页次数, ``url_reuse`` 只复用网址次数, ``saved_requests`` 少发的请求数
(复用页面 = 少搜索这一次 = 1; 只复用网址 = 0). 设置 ``scraping.minnano_film_page_reuse_days`` = 0 时整个对象不建, 走原来的流程.
"""

from __future__ import annotations

import re
from collections import OrderedDict
from dataclasses import dataclass
from datetime import UTC, date, datetime, timedelta
from typing import TYPE_CHECKING, Any

import structlog
from parsel import Selector

from ..sources import runtime as sources_runtime

if TYPE_CHECKING:
    from collections.abc import Mapping, Sequence

    from ..db.repository import Repository

logger = structlog.get_logger("amane.crawlers.minnano_reuse")

SITE_KEY = "minnano"
"""演员资料来源在 ``Actor.raw`` 与第一层里的站点键."""

_ACTRESS_URL = re.compile(r"^https?://www\.minnano-av\.com/actress\d+\.html$", re.IGNORECASE)
_MEMORY_PAGES = 128
_MEMORY_TTL = timedelta(hours=12)
"""进程内缓存的有效期 (与设置的天数无关: 缓存里的页是本进程刚取的, 只用来合并同一位演员的几部片)."""
NEW_RELEASE_MARGIN = timedelta(days=7)
"""片的发售日不早于「页面观测时刻 − 这段时间」就不拿这页判未命中 (页面可能还没列到新片)."""
_PROFILE_MARK = "act-profile"
REUSED_MISS_DETAIL = "not_found_reused"
"""靠留存页 / 缓存页判的未命中、且这部片**完全没发请求**的 ``SourceError.detail``; 第一层 fetch_attempts 的 reason 据此记 ``not_found_reused``
(只要有一位演员实时搜索 / 取过页, 就是普通的 not_found)."""
FRESH_PAGE_AGE = timedelta(days=1)
"""观测不超过这么久的页 (含进程缓存) 不做「新片 − 7 天」判断: 同一位演员的第二部新片不必再取一次实时页."""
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


def is_profile_page(text: str) -> bool:
    """是演员页 (有 ``div.act-profile``): 作品卡片为 0 张的演员页也是有效页 (约 18% 的演员页没有「おすすめ」卡片)."""
    return _PROFILE_MARK in text and bool(Selector(text=text).css("div.act-profile").get())


def too_new_for_page(releases: Sequence[str | None], observed_at: datetime) -> bool:
    """片的发售日 (任一个) 不早于页面观测时刻 − 7 天: 页面可能还没列到它. 发售日都读不出来时视为不新 (照常用页面)."""
    if datetime.now(UTC) - observed_at <= FRESH_PAGE_AGE:
        return False
    cutoff = (observed_at - NEW_RELEASE_MARGIN).date()
    for value in releases:
        if not value:
            continue
        try:
            released = date.fromisoformat(value.strip()[:10])
        except ValueError:
            continue
        if released >= cutoff:
            return True
    return False


@dataclass(frozen=True)
class KnownActress:
    """库里已知的 minnano 演员页: 网址与对应的演员 id (按它找留存页面)."""

    url: str
    actor_id: int | None


@dataclass(frozen=True)
class ReusedPage:
    text: str
    observed_at: datetime
    """页面对应的资料最后一次被观测的时刻 (有效期与新片判断都按它算)."""


class MinnanoReuse:
    """兜底来源用的复用入口; 会话级对象由 ``CrawlerFactory`` 持有 (热重载时随工厂重建, 计数从零开始)."""

    def __init__(self, repo: Repository, *, days: int) -> None:
        self._repo = repo
        self.days = days
        self._memory: OrderedDict[str, tuple[datetime, str]] = OrderedDict()
        self.page_reuse = 0
        self.url_reuse = 0
        self.saved_requests = 0

    @property
    def enabled(self) -> bool:
        return self.days > 0

    async def known(self, name: str) -> list[KnownActress]:
        """名字 (展示名或别名) 对应的库内演员里, 已记有 minnano 演员页网址、且 minnano 的身份判定为 ``accepted`` 的; 同一网址只列一次."""
        try:
            actors = await self._repo.find_actors_like_name(name)
            if not actors or len(actors) > _MAX_ACTORS_PER_NAME:
                return []
            out: dict[str, KnownActress] = {}
            for actor in actors:
                url = known_minnano_url(actor.raw)
                if url is None or url in out or actor.id is None:
                    continue
                records = await self._repo.list_actor_identity_records(actor.id)
                if any(r.site == SITE_KEY and r.status == "accepted" for r in records):
                    out[url] = KnownActress(url=url, actor_id=actor.id)
        except Exception:
            logger.warning("minnano reuse: actor lookup failed", exc_info=True)
            return []
        return list(out.values())

    async def stored_page(self, known: KnownActress) -> ReusedPage | None:
        """有效期内的页面原文: 进程内缓存 (12 小时) 与第一层留存 (设置的天数, 按快照最后一次观测算) 里观测时刻较晚的那份; 没有返回 ``None``."""
        now = datetime.now(UTC)
        best: ReusedPage | None = None
        cached = self._memory.get(known.url)
        if cached is not None:
            if now - cached[0] <= _MEMORY_TTL:
                self._memory.move_to_end(known.url)
                best = ReusedPage(cached[1], cached[0])
            else:
                del self._memory[known.url]
        store = sources_runtime.get_store()
        if store is not None and known.actor_id is not None:
            found = await store.stored_detail_page(
                subject_kind="actor", subject_key=str(known.actor_id), site_key=SITE_KEY, detail_url=known.url
            )
            if found is not None:
                body, observed = found
                if observed.tzinfo is None:
                    observed = observed.replace(tzinfo=UTC)
                if now - observed <= timedelta(days=self.days) and (best is None or observed > best.observed_at):
                    best = ReusedPage(body.decode("utf-8", errors="replace"), observed)  # 来源库的页较新: 以它为准
        return best

    def remember(self, url: str, text: str) -> None:
        """兜底来源自己取到的演员页放进缓存 (同一位演员的几部片共用)."""
        self._memory[url] = (datetime.now(UTC), text)
        self._memory.move_to_end(url)
        while len(self._memory) > _MEMORY_PAGES:
            self._memory.popitem(last=False)

    def note_page_reuse(self, *, url: str, number: str, found: bool) -> None:
        self.page_reuse += 1
        self.saved_requests += 1  # 少一次搜索 (精确命中时搜索应答就是演员页, 所以演员页本身不另算)
        self._log("page", url=url, number=number, listed=found)

    def note_url_reuse(self, *, url: str, number: str) -> None:
        self.url_reuse += 1  # 只复用网址: 取演员页还是一次请求, 不省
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

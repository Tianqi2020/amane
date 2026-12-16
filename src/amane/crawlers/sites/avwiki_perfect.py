"""AV女優パーフェクトWiki (seesaawiki.jp/av_video/) 按品番查: 兜底来源 (第三段), 只补出演者; 与演员资料来源 (``crawlers/actor/sites/avwiki_perfect``) 同一 ``SiteName``.

这个 wiki 的用途是「查素人系作品里没有署名的女优」: MGS 系素人厂牌 (シロウトTV / ナンパTV / ラグジュTV / ARA ...) 各有一页, 页内一张
``IMG/ID | TITLE/ACTRESS/DATE`` 表列出该厂牌**最近约 400~500 部** (实测 SIRO-5328~5728、200GANA-3054~3463、259LUXU-1392~1892、261ARA-179~587, 更早的不在页上)
的品番 (MGS 全码, 如 ``261ARA-587``)、标题、「AV女優名：…」与配信日; 个别厂牌另有系列页 (「マジ軟派、初撮。」「募集ちゃん〜」), 范围不同、可补页.

**为什么不用站内检索** (任务原本想按品番检索): 站内检索是 ``/av_video/search?keywords=…`` (表单 GET), 而该主机的 robots.txt 写着 ``Disallow: /*search?``
(同 sougouwiki 一样明令禁止), 站点另禁 ``/*/l/`` (页面一览)、``/wiki/`` 等. 本来源遵守 robots, **不使用站内检索, 只取 ``/d/`` 页**;
代价是只能查「品番前缀 → 厂牌页」对应表 (``LABEL_PAGES``) 里的厂牌, 且只覆盖该页上的近期作品, 其余返回 ``None`` (见 docs/dev/crawlers.md 的限制说明).
对应表里的页名与前缀都来自 2026-12-15 实测的真实页面 (每页取到的品番前缀数量见测试); 表里没有的前缀不发请求.

演员名的确定性: 编辑者没有把握的名字套黄底并带「?」标记, 完全不明写「？？？」; 这些**不产出**, 整行都不确定就当没有演员 (返回 ``None``), 规则见
``actor/sites/avwiki_perfect.parse_works``. 命中必须是页面品番与查询番号相等 (``select_number_index``: 精确优先, 只差开头数字段段的候选唯一时才取), 不回退首条.
有参照演员 (前序聚合结果里的非男优) 且厂牌页没命中 / 前缀不在表里时, 另取参照演员的演员页 ``/d/<演员名>`` (最多 ``MAX_ACTORS`` 位), 页内作品表列出本番号才算命中, 产出该行全体确定出演者.
每部最多 ``MAX_REQUESTS`` 次请求 (含演员页); 同主机请求 (含 sougouwiki 两个来源与演员资料来源) 经主机门合计不快于每 3 秒一次; 进程内缓存已解析的页面 (1 小时).
"""

from __future__ import annotations

import time
from dataclasses import dataclass
from typing import override

from parsel import Selector

from ...enums import ActorGender, MetadataField, SiteName
from ...net.errors import FailureReason, RequestError
from ...parsing.file_info import ContentType
from ...plugins.models import SourceTrait
from ..actor.sites.avwiki_perfect import WIKI_PATH, WikiWork, actor_page_works, film_number, page_url, parse_works
from ..base import Crawler, CrawlerProfile
from ..http import CapturedPage, capture_detail, replay_captured
from ..models import FetchOptions, FilmActor, MediaMetadata, SearchQuery
from ..parsing import is_same_name, prefix_digits, select_number_index
from ..seesaawiki import encode_page_name, get_wiki_html

MAX_REQUESTS = 3
"""每部最多请求次数 (厂牌页 / 系列页与演员页合计, 同 sougouwiki_film)."""
MAX_ACTORS = 2
"""最多试几位参照演员的演员页 (每位 1 次请求; 与厂牌页 / 系列页共用 ``MAX_REQUESTS``)."""
CACHE_TTL = 3600.0

LABEL_PAGES: dict[str, tuple[str, ...]] = {
    # 前缀 (大写字母, 不含 MGS 开头的数字段) → 该厂牌在 wiki 里的页名, 先厂牌页后系列页. 页名与前缀都取自 2026-12-15 的实测页面.
    # 只收页上确有该前缀、且出演者多数写了确定名字的厂牌 (「S-CUTE Premire」页 44 部全是「？？？」, 没有收).
    "SIRO": ("シロウトTV",),
    "GANA": ("ナンパTV", "マジ軟派、初撮。"),
    "LUXU": ("ラグジュTV",),
    "ARA": ("ARA", "募集ちゃん 〜求む。一般素人女性〜"),
    "DCV": ("ドキュメンTV",),
    "MIUM": ("プレステージプレミアム(PRESTIGE PREMIUM)",),
    "JAC": ("Jackson",),
    "JNT": ("Jackson",),
    "ION": ("ION イイ女を寝取りたい",),
    "SCUTE": ("S-CUTE",),
    "GOJU": ("五十路ん",),
    "CPDE": ("最強属性",),
}

_CACHE: dict[str, tuple[float, list[WikiWork], list[CapturedPage]]] = {}
_ACTOR_CACHE: dict[str, tuple[float, float, tuple[str | None, list[WikiWork]], list[CapturedPage]]] = {}
"""(fork) 演员页缓存: 页地址 → (写入时刻, 有效秒数, 解析结果, 当初截到的页面; 命中时靠它把原文放回当前截取). 键是演员名, 数量不设上限会越积越多, 见 ``_actor_cache_put``."""
ACTOR_CACHE_MAX = 256
"""演员页缓存最多这么多条; 超出先清过期项, 还超就丢最早写入的."""
ACTOR_NOT_FOUND_TTL = 600.0
"""演员页 404 的缓存秒数 (短于正常页的 ``CACHE_TTL``): 同一批影片反复问同一个查无此页的艺名不再逐次请求, 站点补页后也很快能取到."""


def _actor_cache_put(url: str, value: tuple[str | None, list[WikiWork]], ttl: float, pages: list[CapturedPage]) -> None:
    """(fork) 写演员页缓存并限制条数: 先清过期项, 仍超过 ``ACTOR_CACHE_MAX`` 就丢最早写入的."""
    now = time.monotonic()
    for key in [k for k, (at, life, _, _p) in _ACTOR_CACHE.items() if now - at >= life]:
        del _ACTOR_CACHE[key]
    _ACTOR_CACHE.pop(url, None)
    _ACTOR_CACHE[url] = (now, ttl, value, pages)
    while len(_ACTOR_CACHE) > ACTOR_CACHE_MAX:
        del _ACTOR_CACHE[next(iter(_ACTOR_CACHE))]


PAGE_CACHE_MAX = 128
"""作品页缓存 (每条带当初截到的页面原文) 最多这么多条; 写入时先清过期项, 还超就丢最早写入的."""


def _cache_put(url: str, works: list[WikiWork], pages: list[CapturedPage]) -> None:
    """写作品页缓存并限制条数 (同 ``_actor_cache_put``)."""
    now = time.monotonic()
    for key in [k for k, (at, _w, _p) in _CACHE.items() if now - at >= CACHE_TTL]:
        del _CACHE[key]
    _CACHE.pop(url, None)
    _CACHE[url] = (now, works, pages)
    while len(_CACHE) > PAGE_CACHE_MAX:
        del _CACHE[next(iter(_CACHE))]


def clear_cache() -> None:
    _CACHE.clear()
    _ACTOR_CACHE.clear()


@dataclass
class _Budget:
    left: int

    def spend(self) -> None:
        self.left -= 1


def label_of(number: str) -> str | None:
    """番号 → 前缀 (大写字母; 开头数字段与短横线不计); 形态不符返回 ``None``."""
    parts = prefix_digits(number)
    return parts[0] if parts is not None else None


def _reference_actors(query: SearchQuery) -> list[str]:
    """前序聚合结果里的非男优演员名 (去重保序), 同 sougouwiki_film 读参照的方式."""
    reference = query.partial_result
    names = [a.name for a in (reference.actors if reference else ()) if a.name and a.gender != ActorGender.MALE]
    return list(dict.fromkeys(names))


def pages_for(number: str) -> tuple[str, ...]:
    label = label_of(number)
    return LABEL_PAGES.get(label, ()) if label is not None else ()


def pick_work(works: list[WikiWork], number: str) -> WikiWork | None:
    """页面品番与查询番号同一部者; 精确优先, 只差开头数字段且唯一才取, 否则 ``None``."""
    index = select_number_index([film_number(w.number) for w in works], number)
    return works[index] if index is not None else None


class AvWikiPerfectFilmCrawler(Crawler):
    """兜底来源: 不进字段链, 只在第三段由引擎按需请求, 结果还要过身份核对才补空字段."""

    @classmethod
    def profile(cls) -> CrawlerProfile:
        return CrawlerProfile(
            name=SiteName.AVWIKI_PERFECT,
            base_url="https://seesaawiki.jp",
            traits=frozenset({SourceTrait.RESCUE}),
            rescue_fields=frozenset({MetadataField.ACTORS}),
        )

    @override
    def accepts(self, query: SearchQuery) -> bool:
        if query.content_type not in (None, ContentType.CENSORED, ContentType.AMATEUR):
            return False
        return bool(pages_for(query.number)) or (label_of(query.number) is not None and bool(_reference_actors(query)))

    @override
    async def fetch(self, query: SearchQuery, options: FetchOptions | None = None) -> MediaMetadata | None:
        # 详情阶段截取 (见 ``crawlers.http.capture_detail``).
        with capture_detail():
            budget = _Budget(MAX_REQUESTS)
            found = await self._by_label(query.number, budget)
            if found is None:
                found = await self._by_actor(query.number, _reference_actors(query)[:MAX_ACTORS], budget)
            return found

    async def _by_label(self, number: str, budget: _Budget) -> MediaMetadata | None:
        """路径 A: 厂牌页, 其次系列页 (前缀在 ``LABEL_PAGES`` 里才发请求)."""
        for name in pages_for(number):
            if budget.left <= 0:
                break
            encoded = encode_page_name(name)
            if encoded is None:
                continue
            url = f"{self.base_url}{WIKI_PATH}{encoded}"
            works = await self._works(url, budget)
            work = pick_work(works, number) if works is not None else None
            if work is not None and work.cast:
                return self._metadata(work, url)
        return None

    async def _by_actor(self, number: str, names: list[str], budget: _Budget) -> MediaMetadata | None:
        """路径 B (有参照演员时, 前缀不在表里或厂牌页没找到): 参照演员的演员页, 页内作品表**必须列出本番号**才算命中.

        同名不同人的页面不会列出它; 页面「名前」要与演员名相同, 该行确定的出演者里也要有这位演员 (她在这一行被标成不确定就不信).
        命中产出这一行的全部确定出演者 (用来补漏掉的共演).
        """
        for name in names:
            if budget.left <= 0:
                break
            url = page_url(self.base_url, name)
            if url is None:
                continue
            page_name, works = await self._actor_works(url, budget)
            if page_name is None or not is_same_name(page_name, name):
                continue
            # 同一部在各小节 (FANZA / MGS ...) 可能出现多行: 取有确定演员且含这位演员的一行.
            candidates = [w for w in works if any(is_same_name(c, name) for c in w.cast)]
            work = pick_work(candidates, number)
            if work is not None:
                return self._metadata(work, url)
        return None

    @override
    async def _search(self, query: SearchQuery, options: FetchOptions | None = None) -> str | None:
        return None

    @override
    async def _scrape(self, url: str, options: FetchOptions | None = None) -> MediaMetadata | None:
        return None

    def _metadata(self, work: WikiWork, url: str) -> MediaMetadata:
        return MediaMetadata(
            number=work.number,
            title=work.title or None,
            actors=[FilmActor(name=name, gender=ActorGender.UNKNOWN) for name in work.cast],
            release=work.date,
            release_digital=work.date,
            source_url=url,
        )

    async def _actor_works(self, url: str, budget: _Budget) -> tuple[str | None, list[WikiWork]]:
        """取一页演员页并解析; 404 / 不是演员页给 ``(None, [])``. 缓存命中不扣额度."""
        cached = _ACTOR_CACHE.get(url)
        if cached is not None and time.monotonic() - cached[0] < cached[1]:
            replay_captured(cached[3], reused="process_cache")
            return cached[2]
        budget.spend()
        with capture_detail() as capture:  # 内层: 记下这一页并入外层; 缓存里留一份, 命中时放回
            try:
                text = await get_wiki_html(self.client, url, cookies=self.cookies)
            except RequestError as exc:
                if exc.reason is FailureReason.NOT_FOUND:
                    _actor_cache_put(url, (None, []), ACTOR_NOT_FOUND_TTL, list(capture.pages))  # (fork) 404 也短期缓存
                    return None, []
                raise
        parsed = actor_page_works(text)
        _actor_cache_put(url, parsed, CACHE_TTL, list(capture.pages))  # (fork)
        return parsed

    async def _works(self, url: str, budget: _Budget) -> list[WikiWork] | None:
        """取一页并解析作品行; 404 返回 ``None``. 缓存命中不扣额度."""
        cached = _CACHE.get(url)
        if cached is not None and time.monotonic() - cached[0] < CACHE_TTL:
            replay_captured(cached[2], reused="process_cache")
            return cached[1]
        budget.spend()
        with capture_detail() as capture:
            try:
                text = await get_wiki_html(self.client, url, cookies=self.cookies)
            except RequestError as exc:
                if exc.reason is FailureReason.NOT_FOUND:
                    return None
                raise
        works = parse_works(Selector(text=text))
        _cache_put(url, works, list(capture.pages))
        return works

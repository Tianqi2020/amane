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
每部最多 ``MAX_REQUESTS`` 次请求; 同主机请求 (含 sougouwiki 两个来源与演员资料来源) 经主机门合计不快于每 3 秒一次; 进程内缓存已解析的页面 (1 小时).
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
from ..actor.sites.avwiki_perfect import WIKI_PATH, WikiWork, parse_works
from ..base import Crawler, CrawlerProfile
from ..http import capture_detail
from ..models import FetchOptions, FilmActor, MediaMetadata, SearchQuery
from ..parsing import prefix_digits, select_number_index
from ..seesaawiki import encode_page_name, get_wiki_html

MAX_REQUESTS = 2
"""每部最多请求次数 (厂牌页, 其次系列页)."""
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

_CACHE: dict[str, tuple[float, list[WikiWork]]] = {}


def clear_cache() -> None:
    _CACHE.clear()


@dataclass
class _Budget:
    left: int

    def spend(self) -> None:
        self.left -= 1


def label_of(number: str) -> str | None:
    """番号 → 前缀 (大写字母; 开头数字段与短横线不计); 形态不符返回 ``None``."""
    parts = prefix_digits(number)
    return parts[0] if parts is not None else None


def pages_for(number: str) -> tuple[str, ...]:
    label = label_of(number)
    return LABEL_PAGES.get(label, ()) if label is not None else ()


def pick_work(works: list[WikiWork], number: str) -> WikiWork | None:
    """页面品番与查询番号同一部者; 精确优先, 只差开头数字段且唯一才取, 否则 ``None``."""
    index = select_number_index([w.number for w in works], number)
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
        return bool(pages_for(query.number))

    @override
    async def fetch(self, query: SearchQuery, options: FetchOptions | None = None) -> MediaMetadata | None:
        # 详情阶段截取 (见 ``crawlers.http.capture_detail``).
        with capture_detail():
            budget = _Budget(MAX_REQUESTS)
            for name in pages_for(query.number):
                if budget.left <= 0:
                    break
                encoded = encode_page_name(name)
                if encoded is None:
                    continue
                url = f"{self.base_url}{WIKI_PATH}{encoded}"
                works = await self._works(url, budget)
                work = pick_work(works, query.number) if works is not None else None
                if work is not None and work.cast:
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

    async def _works(self, url: str, budget: _Budget) -> list[WikiWork] | None:
        """取一页并解析作品行; 404 返回 ``None``. 缓存命中不扣额度."""
        cached = _CACHE.get(url)
        if cached is not None and time.monotonic() - cached[0] < CACHE_TTL:
            return cached[1]
        budget.spend()
        try:
            text = await get_wiki_html(self.client, url, cookies=self.cookies)
        except RequestError as exc:
            if exc.reason is FailureReason.NOT_FOUND:
                return None
            raise
        works = parse_works(Selector(text=text))
        _CACHE[url] = (time.monotonic(), works)
        return works

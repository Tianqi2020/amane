"""オーロラプロジェクト・アネックス官网 aurora-pro.com.

年龄确认是两步会话 (同 giga): 请求入口 ``/-/index/p/answer_yes=1/`` 会下发 ``apse`` 会话, 但第一次下发的会话还没被
确认, 带着它再请求一次入口才返回首页, 之后商品页才是正文; 否则商品页是年龄页 (状态码仍是 200, ``<title>`` 含「年齢確認」).
cookie 按 host 落进出站通道, 后续请求自动带上. 会话是站点侧的一份状态, 本站请求因此串行.

详情 ``/shop/-/product/p/goods_id=<大写品番带横杠>/``. 不存在的品番回 200, 页面是「実行に失敗しました」, 没有 ``h1.pro_title``.
字段: 出演女優 / 作品番号 / 監督 / 収録時間 / 発売日 / ジャンル / 作品紹介. 封面 ``rsc.aurora-pro.com/rsc/imgs/pkg/<小写>/
<小写>_open_xl.jpg`` 是横版全封, 写 thumb. 不写 extrafanart (aurora 在主路由里排在 DMM 前, 写了会改掉这些片的剧照首选).

(fork) 下架片剧照兜底: 详情页 ``div.product_scene`` 里有官网场景图 (``/resource/product/scene/<小写>/<小写>_scene_fNN_full_m.jpg``,
实测 854x480; 2026-12-15 取 APNS-058 页有 13 张), 链接 (``rel="lightbox[...]"`` 的 ``href``) 写进快照的独立字段 ``scene_images``,
不进聚合; 只有别的剧照全部失效时, 刮削的「只补剧照」回合才取用 (见 ``aggregate/stills_rescue``).
"""

from __future__ import annotations

import asyncio
import re

from parsel import Selector

from ...enums import SiteName
from ...net.errors import FailureReason, SourceError
from ..base import Crawler, CrawlerProfile
from ..models import FetchOptions, MediaMetadata, SearchQuery, film_actors
from ..number_prefix_data import AURORA_PREFIXES
from ..parsing import extract_all_texts, extract_text, prefix_digits

_NUMBER = re.compile(r"^([A-Za-z]+)[\s_-]*(\d+)$")
#: 站点品番的数字至少 3 位 (``APNS-432``).
_DIGITS = 3
_AGE_GATE_ATTEMPTS = 2
_MINUTES = re.compile(r"\d+")


def page_number(number: str) -> str | None:
    """番号 → 站内写法 (大写, 带横杠, 数字补到 3 位); 形态不符返回 None."""
    match = _NUMBER.match(number.strip())
    if match is None:
        return None
    return f"{match.group(1).upper()}-{match.group(2).zfill(_DIGITS)}"


def _is_age_gate(text: str) -> bool:
    return "年齢確認" in (Selector(text=text).xpath("//title/text()").get() or "")


def _field(label: str) -> str:
    """作品データ ``<dt>标签</dt><dd>值</dd>`` 的 ``dd`` 路径."""
    return f'//div[@id="product_info"]//dt[normalize-space()="{label}"]/following-sibling::dd[1]'


class AuroraCrawler(Crawler):
    def __init__(self, client, config=None) -> None:
        super().__init__(client, config=config)
        # 同一时刻只允许一个请求在途: 会话是站点侧的状态, 并发领取会互相覆盖.
        self._lock = asyncio.Lock()
        self._confirmed = False

    @classmethod
    def profile(cls) -> CrawlerProfile:
        return CrawlerProfile(
            name=SiteName.AURORA,
            studio_official=True,
            base_url="https://www.aurora-pro.com",
            number_prefixes=AURORA_PREFIXES,
        )

    async def _search(self, query: SearchQuery, options: FetchOptions | None = None) -> str | None:
        number = page_number(query.number)
        if number is None:
            return None
        return f"{self.base_url}/shop/-/product/p/goods_id={number}/"

    async def _confirm_age(self) -> None:
        """两次请求入口: 第一次领会话, 第二次带着它换取确认. 只在 ``_get_html`` 的锁内调用."""
        for _ in range(_AGE_GATE_ATTEMPTS):
            # (fork) 经 get_html: 被 Cloudflare 质询时转浏览器 / 过盾 (浏览器里领不到会话时停在确认页, 按年龄确认失败上报).
            await self.client.get_html(f"{self.base_url}/-/index/p/answer_yes=1/", age_check=False)
        self._confirmed = True

    async def _get_html(self, url: str) -> str:
        async with self._lock:
            if not self._confirmed:
                await self._confirm_age()
            text = await self.client.get_html(url, age_check=False)  # (fork) 确认页由本站按标题自己认
            if not _is_age_gate(text):
                return text
            await self._confirm_age()
            retry = await self.client.get_html(url, age_check=False)
            if not _is_age_gate(retry):
                return retry
            raise SourceError(FailureReason.AGE_VERIFICATION, url=url, detail="年龄确认会话未被站点接受")

    async def _scrape(self, url: str, options: FetchOptions | None = None) -> MediaMetadata | None:
        html = Selector(text=await self._get_html(url))

        title = extract_text(html, '//h1[@class="pro_title"]//text()')
        if not title:
            return None
        # 作品番号栏是「<a>APNS</a>-432」, 文本节点分开, 拼起来再去空白.
        number = "".join(html.xpath(f"{_field('作品番号')}//li//text()").getall()).replace(" ", "").replace("　", "")
        if not number:
            return None
        # 站点可能把入参转到相近品番的另一部: 页面自报的作品番号须与地址一致.
        wanted = url.rsplit("=", 1)[-1].rstrip("/")
        if prefix_digits(number) != prefix_digits(wanted):
            self.logger.warning("number mismatch", wanted=wanted, found=number, url=url)
            return None

        release = extract_text(html, f"{_field('発売日')}/text()") or None
        runtime_match = _MINUTES.search(extract_text(html, f"{_field('収録時間')}/text()"))
        cover = extract_text(html, '//div[@id="product_pkg"]//img[@id="main_pkg"]/@src')
        plot = "\n".join(extract_all_texts(html, '//div[@id="product_exp"]//p//text()'))
        scenes = scene_images(html)  # (fork) 下架片剧照兜底

        return MediaMetadata(
            number=number.upper(),
            title=title,
            actors=film_actors(extract_all_texts(html, f"{_field('出演女優')}//a/text()")),
            studio="オーロラプロジェクト・アネックス",
            release=release,
            release_physical=release,
            runtime=int(runtime_match.group(0)) if runtime_match else None,
            tags=extract_all_texts(html, f"{_field('ジャンル')}//a/text()"),
            directors=extract_all_texts(html, f"{_field('監督')}//a/text()"),
            plot=plot or None,
            thumb_urls=[cover] if cover else [],
            scene_images=scenes,  # (fork) 下架片剧照兜底
            source_url=url,
        )


def scene_images(html: Selector) -> list[str]:
    """(fork) 官网场景图: ``div.product_scene`` 里灯箱链接的大图地址 (去重保序); 没有该区块为空."""
    links = html.xpath(
        '//div[contains(concat(" ", normalize-space(@class), " "), " product_scene ")]//a/@href'
    ).getall()
    return list(dict.fromkeys(u.strip() for u in links if "/resource/product/scene/" in u))

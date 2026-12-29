"""DMM 来源的图片候选地址与 cid → 番号.

分类目录改写、候选顺序与 cid 形态是 DMM 详情页与 r18 dump 共用的契约; 页面解析走 TOML 数据驱动.
"""

import gzip
import json
from pathlib import Path
from unittest.mock import AsyncMock, MagicMock

import pytest
from parsel import Selector

from amane.config import SiteConfig
from amane.crawlers.editions import EditionKind, EditionProduct
from amane.crawlers.http import HttpClient, RequestError, collect_details
from amane.crawlers.models import FileDuration, MediaMetadata, SearchHint, SearchQuery
from amane.crawlers.same_number import undecided_scope
from amane.crawlers.sites import dmm_api, dmm_editions
from amane.crawlers.sites.dmm import DmmCrawler, _dmm_release_date, _extrafanart_urls, _mono_url, _strip_cid_prefix
from amane.crawlers.sites.dmm_cdn import image_candidates, poster_candidates
from amane.net.errors import FailureKind, RequestFailure


@pytest.mark.parametrize(
    ("value", "expected"),
    [
        ("2026-10-22T15:00:00Z", "2026-10-23"),
        ("2025-12-31T15:00:00+00:00", "2026-01-01"),
        ("2023-10-19T01:00:00Z", "2023-10-19"),
        ("2026-10-23T00:00:00+09:00", "2026-10-23"),
        ("2026-10-22T23:00:00+08:00", "2026-10-22"),
        ("2026-10-23T00:00:00", "2026-10-23"),
        ("2026-10-23", "2026-10-23"),
        ("", None),
        ("2026-02-30T15:00:00Z", None),
    ],
)
def test_dmm_release_date(value: str, expected: str | None) -> None:
    assert _dmm_release_date(value) == expected


@pytest.mark.asyncio
@pytest.mark.parametrize(
    ("url", "response"),
    [
        (
            "https://video.dmm.co.jp/av/content/?id=snos00420",
            {"data": {"ppvContent": {"title": "SNOS-420", "deliveryStartDate": "2026-10-22T15:00:00Z"}}},
        ),
        (
            "https://tv.dmm.co.jp/detail/?content=ssis00497",
            {"data": {"fanzaTvPlus": {"content": {"title": "SSIS-497", "startDeliveryAt": "2026-10-22T15:00:00Z"}}}},
        ),
        (
            "https://tv.dmm.com/vod/detail/?seasonId=123",
            {"data": {"video": {"titleName": "DMM TV", "startPublicAt": "2026-10-22T15:00:00Z"}}},
        ),
    ],
)
async def test_graphql_release_dates_are_normalized(url: str, response: dict[str, object]) -> None:
    client = AsyncMock(spec=HttpClient)
    client.post_json.return_value = response
    metadata = await DmmCrawler(client)._scrape(url)
    assert metadata is not None
    assert metadata.release == "2026-10-23"


@pytest.mark.parametrize(
    ("image_url", "expected"),
    [
        (
            "https://pics.dmm.co.jp/mono/movie/adult/118abf295/118abf295pl.jpg",
            [
                "https://awsimgsrc.dmm.co.jp/pics_dig/mono/movie/118abf295/118abf295pl.jpg",
                "https://pics.dmm.co.jp/mono/movie/adult/118abf295/118abf295pl.jpg",
            ],
        ),
        (
            "https://pics.dmm.co.jp/mono/movie/118abf295r/118abf295rpl.jpg",
            [
                "https://awsimgsrc.dmm.co.jp/pics_dig/mono/movie/118abf295r/118abf295rpl.jpg",
                "https://pics.dmm.co.jp/mono/movie/118abf295r/118abf295rpl.jpg",
            ],
        ),
        (
            "https://pics.dmm.co.jp/mono/movie/japanese/n_617db0242/n_617db0242pl.jpg",
            [
                "https://awsimgsrc.dmm.co.jp/pics_dig/mono/movie/n_617db0242/n_617db0242pl.jpg",
                "https://pics.dmm.co.jp/mono/movie/japanese/n_617db0242/n_617db0242pl.jpg",
            ],
        ),
        (
            "https://pics.dmm.co.jp/digital/video/ssis00497/ssis00497pl.jpg",
            [
                "https://awsimgsrc.dmm.co.jp/pics_dig/digital/video/ssis00497/ssis00497pl.jpg",
                "https://pics.dmm.co.jp/digital/video/ssis00497/ssis00497pl.jpg",
            ],
        ),
        (
            "https://pics.dmm.co.jp/digital/amateur/ako254/ako254jp.jpg",
            [
                "https://awsimgsrc.dmm.co.jp/pics_dig/digital/amateur/ako254/ako254jp.jpg",
                "https://pics.dmm.co.jp/digital/amateur/ako254/ako254jp.jpg",
            ],
        ),
        (
            "https://pics.dmm.co.jp/digital/e-book/b044appnt00019/b044appnt00019pl.jpg",
            ["https://pics.dmm.co.jp/digital/e-book/b044appnt00019/b044appnt00019pl.jpg"],
        ),
        ("https://pics.dmm.co.jp/p/ms/top/pic_packing.jpg", ["https://pics.dmm.co.jp/p/ms/top/pic_packing.jpg"]),
        # 已在高清 CDN 上的地址不重复推导.
        (
            "https://awsimgsrc.dmm.co.jp/pics_dig/mono/movie/118abf295/118abf295pl.jpg",
            ["https://awsimgsrc.dmm.co.jp/pics_dig/mono/movie/118abf295/118abf295pl.jpg"],
        ),
        # 缩放查询串返回缩略图, 高清与标准地址都去掉.
        (
            "https://awsimgsrc.dmm.co.jp/pics_dig/digital/video/ssis00497/ssis00497pl.jpg?w=384&h=288&t=margin&f=webp",
            ["https://awsimgsrc.dmm.co.jp/pics_dig/digital/video/ssis00497/ssis00497pl.jpg"],
        ),
        (
            "https://pics.dmm.co.jp/mono/movie/adult/118abf295/118abf295pl.jpg?w=384&h=288",
            [
                "https://awsimgsrc.dmm.co.jp/pics_dig/mono/movie/118abf295/118abf295pl.jpg",
                "https://pics.dmm.co.jp/mono/movie/adult/118abf295/118abf295pl.jpg",
            ],
        ),
        ("https://javdb.com/cover.jpg", ["https://javdb.com/cover.jpg"]),
        # 段数不足的异常路径仍构造高清候选, 由下载期按序回退.
        (
            "https://pics.dmm.co.jp/mono/movie/broken.jpg",
            [
                "https://awsimgsrc.dmm.co.jp/pics_dig/mono/movie/broken.jpg",
                "https://pics.dmm.co.jp/mono/movie/broken.jpg",
            ],
        ),
    ],
)
def test_image_candidates(image_url: str, expected: list[str]) -> None:
    assert image_candidates(image_url) == expected


@pytest.mark.parametrize(
    ("cover_url", "expected"),
    [
        (
            "https://pics.dmm.co.jp/mono/movie/adult/118abf295/118abf295pl.jpg",
            ["https://awsimgsrc.dmm.co.jp/pics_dig/mono/movie/118abf295/118abf295ps.jpg"],
        ),
        # 没有 aws 副本的分类只剩 pics 的 147x200 预览小图: 不给候选 (从封面裁切).
        ("https://pics.dmm.co.jp/book/x/xpl.jpg", []),
        # 已在高清 CDN 上的封面同样只换成 ps 形态.
        (
            "https://awsimgsrc.dmm.co.jp/pics_dig/digital/video/ssis00497/ssis00497pl.jpg",
            ["https://awsimgsrc.dmm.co.jp/pics_dig/digital/video/ssis00497/ssis00497ps.jpg"],
        ),
        (
            "https://awsimgsrc.dmm.co.jp/pics_dig/mono/movie/118abf295/118abf295pl.jpg?w=384&h=288&t=margin&f=webp",
            ["https://awsimgsrc.dmm.co.jp/pics_dig/mono/movie/118abf295/118abf295ps.jpg"],
        ),
        # 非 pl 形态 (含 ps 本身) 不给海报候选.
        ("https://pics.dmm.co.jp/mono/movie/adult/118abf295/118abf295ps.jpg", []),
        ("https://pics.dmm.co.jp/digital/video/ssis00497/ssis00497jp-1.jpg", []),
        ("", []),
    ],
)
def test_poster_candidates(cover_url: str, expected: list[str]) -> None:
    assert poster_candidates(cover_url) == expected


@pytest.mark.parametrize(
    ("html", "expected"),
    [
        # 通販旧块: a/@href 给中等尺寸, 归一到 jp-N.
        (
            '<div id="sample-image-block"><a href="https://pics.dmm.co.jp/digital/video/118abf295/118abf295-1.jpg">'
            "<img></a></div>",
            ["https://pics.dmm.co.jp/digital/video/118abf295/118abf295jp-1.jpg"],
        ),
        # レンタル块: img/@src 给中等尺寸.
        (
            '<div id="sample-image-block"><a name="sample-image" id="sample-image1">'
            '<img src="https://pics.dmm.co.jp/digital/video/118abf295/118abf295-2.jpg"></a></div>',
            ["https://pics.dmm.co.jp/digital/video/118abf295/118abf295jp-2.jpg"],
        ),
        # 月額块: img/@src 已给高清地址并带缩放参数; 首图是封面, 跳过.
        (
            '<div id="sample-image-block">'
            '<a class="js-image-modal"><img src="https://awsimgsrc.dmm.co.jp/pics_dig/digital/video/ssis00497/ssis00497pl.jpg'
            '?w=384&amp;h=288&amp;t=margin&amp;f=webp"></a>'
            '<a class="js-image-modal"><img src="https://awsimgsrc.dmm.co.jp/pics_dig/digital/video/ssis00497/ssis00497jp-1.jpg'
            '?w=384&amp;h=288&amp;t=margin&amp;f=webp"></a></div>',
            ["https://awsimgsrc.dmm.co.jp/pics_dig/digital/video/ssis00497/ssis00497jp-1.jpg"],
        ),
        # 高清地址给中等尺寸时同样归一到 jp-N.
        (
            '<div id="sample-image-block"><a><img src="https://awsimgsrc.dmm.co.jp/pics_dig/digital/video/adn00431/adn00431-3.jpg"></a></div>',
            ["https://awsimgsrc.dmm.co.jp/pics_dig/digital/video/adn00431/adn00431jp-3.jpg"],
        ),
        # 没有样品图块时不给剧照.
        ('<div id="sample-image-block"></div>', []),
        ("<html><body><p>no gallery</p></body></html>", []),
    ],
)
def test_extrafanart_urls(html: str, expected: list[str]) -> None:
    assert _extrafanart_urls(Selector(text=html)) == expected


@pytest.mark.parametrize(
    ("cid", "retail", "expected"),
    [
        # 通販 / レンタル cid 在番号前带厂商代码, 番号按原位数保留.
        ("118abf295", True, "ABF-295"),
        ("118abf295r", True, "ABF-295"),
        ("118abf007r", True, "ABF-007"),
        ("1dldss542", True, "DLDSS-542"),
        ("1sods098", True, "SODS-098"),
        ("9spone001", True, "SPONE-001"),
        ("125umd1029", True, "UMD-1029"),
        ("h_1059godr1287", True, "GODR-1287"),
        # FANZA 限定版标记与番号后缀不参与番号.
        ("d2gvh891", True, "GVH-891"),
        ("1fns264tk1", True, "FNS-264"),
        ("1sgki108v", True, "SGKI-108"),
        # 配信 cid 无厂商代码, 编号是 5 位补零.
        ("ssis00497", False, "SSIS-497"),
        ("sora00652a", False, "SORA-652"),
        ("adn00431", False, "ADN-431"),
        # 数字开头的番号只出现在配信柜台.
        ("13dsvr01968", False, "13DSVR-1968"),
        # 无法判定时返回 cid 大写.
        ("abc", True, "ABC"),
        ("118", True, "118"),
        ("", True, ""),
    ],
)
def test_cid_to_number(cid: str, retail: bool, expected: str) -> None:
    assert DmmCrawler._cid_to_number(cid, retail=retail) == expected


# --- 配信 + 通販两页合并 ---

_FIXTURES = Path(__file__).parent / "fixtures"
_DIGITAL_URL = "https://video.dmm.co.jp/av/content/?id=start00331&i3_ref=search"
_MONO_URL = "https://www.dmm.co.jp/mono/dvd/-/detail/=/cid=1start331/"
_DIGITAL_RESPONSE = {
    "data": {
        "ppvContent": {
            "title": "スワッピング趣味の変態夫婦にNTR性癖を植えつけられる！配信版",
            "maker": {"name": "SODクリエイト"},
            "deliveryStartDate": "2025-06-16T15:00:00Z",
            "duration": 7200,
            "description": "配信の紹介文",
            "packageImage": {
                "largeUrl": "https://pics.dmm.co.jp/digital/video/start00331/start00331pl.jpg",
                "mediumUrl": "https://pics.dmm.co.jp/digital/video/start00331/start00331ps.jpg",
            },
            "sample2DMovie": {"highestMovieUrl": "https://cc3001.dmm.co.jp/start00331.mp4"},
        }
    }
}


def _search_page(*urls: str) -> str:
    return "".join(f'<script>{{"detailUrl":"{url}"}}</script>' for url in urls)


def _dmm_client(
    search_urls: tuple[str, ...], *, mono_html: str | Exception, digital: dict[str, object] | None = None
) -> AsyncMock:
    client = AsyncMock(spec=HttpClient)

    async def get_html(url: str, **_: object) -> str:
        if "/search/" in url:
            return _search_page(*search_urls)
        if isinstance(mono_html, Exception):
            raise mono_html
        return mono_html

    client.get_html.side_effect = get_html
    client.post_json.return_value = digital if digital is not None else _DIGITAL_RESPONSE
    return client


def _mono_html(cid: str = "1start331") -> str:
    return (_FIXTURES / f"mono_{cid}.html").read_text(encoding="utf-8")


@pytest.mark.asyncio
async def test_fetch_merges_digital_and_mono() -> None:
    client = _dmm_client((_DIGITAL_URL, _MONO_URL), mono_html=_mono_html())
    meta = await DmmCrawler(client).fetch(SearchQuery("START-331"))
    assert meta is not None
    assert (meta.release, meta.release_physical, meta.release_digital) == ("2025-07-24", "2025-07-24", "2025-06-17")
    assert meta.number == "START-331"
    # 配信为主: 标题 / 简介 / 预告片取配信页.
    assert meta.title == "スワッピング趣味の変態夫婦にNTR性癖を植えつけられる！配信版"
    assert meta.plot == "配信の紹介文"
    assert meta.trailer_urls == ["https://cc3001.dmm.co.jp/start00331.mp4"]
    # 配信页没有的字段由通販页补.
    assert meta.studio and meta.actors and meta.tags
    # 实体封面排前, 配信封面兜底.
    assert meta.thumb_urls[0] == "https://awsimgsrc.dmm.co.jp/pics_dig/mono/movie/1start331/1start331pl.jpg"
    assert meta.thumb_urls[-1] == "https://pics.dmm.co.jp/digital/video/start00331/start00331pl.jpg"
    assert meta.poster_urls[0].endswith("1start331ps.jpg")
    assert meta.poster_urls[-1] == "https://pics.dmm.co.jp/digital/video/start00331/start00331ps.jpg"


@pytest.mark.asyncio
@pytest.mark.parametrize(
    ("digital_series", "expected"),
    [
        # 配信页没挂系列: 系列名与系列 ID 一起取通販页的.
        (None, ("NTR性癖を植えつけられる！", "4600832")),
        # 配信页挂了系列: 两项都以配信页为准, 不拿通販页的 ID 配配信页的名.
        ({"id": "1", "name": "配信系列"}, ("配信系列", "1")),
    ],
    ids=["mono_series", "digital_series"],
)
async def test_fetch_merge_keeps_series_id_with_its_name(
    digital_series: dict[str, str] | None, expected: tuple[str, str]
) -> None:
    content = dict(_DIGITAL_RESPONSE["data"]["ppvContent"])
    if digital_series is not None:
        content["series"] = digital_series
    client = _dmm_client((_DIGITAL_URL, _MONO_URL), mono_html=_mono_html(), digital={"data": {"ppvContent": content}})
    meta = await DmmCrawler(client).fetch(SearchQuery("START-331"))
    assert meta is not None
    assert (meta.series, meta.series_id) == expected


@pytest.mark.asyncio
@pytest.mark.parametrize(
    "mono_html",
    [RequestError("u", "boom"), ""],
    ids=["mono_request_error", "mono_empty_page"],
)
async def test_fetch_mono_failure_keeps_digital(mono_html: str | Exception) -> None:
    client = _dmm_client((_DIGITAL_URL, _MONO_URL), mono_html=mono_html)
    meta = await DmmCrawler(client).fetch(SearchQuery("START-331"))
    assert meta is not None
    assert (meta.release, meta.release_physical, meta.release_digital) == ("2025-06-17", None, "2025-06-17")
    assert meta.thumb_urls == ["https://pics.dmm.co.jp/digital/video/start00331/start00331pl.jpg"]


@pytest.mark.asyncio
async def test_fetch_digital_only_and_mono_only() -> None:
    digital_only = await DmmCrawler(_dmm_client((_DIGITAL_URL,), mono_html="")).fetch(SearchQuery("START-331"))
    assert digital_only is not None
    assert (digital_only.release_physical, digital_only.release_digital) == (None, "2025-06-17")

    mono_only = await DmmCrawler(_dmm_client((_MONO_URL,), mono_html=_mono_html())).fetch(SearchQuery("START-331"))
    assert mono_only is not None
    assert (mono_only.release, mono_only.release_physical, mono_only.release_digital) == (
        "2025-07-24",
        "2025-07-24",
        None,
    )
    assert mono_only.thumb_urls[0].endswith("1start331pl.jpg")


@pytest.mark.asyncio
async def test_fetch_digital_failure_falls_back_to_mono_or_raises() -> None:
    client = _dmm_client((_DIGITAL_URL, _MONO_URL), mono_html=_mono_html())
    client.post_json.side_effect = RequestError("u", "digital down")
    meta = await DmmCrawler(client).fetch(SearchQuery("START-331"))
    assert meta is not None
    assert (meta.release, meta.release_physical, meta.release_digital) == ("2025-07-24", "2025-07-24", None)

    # 配信页返回空 (无标题) 同样退回通販页.
    empty = _dmm_client((_DIGITAL_URL, _MONO_URL), mono_html=_mono_html(), digital={"data": {"ppvContent": None}})
    fallback = await DmmCrawler(empty).fetch(SearchQuery("START-331"))
    assert fallback is not None and fallback.release_physical == "2025-07-24"

    # 两页都失败时照旧抛配信页的错.
    both = _dmm_client((_DIGITAL_URL, _MONO_URL), mono_html=RequestError("m", "mono down"))
    both.post_json.side_effect = RequestError("u", "digital down")
    with pytest.raises(RequestError):
        await DmmCrawler(both).fetch(SearchQuery("START-331"))


@pytest.mark.asyncio
@pytest.mark.parametrize(
    ("digital_fields", "merged"),
    [
        # 标题不像、演员无交集、片商不同: 通販页是别的片, 只用配信页.
        ({"title": "全く別の作品名", "maker": {"name": "別メーカー"}}, False),
        # 只有片商相同不够: 同一厂商每月出很多片.
        ({"title": "全く別の作品名", "maker": {"name": "SODクリエイト"}}, False),
        # 片商相同加标题有一定相似 (>= 0.3) 才算同一部; 标题同样相似但片商不同不算.
        ({"title": "スワッピング趣味の変態夫婦と庶民妻", "maker": {"name": "SODクリエイト"}}, True),
        ({"title": "スワッピング趣味の変態夫婦と庶民妻", "maker": {"name": "別メーカー"}}, False),
        # 演员有交集.
        ({"title": "全く別の作品名", "maker": {"name": "別メーカー"}, "actresses": [{"name": "__ACTOR__"}]}, True),
    ],
    ids=["different_film", "same_maker_only", "same_maker_similar_title", "similar_title_other_maker", "actor_overlap"],
)
async def test_fetch_requires_same_film_to_merge(digital_fields: dict[str, object], merged: bool) -> None:
    mono = await DmmCrawler(_dmm_client((_MONO_URL,), mono_html=_mono_html())).fetch(SearchQuery("START-331"))
    assert mono is not None
    actor = mono.actors[0].name
    fields = {k: ([{"name": actor}] if k == "actresses" else v) for k, v in digital_fields.items()}
    response: dict[str, object] = {"data": {"ppvContent": {**_DIGITAL_RESPONSE["data"]["ppvContent"], **fields}}}
    client = _dmm_client((_DIGITAL_URL, _MONO_URL), mono_html=_mono_html(), digital=response)
    meta = await DmmCrawler(client).fetch(SearchQuery("START-331"))
    assert meta is not None
    assert (meta.release_physical is not None) is merged
    assert meta.release_digital == "2025-06-17"


@pytest.mark.asyncio
async def test_fetch_picks_digital_candidate_that_matches_the_mono_partner() -> None:
    """MOON-026: 同号有 2011 年的另一部配信 (cid 414…, 按 URL 倒序排在前); 主来源要选能与通販页对上的那条."""
    other_digital = "https://video.dmm.co.jp/av/content/?id=414start00331&i3_ref=search"
    mine_digital = "https://video.dmm.co.jp/av/content/?id=1start00331&i3_ref=search"
    urls = (other_digital, mine_digital, _MONO_URL)
    mono = await DmmCrawler(_dmm_client((_MONO_URL,), mono_html=_mono_html())).fetch(SearchQuery("START-331"))
    assert mono is not None
    same_title = mono.title
    base = _DIGITAL_RESPONSE["data"]["ppvContent"]
    responses = {
        "414start00331": {
            "data": {"ppvContent": {**base, "title": "全く別の古い作品", "maker": {"name": "別メーカー"}}}
        },
        "1start00331": {"data": {"ppvContent": {**base, "title": same_title, "maker": {"name": "SODクリエイト"}}}},
    }
    client = _dmm_client(urls, mono_html=_mono_html())

    async def post_json(_url: str, *, json: dict, **_: object) -> dict:
        cid = json["variables"]["id"]
        return responses[cid]

    client.post_json.side_effect = post_json
    meta = await DmmCrawler(client).fetch(SearchQuery("START-331"))
    assert meta is not None
    assert meta.title == same_title
    assert meta.release_physical == "2025-07-24" and meta.release_digital == "2025-06-17"
    # 抓取次数受控: 两个配信候选 + 一个通販页.
    assert client.post_json.await_count == 2


@pytest.mark.asyncio
async def test_fetch_exact_digital_is_not_replaced_by_prefixed_candidate() -> None:
    """cid 原样等于番号的配信页没有对得上的通販页时, 带前缀且对得上的别片不能顶替它, 也不多抓."""
    exact_digital = "https://video.dmm.co.jp/av/content/?id=start00331&i3_ref=search"
    prefixed = "https://video.dmm.co.jp/av/content/?id=1start00331&i3_ref=search"
    mono = await DmmCrawler(_dmm_client((_MONO_URL,), mono_html=_mono_html())).fetch(SearchQuery("START-331"))
    assert mono is not None
    base = _DIGITAL_RESPONSE["data"]["ppvContent"]
    responses = {
        "start00331": {"data": {"ppvContent": {**base, "title": "全く別の作品名", "maker": {"name": "別メーカー"}}}},
        "1start00331": {"data": {"ppvContent": {**base, "title": mono.title, "maker": {"name": "SODクリエイト"}}}},
    }
    client = _dmm_client((exact_digital, prefixed, _MONO_URL), mono_html=_mono_html())

    async def post_json(_url: str, *, json: dict, **_: object) -> dict:
        return responses[json["variables"]["id"]]

    client.post_json.side_effect = post_json
    meta = await DmmCrawler(client).fetch(SearchQuery("START-331"))
    assert meta is not None
    assert meta.title == "全く別の作品名"
    assert meta.release_physical is None
    assert client.post_json.await_count == 1


@pytest.mark.parametrize(
    ("number", "urls", "expected"),
    [
        ("START-331", (_DIGITAL_URL, _MONO_URL), _MONO_URL),
        (
            "STARS-988",
            (
                "https://video.dmm.co.jp/av/content/?id=stars00988&i3_ref=search",
                "https://www.dmm.co.jp/mono/dvd/-/detail/=/cid=1stars988/",
            ),
            "https://www.dmm.co.jp/mono/dvd/-/detail/=/cid=1stars988/",
        ),
        # 邻号 / 变体: 去掉厂商前缀后与检索番号不精确相等就不合并.
        ("START-331", (_DIGITAL_URL, "https://www.dmm.co.jp/mono/dvd/-/detail/=/cid=1start3310/"), None),
        ("START-331", (_DIGITAL_URL, "https://www.dmm.co.jp/mono/dvd/-/detail/=/cid=1start331r/"), None),
        (
            "STSK-26",
            (
                "https://video.dmm.co.jp/av/content/?id=stsk00026&i3_ref=search",
                "https://www.dmm.co.jp/mono/dvd/-/detail/=/cid=1stsk260/",
            ),
            None,
        ),
        # 主来源本身是通販页时没有伙伴.
        ("START-331", (_MONO_URL,), None),
        # 普通版优先于 d\d+ 前缀的限定版, 与搜索排序无关.
        (
            "START-331",
            (
                _DIGITAL_URL,
                "https://www.dmm.co.jp/mono/dvd/-/detail/=/cid=d2start331/",
                "https://www.dmm.co.jp/mono/dvd/-/detail/=/cid=1start331/",
            ),
            "https://www.dmm.co.jp/mono/dvd/-/detail/=/cid=1start331/",
        ),
    ],
)
def test_mono_partner_is_exact_same_number_only(number: str, urls: tuple[str, ...], expected: str | None) -> None:
    crawler = DmmCrawler(AsyncMock(spec=HttpClient))
    ordered = sorted(urls, key=lambda u: DmmCrawler._selection_key(u, crawler._exact_ids(number)), reverse=True)
    assert crawler._mono_partner(ordered[0], ordered, crawler._exact_ids(number)) == expected


@pytest.mark.parametrize(
    ("category_url", "expected"),
    [
        ("https://www.dmm.co.jp/mono/dvd/-/detail/=/cid=1start331/", ("2025-07-24", "2025-07-24", None)),
        ("https://www.dmm.co.jp/monthly/premium/-/detail/=/cid=start00331/", ("2025-07-24", None, "2025-07-24")),
    ],
    ids=["mono_is_physical", "monthly_is_digital"],
)
@pytest.mark.asyncio
async def test_mono_page_release_kind_follows_category(category_url: str, expected: tuple[str, ...]) -> None:
    client = AsyncMock(spec=HttpClient)
    client.get_html.return_value = _mono_html()
    meta = await DmmCrawler(client)._scrape(category_url)
    assert meta is not None
    assert (meta.release, meta.release_physical, meta.release_digital) == expected


# --- 评分人数 ---


def _digital_response(review_summary: dict[str, object] | None) -> dict[str, object]:
    return {
        "data": {
            "ppvContent": {"title": "T", "deliveryStartDate": "2026-10-22T15:00:00Z"},
            "reviewSummary": review_summary,
        }
    }


@pytest.mark.asyncio
@pytest.mark.parametrize(
    ("url", "response", "expected"),
    [
        (
            "https://video.dmm.co.jp/av/content/?id=sone00308",
            _digital_response({"average": 4.6, "total": 20}),
            (4.6, 20),
        ),
        (
            "https://video.dmm.co.jp/av/content/?id=sone00308",
            _digital_response({"average": 4.6, "total": 0}),
            (4.6, None),
        ),
        (
            "https://video.dmm.co.jp/av/content/?id=sone00308",
            _digital_response({"average": 4.6, "total": -3}),
            (4.6, None),
        ),
        ("https://video.dmm.co.jp/av/content/?id=sone00308", _digital_response({"average": 4.6}), (4.6, None)),
        ("https://video.dmm.co.jp/av/content/?id=sone00308", _digital_response(None), (None, None)),
        (
            "https://tv.dmm.co.jp/detail/?content=ssis00497",
            {
                "data": {
                    "fanzaTvPlus": {
                        "content": {"title": "T", "reviewSummary": {"averagePoint": 3.8, "reviewerCount": 7}}
                    }
                }
            },
            (3.8, 7),
        ),
        (
            "https://tv.dmm.co.jp/detail/?content=ssis00497",
            {
                "data": {
                    "fanzaTvPlus": {
                        "content": {"title": "T", "reviewSummary": {"averagePoint": 3.8, "reviewerCount": None}}
                    }
                }
            },
            (3.8, None),
        ),
        (
            "https://tv.dmm.com/vod/detail/?seasonId=123",
            {"data": {"video": {"titleName": "T", "reviewSummary": {"averagePoint": 4.1, "reviewerCount": 12}}}},
            (4.1, 12),
        ),
        (
            "https://tv.dmm.com/vod/detail/?seasonId=123",
            {"data": {"video": {"titleName": "T", "reviewSummary": None}}},
            (None, None),
        ),
    ],
    ids=[
        "digital",
        "digital_zero_total",
        "digital_negative_total",
        "digital_no_total",
        "digital_no_summary",
        "fanza_tv",
        "fanza_tv_null_count",
        "dmm_tv",
        "dmm_tv_no_summary",
    ],
)
async def test_graphql_score_count(
    url: str, response: dict[str, object], expected: tuple[float | None, int | None]
) -> None:
    client = AsyncMock(spec=HttpClient)
    client.post_json.return_value = response
    metadata = await DmmCrawler(client)._scrape(url)
    assert metadata is not None
    assert (metadata.score, metadata.score_count) == expected


def test_graphql_queries_request_only_known_count_fields() -> None:
    # GraphQL 对未知字段整条失败: 数字版只认 total, TV 两处只认 reviewerCount.
    assert "total" in dmm_api.DIGITAL_QUERY and "reviewerCount" not in dmm_api.DIGITAL_QUERY
    assert "total" not in dmm_api.FANZA_TV_QUERY and "reviewerCount" in dmm_api.FANZA_TV_QUERY
    assert "total" not in dmm_api.DMM_TV_QUERY and dmm_api.DMM_TV_QUERY.count("reviewerCount") == 2


@pytest.mark.asyncio
@pytest.mark.parametrize(
    ("category_url", "html", "expected"),
    [
        ("https://www.dmm.co.jp/mono/dvd/-/detail/=/cid=1start331/", _mono_html(), 33),
        ("https://www.dmm.co.jp/rental/-/detail/=/cid=1start331/", "", None),
        (
            "https://www.dmm.co.jp/rental/-/detail/=/cid=1start331/",
            '<h1 id="title">T</h1><p class="d-review__average"><strong>4</strong></p>'
            '<p class="d-review__evaluates">総評価数<strong>1,204</strong></p>',
            1204,
        ),
        (
            "https://www.dmm.co.jp/rental/-/detail/=/cid=1start331/",
            '<h1 id="title">T</h1><p class="d-review__evaluates">総評価数<strong>-</strong></p>',
            None,
        ),
        (
            "https://www.dmm.co.jp/rental/-/detail/=/cid=1start331/",
            '<h1 id="title">T</h1><p class="d-review__evaluates">総評価数<strong>0</strong></p>',
            None,
        ),
    ],
    ids=["mono_fixture", "rental_empty", "rental_thousands_separator", "rental_dash", "rental_zero"],
)
async def test_page_score_count(category_url: str, html: str, expected: int | None) -> None:
    client = AsyncMock(spec=HttpClient)
    client.get_html.return_value = html
    meta = await DmmCrawler(client)._scrape(category_url)
    if html == "":
        assert meta is None or meta.score_count is None
    else:
        assert meta is not None
        assert meta.score_count == expected


@pytest.mark.asyncio
async def test_merge_score_count_follows_selected_score() -> None:
    digital_with_score = _digital_response({"average": 4.6, "total": 20})
    client = _dmm_client((_DIGITAL_URL, _MONO_URL), mono_html=_mono_html(), digital=digital_with_score)
    meta = await DmmCrawler(client).fetch(SearchQuery("START-331"))
    assert meta is not None
    assert (meta.score, meta.score_count) == (4.6, 20)

    # 配信页无评分时评分与人数一起取通販页 (fixture: 4 分 33 人).
    digital_without_score = _digital_response(None)
    digital_without_score["data"]["ppvContent"] = _DIGITAL_RESPONSE["data"]["ppvContent"]  # type: ignore[index]
    client = _dmm_client((_DIGITAL_URL, _MONO_URL), mono_html=_mono_html(), digital=digital_without_score)
    meta = await DmmCrawler(client).fetch(SearchQuery("START-331"))
    assert meta is not None
    assert (meta.score, meta.score_count) == (4.0, 33)


# --- 同号有兄弟条目时按 hint 选页 ---

_OLD_URL = "https://video.dmm.co.jp/av/content/?id=start00331&i3_ref=search"
_NEW_URL = "https://video.dmm.co.jp/av/content/?id=1start00331&i3_ref=search"


def _two_films_client() -> AsyncMock:
    """搜索命中两个配信页: 排第一的是 2025 年的片, 排第二的是 2009 年的另一部片."""
    client = _dmm_client((_OLD_URL, _NEW_URL), mono_html="")
    older: dict[str, object] = {
        "data": {
            "ppvContent": {
                **_DIGITAL_RESPONSE["data"]["ppvContent"],
                "title": "旧作",
                "deliveryStartDate": "2009-03-01T00:00:00Z",
            }
        }
    }

    async def post_json(_: str, json: dict[str, object], **__: object) -> dict[str, object]:
        variables = json["variables"]
        assert isinstance(variables, dict)
        return older if variables["id"] == "1start00331" else dict(_DIGITAL_RESPONSE)

    client.post_json.side_effect = post_json
    return client


@pytest.mark.asyncio
async def test_fetch_with_hint_picks_matching_page() -> None:
    meta = await DmmCrawler(_two_films_client()).fetch(SearchQuery("START-331", hint=SearchHint(year=2009)))
    assert meta is not None and meta.title == "旧作"


@pytest.mark.asyncio
async def test_fetch_without_hint_or_unmatched_hint_keeps_first_page() -> None:
    first_title = _DIGITAL_RESPONSE["data"]["ppvContent"]["title"]
    plain = await DmmCrawler(_two_films_client()).fetch(SearchQuery("START-331"))
    assert plain is not None and plain.title == first_title
    unmatched = await DmmCrawler(_two_films_client()).fetch(SearchQuery("START-331", hint=SearchHint(year=1999)))
    assert unmatched is not None and unmatched.title == first_title


@pytest.mark.asyncio
@pytest.mark.parametrize(
    ("base_url", "expected_prefix"),
    [
        (None, "https://www.dmm.co.jp/search/"),
        ("https://mirror.example/dmm/", "https://mirror.example/dmm/search/"),
    ],
    ids=["default", "configured"],
)
async def test_search_url_follows_base_url(base_url: str | None, expected_prefix: str) -> None:
    client = AsyncMock(spec=HttpClient)
    client.get_html.return_value = "<html></html>"
    await DmmCrawler(client, SiteConfig(base_url=base_url))._search_urls(SearchQuery("START-331"))
    urls = [call.args[0] for call in client.get_html.call_args_list]
    assert urls
    assert all(url.startswith(expected_prefix) for url in urls)


_MONO_CID_URL = "https://www.dmm.co.jp/mono/dvd/-/detail/=/cid=dazd323/"
_PERFORMER_URL = "https://www.dmm.co.jp/mono/dvd/-/detail/performer/=/cid=dazd323/"


def _mono_with_button(names: list[str]) -> str:
    links = "".join(f'<a href="/mono/dvd/-/list/=/article=actress/id={i}/">{n}</a>' for i, n in enumerate(names))
    return (
        "<html><body><h1>T</h1><table><tr><td>出演者：</td><td>"
        f'<span id="performer">{links}<a href="#" id="a_performer">▼すべて表示する</a></span>'
        "<script>$.ajax({type: 'GET', url: '/mono/dvd/-/detail/performer/=/cid=dazd323/'});</script>"
        "</td></tr></table></body></html>"
    )


@pytest.mark.asyncio
async def test_mono_button_fetches_full_performer_list() -> None:
    fragment = (Path(__file__).parent / "fixtures" / "dmm_performer_dazd323.html").read_text(encoding="utf-8")
    client = AsyncMock(spec=HttpClient)
    client.get_html.side_effect = [_mono_with_button(["甲", "乙"]), fragment]
    meta = await DmmCrawler(client)._scrape_mono(_MONO_CID_URL, {})
    assert meta is not None
    assert len(meta.actors) == 53
    assert client.get_html.await_args_list[1].args[0] == _PERFORMER_URL
    assert not any("表示" in a.name for a in meta.actors)


@pytest.mark.asyncio
@pytest.mark.parametrize(
    "failure",
    ["<html></html>", "<a href='/x/'>他社</a>"],
    ids=["empty", "no_actress_links"],
)
async def test_mono_shorter_performer_fragment_keeps_page_list(failure: object) -> None:
    client = AsyncMock(spec=HttpClient)
    client.get_html.side_effect = [_mono_with_button(["甲", "乙"]), failure]
    meta = await DmmCrawler(client)._scrape_mono(_MONO_CID_URL, {})
    assert meta is not None
    assert [a.name for a in meta.actors] == ["甲", "乙"]


@pytest.mark.asyncio
async def test_mono_performer_fetch_failure_is_not_a_complete_list() -> None:
    client = AsyncMock(spec=HttpClient)
    client.get_html.side_effect = [_mono_with_button(["甲", "乙"]), RequestError(_PERFORMER_URL, "boom")]
    meta = await DmmCrawler(client)._scrape_mono(_MONO_CID_URL, {})
    assert meta is not None
    assert (meta.actors, meta.partial) == ([], ["cast"])


_MOON_DIGITAL_URL = "https://video.dmm.co.jp/av/content/?id=moon00003&i3_ref=search"
_MOON_MONO_URL = "https://www.dmm.co.jp/mono/dvd/-/detail/=/cid=1moon003/"


def _moon_client(search_urls: tuple[str, ...], *, mono_error: Exception | None = None) -> AsyncMock:
    """MOON-003: 配信 moon00003 是 LUNATICS 总集编 (2317 分), 通販 1moon003 是单体片 (140 分); 真实页面."""
    digital = json.loads((_FIXTURES / "dmm" / "digital_moon00003.json").read_text(encoding="utf-8"))
    mono_html = gzip.decompress((_FIXTURES / "dmm" / "mono_1moon003.html.gz").read_bytes()).decode("utf-8")
    client = AsyncMock(spec=HttpClient)

    async def get_html(url: str, **_: object) -> str:
        if "/search/" in url:
            return _search_page(*search_urls)
        if mono_error is not None:
            raise mono_error
        assert "cid=1moon003" in url
        return mono_html

    client.get_html.side_effect = get_html
    client.post_json.return_value = digital
    return client


def _file(minutes: float) -> FileDuration:
    return FileDuration(minutes * 60, tolerance_percent=10.0, tolerance_minutes=5.0)


@pytest.mark.asyncio
@pytest.mark.parametrize(
    "search_urls",
    [(_MOON_DIGITAL_URL, _MOON_MONO_URL), (_MOON_DIGITAL_URL,)],
    ids=["search_has_mono", "derived_mono_cid"],
)
async def test_fetch_uses_mono_when_digital_runtime_differs_from_file(search_urls: tuple[str, ...]) -> None:
    client = _moon_client(search_urls)
    meta = await DmmCrawler(client).fetch(SearchQuery("MOON-003", file_duration=_file(147)))
    assert meta is not None
    assert meta.number == "MOON-003"
    assert meta.runtime == 140
    assert "最終接吻電車" in (meta.title or "")
    assert [a.name for a in meta.actors] == ["松本いちか"]
    # 不与配信页合并: 没有配信日与配信封面.
    assert meta.release_digital is None
    assert not any("moon00003" in url for url in meta.thumb_urls)
    # 配信页抓过一次 (用来比片长), 实体版页面若推导则多一次请求.
    assert client.get_html.await_args_list[-1].args[0] == _MOON_MONO_URL


@pytest.mark.asyncio
async def test_fetch_keeps_digital_when_digital_runtime_matches_file() -> None:
    client = _moon_client((_MOON_DIGITAL_URL, _MOON_MONO_URL))
    meta = await DmmCrawler(client).fetch(SearchQuery("MOON-003", file_duration=_file(2317)))
    assert meta is not None
    assert meta.runtime == 2317
    assert meta.release_digital is not None


@pytest.mark.asyncio
async def test_fetch_without_file_duration_is_unchanged() -> None:
    client = _moon_client((_MOON_DIGITAL_URL,))
    meta = await DmmCrawler(client).fetch(SearchQuery("MOON-003"))
    assert meta is not None
    assert meta.runtime == 2317
    # 没有文件片长就不多抓推导出的通販页.
    assert all("/search/" in call.args[0] for call in client.get_html.await_args_list)


@pytest.mark.asyncio
async def test_fetch_keeps_digital_when_mono_also_mismatches_or_fails() -> None:
    # (fork, 改) 配信 (总集编) 与通販 (单体片) 是同号的两部片, 片长都对不上文件: 不写入任何一部, 登记同号未定 (以前照旧取配信页).
    with undecided_scope() as notes:
        other = await DmmCrawler(_moon_client((_MOON_DIGITAL_URL, _MOON_MONO_URL))).fetch(
            SearchQuery("MOON-003", file_duration=_file(60))
        )
    assert other is None
    assert [n["site"] for n in notes] == ["dmm"]
    # 推导出的通販页抓不到: 保留配信页.
    failed = await DmmCrawler(_moon_client((_MOON_DIGITAL_URL,), mono_error=RequestError("u", "404"))).fetch(
        SearchQuery("MOON-003", file_duration=_file(147))
    )
    assert failed is not None and failed.runtime == 2317


@pytest.mark.asyncio
async def test_fetch_same_film_with_different_runtime_still_merges() -> None:
    """配信与通販是同一部片、只是片长标得不同: 照旧合并 (配信日 / 预告片 / 评分保留), 片长取实体版."""
    base = _DIGITAL_RESPONSE["data"]["ppvContent"]
    client = _dmm_client((_DIGITAL_URL, _MONO_URL), mono_html=_mono_html())
    plain = await DmmCrawler(client).fetch(SearchQuery("START-331"))
    assert plain is not None
    # 配信标 120 分, 文件 300 分 (差很远); 通販页的片长要与文件吻合才会触发, 这里让文件片长取通販页自己的片长.
    mono_only = await DmmCrawler(_dmm_client((_MONO_URL,), mono_html=_mono_html())).fetch(SearchQuery("START-331"))
    assert mono_only is not None
    mono_runtime = mono_only.runtime
    assert mono_runtime and mono_runtime != 120
    response: dict[str, object] = {"data": {"ppvContent": {**base, "duration": 20 * 3600}}}
    client = _dmm_client((_DIGITAL_URL, _MONO_URL), mono_html=_mono_html(), digital=response)
    meta = await DmmCrawler(client).fetch(SearchQuery("START-331", file_duration=_file(mono_runtime)))
    assert meta is not None
    assert meta.runtime == mono_runtime
    assert meta.release_digital == "2025-06-17" and meta.release_physical == "2025-07-24"
    assert meta.trailer_urls == ["https://cc3001.dmm.co.jp/start00331.mp4"]
    assert meta.title == plain.title


@pytest.mark.asyncio
async def test_fetch_does_not_switch_when_gap_is_outside_tolerance_but_not_far() -> None:
    # 配信 2317 分, 文件 2000 分: 超出容差但差距没到「差很远」(30% 或 30 分里更大者), 不换.
    client = _moon_client((_MOON_DIGITAL_URL, _MOON_MONO_URL))
    meta = await DmmCrawler(client).fetch(SearchQuery("MOON-003", file_duration=_file(2000)))
    assert meta is not None and meta.runtime == 2317
    # 差距要大于 2317 的 30% (695 分) 才算很远.
    assert _file(2000).matches(2317) is False
    assert _file(2000).far_from(2317) is False
    assert _file(1600).far_from(2317) is True
    assert _file(147).far_from(2317) is True


@pytest.mark.asyncio
async def test_fetch_keeps_digital_when_derived_page_raises_unexpected_error() -> None:
    client = _moon_client((_MOON_DIGITAL_URL,), mono_error=ValueError("boom"))
    meta = await DmmCrawler(client).fetch(SearchQuery("MOON-003", file_duration=_file(147)))
    assert meta is not None and meta.runtime == 2317


def _hint_pages_client(first: dict[str, object] | Exception, second: dict[str, object] | Exception) -> AsyncMock:
    """搜索命中两个配信页 (``_OLD_URL`` 排第一, ``_NEW_URL`` 排第二); 各自的字段覆盖在样例页上, 异常则抓取时抛出."""
    client = _dmm_client((_OLD_URL, _NEW_URL), mono_html="")
    by_id = {"start00331": first, "1start00331": second}

    async def post_json(_: str, json: dict[str, object], **__: object) -> dict[str, object]:
        variables = json["variables"]
        assert isinstance(variables, dict)
        page = by_id[str(variables["id"])]
        if isinstance(page, Exception):
            raise page
        return {"data": {"ppvContent": {**_DIGITAL_RESPONSE["data"]["ppvContent"], **page}}}

    client.post_json.side_effect = post_json
    return client


@pytest.mark.asyncio
async def test_hint_prefers_exact_year_over_earlier_off_by_one_page() -> None:
    """排在前面的页只差一年 (片商相符) 也能算吻合, 但后面有年份完全相同的页时先选后者."""
    client = _hint_pages_client(
        {"title": "差一年", "deliveryStartDate": "2010-01-02T00:00:00Z"},
        {"title": "同一年", "deliveryStartDate": "2009-06-01T00:00:00Z"},
    )
    hint = SearchHint(year=2009, studio="SODクリエイト")
    meta = await DmmCrawler(client).fetch(SearchQuery("START-331", hint=hint))
    assert meta is not None and meta.title == "同一年"
    # 没有年份完全相同的页时, 差一年又有片商佐证的页仍可选.
    client = _hint_pages_client(
        {"title": "差一年", "deliveryStartDate": "2010-01-02T00:00:00Z"},
        {"title": "差两年", "deliveryStartDate": "2007-06-01T00:00:00Z"},
    )
    meta = await DmmCrawler(client).fetch(SearchQuery("START-331", hint=hint))
    assert meta is not None and meta.title == "差一年"


@pytest.mark.asyncio
async def test_hint_without_year_does_not_pick_by_maker_alone() -> None:
    first_title = _DIGITAL_RESPONSE["data"]["ppvContent"]["title"]
    client = _hint_pages_client(
        {"title": "第一页", "deliveryStartDate": "2010-01-02T00:00:00Z"},
        {"title": "第二页", "deliveryStartDate": "2009-06-01T00:00:00Z"},
    )
    meta = await DmmCrawler(client).fetch(SearchQuery("START-331", hint=SearchHint(studio="SODクリエイト")))
    # 片商相同不足以挑页: 回到原规则取第一页.
    assert meta is not None and meta.title == "第一页" and first_title


@pytest.mark.asyncio
async def test_hint_probe_survives_any_page_error_and_does_not_refetch() -> None:
    """探页时某页抛任何异常都算这页没中; 全都没中回到原规则时, 已抓到的页不重抓."""
    client = _hint_pages_client(
        ValueError("page broke"),
        {"title": "同一年", "deliveryStartDate": "2009-06-01T00:00:00Z"},
    )
    meta = await DmmCrawler(client).fetch(SearchQuery("START-331", hint=SearchHint(year=2009)))
    assert meta is not None and meta.title == "同一年"

    client = _hint_pages_client(
        {"title": "第一页", "deliveryStartDate": "2015-01-02T00:00:00Z"},
        {"title": "第二页", "deliveryStartDate": "2016-06-01T00:00:00Z"},
    )
    meta = await DmmCrawler(client).fetch(SearchQuery("START-331", hint=SearchHint(year=1999)))
    assert meta is not None and meta.title == "第一页"
    fetched_ids = [call.kwargs["json"]["variables"]["id"] for call in client.post_json.call_args_list]
    assert sorted(fetched_ids) == sorted(set(fetched_ids))


@pytest.mark.asyncio
async def test_hint_rejects_mono_page_of_another_film() -> None:
    """有 hint 时通販页也要与 hint 没有冲突: 另一部片的实体发售日不能混进这一部."""
    old: dict[str, object] = {
        "data": {"ppvContent": {**_DIGITAL_RESPONSE["data"]["ppvContent"], "deliveryStartDate": "2009-06-01T00:00:00Z"}}
    }
    client = _dmm_client((_DIGITAL_URL, _MONO_URL), mono_html=_mono_html(), digital=old)
    plain = await DmmCrawler(client).fetch(SearchQuery("START-331"))
    assert plain is not None and plain.release_physical == "2025-07-24"
    hinted = await DmmCrawler(client).fetch(SearchQuery("START-331", hint=SearchHint(year=2009)))
    assert hinted is not None
    assert (hinted.release, hinted.release_physical) == ("2009-06-01", None)


@pytest.mark.asyncio
async def test_hint_rejects_physical_page_of_another_film_when_runtime_differs() -> None:
    """配信片长与文件差很远时本会改用实体页; 有 hint 且实体页是另一部片时不采用."""
    base = _DIGITAL_RESPONSE["data"]["ppvContent"]
    response: dict[str, object] = {
        "data": {"ppvContent": {**base, "duration": 20 * 3600, "deliveryStartDate": "2009-06-01T00:00:00Z"}}
    }
    client = _dmm_client((_DIGITAL_URL,), mono_html=_mono_html(), digital=response)
    mono_only = await DmmCrawler(_dmm_client((_MONO_URL,), mono_html=_mono_html())).fetch(SearchQuery("START-331"))
    assert mono_only is not None and mono_only.runtime
    query = SearchQuery("START-331", file_duration=_file(mono_only.runtime), hint=SearchHint(year=2009))
    meta = await DmmCrawler(client).fetch(query)
    assert meta is not None
    assert meta.release_physical is None and meta.runtime == 1200


_SPLIT = "https://video.dmm.co.jp/av/content/?id=1abcd00010c&i3_ref=search"
_NORMAL = "https://video.dmm.co.jp/av/content/?id=abcd00010&i3_ref=search"


def _page(runtime: int, title: str = "作品") -> MediaMetadata:
    return MediaMetadata.model_validate({"number": "ABCD-010", "title": title, "runtime": runtime})


def _crawler_with_pages(pages: dict[str, MediaMetadata], urls: list[str]) -> tuple[DmmCrawler, list[str]]:
    crawler = DmmCrawler(AsyncMock(spec=HttpClient))
    scraped: list[str] = []

    async def search(_query: SearchQuery) -> list[str]:
        return urls

    async def scrape(url: str, _options: object) -> MediaMetadata | None:
        scraped.append(url)
        return pages.get(url)

    crawler._search_urls = search  # type: ignore[method-assign]
    crawler._scrape = scrape  # type: ignore[method-assign]
    return crawler, scraped


@pytest.mark.asyncio
async def test_fetch_picks_the_candidate_whose_runtime_matches_the_file() -> None:
    """搜索排第一的是分割版商品 (cid 带字母后缀, 49 分钟), 文件 117 分钟: 挑片长吻合的普通版; 同一页只抓一次."""
    crawler, scraped = _crawler_with_pages(
        {_SPLIT: _page(49, "分割版"), _NORMAL: _page(117, "本編")}, [_SPLIT, _NORMAL]
    )
    meta = await crawler.fetch(SearchQuery("ABCD-010", file_duration=_file(117)))
    assert meta is not None and meta.runtime == 117 and meta.title == "本編"
    assert len(scraped) == len(set(scraped))


@pytest.mark.asyncio
async def test_fetch_without_file_duration_keeps_search_order() -> None:
    crawler, _ = _crawler_with_pages({_SPLIT: _page(49, "分割版"), _NORMAL: _page(117, "本編")}, [_SPLIT, _NORMAL])
    meta = await crawler.fetch(SearchQuery("ABCD-010"))
    assert meta is not None and meta.runtime == 49


@pytest.mark.asyncio
async def test_fetch_keeps_first_candidate_when_none_matches_the_file() -> None:
    crawler, _ = _crawler_with_pages({_SPLIT: _page(49, "分割版"), _NORMAL: _page(117, "本編")}, [_SPLIT, _NORMAL])
    meta = await crawler.fetch(SearchQuery("ABCD-010", file_duration=_file(300)))
    assert meta is not None and meta.runtime == 49


_R18_MONO_URL = "https://www.dmm.co.jp/mono/dvd/-/detail/=/cid=h_9999moon003/"


def _moon_r18_client(served_mono: str) -> AsyncMock:
    """检索结果只有配信页; 只有 ``served_mono`` 这个通販地址给出真实页面, 别的通販地址抛错."""
    digital = json.loads((_FIXTURES / "dmm" / "digital_moon00003.json").read_text(encoding="utf-8"))
    mono_html = gzip.decompress((_FIXTURES / "dmm" / "mono_1moon003.html.gz").read_bytes()).decode("utf-8")
    client = AsyncMock(spec=HttpClient)

    async def get_html(url: str, **_: object) -> str:
        if "/search/" in url:
            return _search_page(_MOON_DIGITAL_URL)
        if url == served_mono:
            return mono_html
        raise RequestError(url, "not found")

    client.get_html.side_effect = get_html
    client.post_json.return_value = digital
    return client


@pytest.mark.asyncio
async def test_fetch_finds_mono_cid_from_r18_when_prefix_not_derivable(monkeypatch: pytest.MonkeyPatch) -> None:
    """厂牌前缀推不出来的通販 cid (h_ 一类) 从 r18 镜像的 dvd_id 对应关系取 (Q105); 推导的 1moon003 不再需要."""
    client = _moon_r18_client(_R18_MONO_URL)
    crawler = DmmCrawler(client)

    async def r18_cids(number: str) -> list[str]:
        assert number == "MOON-003"
        return ["h_9999moon003"]

    monkeypatch.setattr(crawler, "_r18_mono_cids", r18_cids)
    meta = await crawler.fetch(SearchQuery("MOON-003", file_duration=_file(147)))
    assert meta is not None and meta.runtime == 140
    mono_requests = [c.args[0] for c in client.get_html.await_args_list if "/mono/" in c.args[0]]
    assert mono_requests == [_R18_MONO_URL]


@pytest.mark.asyncio
async def test_fetch_falls_back_to_derived_cid_when_r18_pages_do_not_match(monkeypatch: pytest.MonkeyPatch) -> None:
    """r18 给的 cid 抓不到 (或片长对不上) 时再按番号推导兜底."""
    client = _moon_r18_client(_MOON_MONO_URL)
    crawler = DmmCrawler(client)

    async def r18_cids(_number: str) -> list[str]:
        return ["h_9999moon003"]

    monkeypatch.setattr(crawler, "_r18_mono_cids", r18_cids)
    meta = await crawler.fetch(SearchQuery("MOON-003", file_duration=_file(147)))
    assert meta is not None and meta.runtime == 140
    mono_requests = [c.args[0] for c in client.get_html.await_args_list if "/mono/" in c.args[0]]
    assert mono_requests == [_R18_MONO_URL, _MOON_MONO_URL]


@pytest.mark.asyncio
@pytest.mark.parametrize(
    ("mirror_cids", "expected_number", "expected_requests"),
    [
        # 检索没有结果: 按镜像的通販 cid 依次打开, 第一个取不到 (404) 就试下一个
        (["24start331", "1start331"], "START-331", ["24start331", "1start331"]),
        # 至多试两个
        (["24start331", "9start331", "1start331"], None, ["24start331", "9start331"]),
        # 镜像没有这部: 仍是检索未命中, 不发通販页请求
        ([], None, []),
    ],
)
async def test_search_miss_opens_mono_pages_from_r18_mirror(
    monkeypatch: pytest.MonkeyPatch,
    mirror_cids: list[str],
    expected_number: str | None,
    expected_requests: list[str],
) -> None:
    client = AsyncMock(spec=HttpClient)
    served = _mono_url("1start331")

    async def get_html(url: str, **_: object) -> str:
        if "/search/" in url:
            return "<html>検索結果なし</html>"
        if url == served:
            return _mono_html()
        raise RequestError(url, "not found")

    client.get_html.side_effect = get_html
    crawler = DmmCrawler(client)

    async def r18_cids(number: str) -> list[str]:
        assert number == "START-331"
        return mirror_cids

    monkeypatch.setattr(crawler, "_r18_mono_cids", r18_cids)
    meta = await crawler.fetch(SearchQuery("START-331"))
    assert (meta.number if meta is not None else None) == expected_number
    mono_requests = [c.args[0] for c in client.get_html.await_args_list if "/mono/" in c.args[0]]
    assert mono_requests == [_mono_url(cid) for cid in expected_requests]


@pytest.mark.asyncio
async def test_r18_mono_lookup_failure_is_logged_not_raised() -> None:
    """镜像查询出错只记日志, 返回空列表 (刮削照常走推导)."""
    from contextlib import asynccontextmanager

    from amane.crawlers.r18dev import R18Database

    @asynccontextmanager
    async def broken_session():
        raise RuntimeError("db down")
        yield

    database = MagicMock(spec=R18Database)
    database.session.side_effect = broken_session
    crawler = DmmCrawler(AsyncMock(spec=HttpClient), r18_db=database)
    assert await crawler._r18_mono_cids("MOON-003") == []
    assert await DmmCrawler(AsyncMock(spec=HttpClient))._r18_mono_cids("MOON-003") == []


# --- Q157: 特典版另有 cid (``start00331v``), 片长与普通版不同 ---

_DIGITAL_V_URL = "https://video.dmm.co.jp/av/content/?id=start00331v&i3_ref=search"


def _edition_client(search_urls: tuple[str, ...], *, v_minutes: int) -> AsyncMock:
    """普通版配信 120 分 (``_DIGITAL_RESPONSE``), 特典版配信 ``v_minutes`` 分; 通販页是普通版的真实页面."""
    base = _DIGITAL_RESPONSE["data"]["ppvContent"]
    special = {"data": {"ppvContent": {**base, "duration": v_minutes * 60, "title": "特典版"}}}
    client = _dmm_client(search_urls, mono_html=_mono_html())

    async def post_json(_url: str, *, json: dict, **_: object) -> dict:
        return special if json["variables"]["id"] == "start00331v" else _DIGITAL_RESPONSE

    client.post_json.side_effect = post_json
    return client


@pytest.mark.asyncio
async def test_fetch_switches_to_special_edition_matching_file_duration() -> None:
    mono_runtime = await DmmCrawler(_dmm_client((_MONO_URL,), mono_html=_mono_html())).fetch(SearchQuery("START-331"))
    assert mono_runtime is not None and mono_runtime.runtime not in (None, 180)
    client = _edition_client((_DIGITAL_URL, _MONO_URL, _DIGITAL_V_URL), v_minutes=180)

    meta = await DmmCrawler(client).fetch(SearchQuery("START-331", file_duration=_file(180)))

    assert meta is not None
    assert (meta.number, meta.runtime, meta.title) == ("START-331", 180, "特典版")


@pytest.mark.asyncio
async def test_fetch_keeps_regular_edition_when_it_matches_or_no_edition_matches() -> None:
    client = _edition_client((_DIGITAL_URL, _MONO_URL, _DIGITAL_V_URL), v_minutes=180)
    regular = await DmmCrawler(client).fetch(SearchQuery("START-331", file_duration=_file(120)))
    assert regular is not None and regular.title != "特典版"

    client = _edition_client((_DIGITAL_URL, _MONO_URL, _DIGITAL_V_URL), v_minutes=180)
    neither = await DmmCrawler(client).fetch(SearchQuery("START-331", file_duration=_file(400)))
    assert neither is not None and neither.title != "特典版"


@pytest.mark.asyncio
async def test_fetch_never_switches_without_file_duration() -> None:
    client = _edition_client((_DIGITAL_URL, _MONO_URL, _DIGITAL_V_URL), v_minutes=180)
    meta = await DmmCrawler(client).fetch(SearchQuery("START-331"))
    assert meta is not None and meta.title != "特典版"


# --- Q157: 特典版版次记录与「搜索结果里没有」的兜底 (r18 镜像 / 推导), 流程在 ``dmm_editions`` ---


def _edition_products() -> list[EditionProduct]:
    return [
        EditionProduct(product_id="start00331", service="digital", runtime=120),
        EditionProduct(product_id="start00331v", suffix="v", service="digital", runtime=180, title="【特典版】"),
        EditionProduct(product_id="start00331a", suffix="a", service="digital", runtime=30, title="分割"),
    ]


def _mirror(monkeypatch: pytest.MonkeyPatch, products: list[EditionProduct] | None) -> list[tuple[str, str | None]]:
    """把镜像查询换成固定结果 (``None`` 表示镜像没配置 / 查询失败); 返回每次查询的 (番号, 锚定 cid)."""
    asked: list[tuple[str, str | None]] = []

    async def fake(_db: object, number: str, anchor_cid: str | None, _logger: object) -> list[EditionProduct] | None:
        asked.append((number, anchor_cid))
        return products

    monkeypatch.setattr(dmm_editions, "_mirror_products", fake)
    return asked


def _requested_ids(client: AsyncMock) -> list[str]:
    return [c.kwargs["json"]["variables"]["id"] for c in client.post_json.await_args_list]


@pytest.mark.asyncio
async def test_search_hit_edition_page_carries_edition_ref() -> None:
    """搜索结果里直接有特典版页面: 采用它, 并带上版次记录."""
    client = _edition_client((_DIGITAL_URL, _MONO_URL, _DIGITAL_V_URL), v_minutes=180)
    meta = await DmmCrawler(client).fetch(SearchQuery("START-331", file_duration=_file(180)))
    assert meta is not None and meta.edition is not None
    assert (meta.edition.kind, meta.edition.product_id, meta.edition.runtime) == (
        EditionKind.SPECIAL,
        "start00331v",
        180,
    )


@pytest.mark.asyncio
async def test_search_hit_split_edition_carries_edition_ref() -> None:
    """搜索结果里的分割版页面 (cid 后缀 ``a``, 片长比普通版短一截) 与文件吻合: 采用它, 版次记录是分割版."""
    base = _DIGITAL_RESPONSE["data"]["ppvContent"]
    split = {"data": {"ppvContent": {**base, "duration": 30 * 60, "title": "分割"}}}
    client = _dmm_client(
        (_DIGITAL_URL, _MONO_URL, "https://video.dmm.co.jp/av/content/?id=start00331a"), mono_html=_mono_html()
    )

    async def post_json(_url: str, *, json: dict, **_: object) -> dict:
        return split if json["variables"]["id"] == "start00331a" else _DIGITAL_RESPONSE

    client.post_json.side_effect = post_json
    meta = await DmmCrawler(client).fetch(SearchQuery("START-331", file_duration=_file(30)))
    assert meta is not None and meta.edition is not None
    assert (meta.edition.kind, meta.edition.product_id) == (EditionKind.SPLIT, "start00331a")
    assert meta.number == "START-331"


@pytest.mark.asyncio
async def test_two_different_editions_matching_the_file_keep_the_original() -> None:
    """搜索结果里有两个不同版次 (v / ex) 且片长都贴合文件: 分不出该是哪一个, 不换."""
    base = _DIGITAL_RESPONSE["data"]["ppvContent"]
    client = _dmm_client(
        (_DIGITAL_URL, _MONO_URL, _DIGITAL_V_URL, "https://video.dmm.co.jp/av/content/?id=start00331ex"),
        mono_html=_mono_html(),
    )

    async def post_json(_url: str, *, json: dict, **_: object) -> dict:
        if json["variables"]["id"] in ("start00331v", "start00331ex"):
            return {"data": {"ppvContent": {**base, "duration": 180 * 60, "title": "特典"}}}
        return _DIGITAL_RESPONSE

    client.post_json.side_effect = post_json
    meta = await DmmCrawler(client).fetch(SearchQuery("START-331", file_duration=_file(180)))
    assert meta is not None and meta.edition is None and meta.title != "特典"


@pytest.mark.asyncio
async def test_delisted_special_edition_is_found_through_the_r18_mirror(monkeypatch: pytest.MonkeyPatch) -> None:
    """搜索候选里没有特典版 (商品已下架一类): 用镜像给的特典版 cid 查 GraphQL; 片长吻合的采用, 以选定页的 cid 为锚."""
    client = _edition_client((_DIGITAL_URL, _MONO_URL), v_minutes=180)
    asked = _mirror(monkeypatch, _edition_products())
    meta = await DmmCrawler(client).fetch(SearchQuery("START-331", file_duration=_file(180)))
    assert meta is not None and meta.title == "特典版" and meta.number == "START-331"
    assert meta.edition is not None and meta.edition.product_id == "start00331v"
    assert asked == [("START-331", "start00331")]
    ids = _requested_ids(client)
    assert ids == ["start00331", "start00331v"]


@pytest.mark.asyncio
async def test_mirror_without_special_edition_costs_no_extra_requests(monkeypatch: pytest.MonkeyPatch) -> None:
    """镜像已配置但这部片没有特典版 / 分割版: 不推导、不多抓页面."""
    client = _edition_client((_DIGITAL_URL, _MONO_URL), v_minutes=180)
    _mirror(monkeypatch, [EditionProduct(product_id="start00331", service="digital", runtime=120)])
    meta = await DmmCrawler(client).fetch(SearchQuery("START-331", file_duration=_file(180)))
    assert meta is not None and meta.edition is None
    assert _requested_ids(client) == ["start00331"]


@pytest.mark.asyncio
async def test_without_mirror_special_cid_is_derived(monkeypatch: pytest.MonkeyPatch) -> None:
    """镜像没配置 / 查询失败且文件比标称长: 按选定页面的 cid 加 v / ex / sp 推导 (至多 3 个), ex 与 sp 抓不到不影响 v."""
    client = _edition_client((_DIGITAL_URL, _MONO_URL), v_minutes=180)
    _mirror(monkeypatch, None)
    meta = await DmmCrawler(client).fetch(SearchQuery("START-331", file_duration=_file(180)))
    assert meta is not None and meta.edition is not None and meta.edition.kind is EditionKind.SPECIAL
    assert set(_requested_ids(client)) <= {"start00331", "start00331ex", "start00331sp", "start00331v"}


@pytest.mark.asyncio
async def test_derivation_only_when_the_file_is_longer(monkeypatch: pytest.MonkeyPatch) -> None:
    """文件比标称短 (120 分的页面, 文件 60 分): 特典版只会更长, 不推导."""
    client = _edition_client((_DIGITAL_URL, _MONO_URL), v_minutes=180)
    _mirror(monkeypatch, None)
    meta = await DmmCrawler(client).fetch(SearchQuery("START-331", file_duration=_file(60)))
    assert meta is not None and meta.edition is None
    assert _requested_ids(client) == ["start00331"]


@pytest.mark.asyncio
async def test_edition_page_conflicting_with_the_hint_is_skipped(monkeypatch: pytest.MonkeyPatch) -> None:
    """有 hint 时, 与 hint 明显不是同一部片的特典版页面不采用: hint 年份与普通页一致, 只与特典页冲突 (年份差 24 年) -> 结果仍是普通页, 没有版次记录."""
    base = _DIGITAL_RESPONSE["data"]["ppvContent"]
    client = _edition_client((_DIGITAL_URL, _MONO_URL), v_minutes=180)

    async def post_json(_url: str, *, json: dict, **_: object) -> dict:
        if json["variables"]["id"] == "start00331v":
            return {
                "data": {
                    "ppvContent": {
                        **base,
                        "duration": 180 * 60,
                        "title": "特典版",
                        "deliveryStartDate": "2001-01-01T00:00:00Z",
                    }
                }
            }
        return _DIGITAL_RESPONSE

    client.post_json.side_effect = post_json
    _mirror(monkeypatch, _edition_products())
    plain = await DmmCrawler(client).fetch(SearchQuery("START-331", file_duration=_file(180)))
    assert plain is not None and plain.edition is not None  # 没有 hint 时照常采用
    hinted = await DmmCrawler(client).fetch(
        SearchQuery("START-331", file_duration=_file(180), hint=SearchHint(year=2025))
    )
    assert hinted is not None  # 普通页与 hint 一致, 不会因特典页冲突而整个丢掉
    assert hinted.edition is None and hinted.title != "特典版"


@pytest.mark.asyncio
async def test_no_extra_requests_when_the_page_matches_the_file() -> None:
    client = _edition_client((_DIGITAL_URL, _MONO_URL), v_minutes=180)
    crawler = DmmCrawler(client)
    meta = await crawler.fetch(SearchQuery("START-331", file_duration=_file(120)))
    assert meta is not None and meta.edition is None
    assert client.post_json.await_count == 1


@pytest.mark.asyncio
async def test_delisted_edition_keeps_the_original_result(monkeypatch: pytest.MonkeyPatch) -> None:
    """镜像给出特典版但 DMM 已查不到页面 (GraphQL 为空): 保持原结果, 不抛错."""
    client = _edition_client((_DIGITAL_URL, _MONO_URL), v_minutes=180)
    base = _DIGITAL_RESPONSE

    async def post_json(_url: str, *, json: dict, **_: object) -> dict:
        return base if json["variables"]["id"] == "start00331" else {"data": {"ppvContent": None}}

    client.post_json.side_effect = post_json
    _mirror(monkeypatch, _edition_products())
    meta = await DmmCrawler(client).fetch(SearchQuery("START-331", file_duration=_file(180)))
    assert meta is not None and meta.edition is None and meta.title != "特典版"


@pytest.mark.parametrize(
    ("content_id", "expected"),
    [
        # 数字版 cid 带站点前缀, 剥掉后才是番号段.
        ("1sgki00013", "sgki00013"),
        ("118abp313", "abp313"),
        ("13gvg00148", "gvg00148"),
        ("1stars00312", "stars00312"),
        ("h_086goul00001", "goul00001"),
        # 旁支后缀保留, 剥完仍与番号不等, 因而不算精确匹配.
        ("1sgki00013c", "sgki00013c"),
        ("118abp313dod", "abp313dod"),
        ("118abw014dod", "abw014dod"),
        ("sora00652a", "sora00652a"),
        # 纯数字标识不受影响.
        ("1234567", "1234567"),
    ],
)
def test_strip_cid_prefix(content_id: str, expected: str) -> None:
    assert _strip_cid_prefix(content_id) == expected


@pytest.mark.parametrize(
    ("number", "urls", "expected"),
    [
        # 同番号的旁支 (c 分卷) 不能因为字典序更大就胜出.
        (
            "SGKI-013",
            [
                "https://video.dmm.co.jp/av/content/?id=1sgki00013",
                "https://video.dmm.co.jp/av/content/?id=1sgki00013a",
                "https://video.dmm.co.jp/av/content/?id=1sgki00013b",
                "https://video.dmm.co.jp/av/content/?id=1sgki00013c",
            ],
            "https://video.dmm.co.jp/av/content/?id=1sgki00013",
        ),
        # 特典版 (dod) 同理.
        (
            "ABP-313",
            [
                "https://www.dmm.co.jp/mono/dvd/-/detail/=/cid=118abp313dod/",
                "https://www.dmm.co.jp/mono/dvd/-/detail/=/cid=118abp313/",
            ],
            "https://www.dmm.co.jp/mono/dvd/-/detail/=/cid=118abp313/",
        ),
        # 番号本身以数字开头 (素人厂牌): 数字段与站点前缀同形, 剥掉后仍要压过旁支.
        (
            "300MIUM-123",
            [
                "https://video.dmm.co.jp/amateur/content/?id=300mium00123a",
                "https://video.dmm.co.jp/amateur/content/?id=300mium00123",
            ],
            "https://video.dmm.co.jp/amateur/content/?id=300mium00123",
        ),
        (
            "390JAC-045",
            [
                "https://www.dmm.co.jp/digital/videoc/-/detail/=/cid=390jac045dod/",
                "https://www.dmm.co.jp/digital/videoc/-/detail/=/cid=390jac045/",
            ],
            "https://www.dmm.co.jp/digital/videoc/-/detail/=/cid=390jac045/",
        ),
        # 无前缀的内容标识原样相等.
        (
            "MIDV-018",
            [
                "https://video.dmm.co.jp/av/content/?id=midv00018b",
                "https://video.dmm.co.jp/av/content/?id=midv00018",
            ],
            "https://video.dmm.co.jp/av/content/?id=midv00018",
        ),
    ],
)
def test_selection_prefers_plain_cid_over_variant(number: str, urls: list[str], expected: str) -> None:
    exact_ids = DmmCrawler._exact_ids(number)
    chosen = max(urls, key=lambda u: DmmCrawler._selection_key(u, exact_ids))
    assert chosen == expected


@pytest.mark.asyncio
async def test_fetch_switches_even_when_the_standard_page_is_within_the_user_tolerance() -> None:
    """普通版 120 分在用户容差 (10%) 内吻合 129 分的文件, 但不贴合 (3 分 / 3%); 特典版 130 分贴合且与普通版差 10 分: 换到特典版."""
    assert _file(129).matches(120) is True
    client = _edition_client((_DIGITAL_URL, _MONO_URL, _DIGITAL_V_URL), v_minutes=130)
    meta = await DmmCrawler(client).fetch(SearchQuery("START-331", file_duration=_file(129)))
    assert meta is not None
    assert (meta.runtime, meta.title) == (130, "特典版")
    assert meta.edition is not None and meta.edition.kind == "special"


@pytest.mark.asyncio
async def test_fetch_does_not_switch_when_the_two_editions_cannot_be_told_apart() -> None:
    """普通 120 / 特典 125, 文件 122.8: 两版只差 5 分 (<= 2 x 贴合窗口), 分不开, 离两版的差距 2.8 / 2.2 分相差不到 1 分; 不换.
    (fork) 文件 123.7 时特典版明显更近 (差 1.3 分 对 3.7 分), 最接近的最优先, 会换.)"""
    client = _edition_client((_DIGITAL_URL, _MONO_URL, _DIGITAL_V_URL), v_minutes=125)
    meta = await DmmCrawler(client).fetch(SearchQuery("START-331", file_duration=_file(122.8)))
    assert meta is not None and meta.title != "特典版" and meta.edition is None


@pytest.mark.asyncio
async def test_fetch_makes_no_extra_requests_when_the_standard_page_is_tight() -> None:
    client = _edition_client((_DIGITAL_URL, _MONO_URL, _DIGITAL_V_URL), v_minutes=130)
    await DmmCrawler(client).fetch(SearchQuery("START-331", file_duration=_file(120)))
    assert not any(
        c.kwargs.get("json", {}).get("variables", {}).get("id") == "start00331v"
        for c in client.post_json.await_args_list
    )


@pytest.mark.asyncio
async def test_page_cache_is_keyed_by_counter_and_cid_not_by_the_raw_url() -> None:
    """搜索结果的网址带 ``&i3_ref``, 自拼的没有: 同一页只抓一次."""
    page = _page(130)
    crawler, scraped = _crawler_with_pages({"https://video.dmm.co.jp/av/content/?id=abcd00010": page}, [])
    cache: dict = {}
    await crawler._scrape_cached("https://video.dmm.co.jp/av/content/?id=abcd00010&i3_ref=search", None, cache)
    await crawler._scrape_cached("https://video.dmm.co.jp/av/content/?id=abcd00010", None, cache)
    assert len(scraped) == 1


# --- 第 3 轮: 选定页本身是特典版、用户容差内但不贴合; 收紧请求; 镜像查询的异常 ---


@pytest.mark.asyncio
@pytest.mark.parametrize(
    "mirror_products", [None, [EditionProduct(product_id="start00331", service="digital", runtime=120)]]
)
async def test_selected_special_page_inside_tolerance_keeps_its_edition_record(
    monkeypatch: pytest.MonkeyPatch, mirror_products: list[EditionProduct] | None
) -> None:
    """搜索结果只有特典版页 (170 分), 文件 164 分: 在用户容差内但不贴合, 又找不到别的版次时, 版次记录 (标签的依据) 不能丢."""
    client = _edition_client((_DIGITAL_V_URL,), v_minutes=170)
    _mirror(monkeypatch, mirror_products)
    meta = await DmmCrawler(client).fetch(SearchQuery("START-331", file_duration=_file(164)))
    assert meta is not None and meta.runtime == 170
    assert meta.edition is not None and meta.edition.kind == EditionKind.SPECIAL
    assert meta.edition.product_id == "start00331v"


@pytest.mark.asyncio
async def test_mirror_path_switches_inside_user_tolerance(monkeypatch: pytest.MonkeyPatch) -> None:
    """搜索结果只有普通版 (120 分): 文件 129 分在容差内但不贴合, 镜像里有 130 分的特典版 (与普通版差 10 分): 换到特典版页面."""
    client = _edition_client((_DIGITAL_URL,), v_minutes=130)
    products = [
        EditionProduct(product_id="start00331", service="digital", runtime=120),
        EditionProduct(product_id="start00331v", suffix="v", service="digital", runtime=130, title="【特典版】"),
    ]
    asked = _mirror(monkeypatch, products)
    meta = await DmmCrawler(client).fetch(SearchQuery("START-331", file_duration=_file(129)))
    assert asked == [("START-331", "start00331")]
    assert meta is not None and (meta.runtime, meta.title) == (130, "特典版")
    assert meta.edition is not None and meta.edition.kind == EditionKind.SPECIAL


@pytest.mark.asyncio
async def test_mirror_without_a_special_does_not_send_extra_requests(monkeypatch: pytest.MonkeyPatch) -> None:
    client = _edition_client((_DIGITAL_URL,), v_minutes=130)
    _mirror(monkeypatch, [EditionProduct(product_id="start00331", service="digital", runtime=120)])
    meta = await DmmCrawler(client).fetch(SearchQuery("START-331", file_duration=_file(129)))
    assert meta is not None and meta.edition is None
    assert _requested_ids(client) == ["start00331"]


_EX_URL = "https://video.dmm.co.jp/av/content/?id=start00331ex"
_TK_URL = "https://video.dmm.co.jp/av/content/?id=start00331tk"
_A_URL = "https://video.dmm.co.jp/av/content/?id=start00331a"


@pytest.mark.asyncio
async def test_search_siblings_are_fetched_only_when_the_mirror_says_they_differ(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """镜像可用: 搜索结果里的同号后缀页只抓镜像判为特典版 / 分割版的和镜像里没有的; 镜像说内容相同 (包装版) 的不抓."""
    client = _edition_client((_DIGITAL_URL, _EX_URL, _DIGITAL_V_URL, _TK_URL), v_minutes=130)
    products = [
        EditionProduct(product_id="start00331", service="digital", runtime=120),
        EditionProduct(product_id="start00331ex", suffix="ex", service="digital", runtime=121, title="包装"),
        EditionProduct(product_id="start00331v", suffix="v", service="digital", runtime=130, title="【特典版】"),
    ]
    _mirror(monkeypatch, products)
    await DmmCrawler(client).fetch(SearchQuery("START-331", file_duration=_file(129)))
    ids = _requested_ids(client)
    assert "start00331v" in ids and "start00331tk" in ids  # tk 镜像里没有: 抓
    assert "start00331ex" not in ids  # 镜像: 与普通版片长相同的包装版


@pytest.mark.asyncio
async def test_search_siblings_without_the_mirror_are_limited_to_known_suffixes(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """镜像不可用: 只抓后缀为 v / ex / sp 或单个字母 (分割版) 的; ``tk`` 这类别的后缀不抓."""
    client = _edition_client((_DIGITAL_URL, _TK_URL, _A_URL, _DIGITAL_V_URL), v_minutes=130)
    _mirror(monkeypatch, None)
    await DmmCrawler(client).fetch(SearchQuery("START-331", file_duration=_file(129)))
    ids = _requested_ids(client)
    assert "start00331v" in ids and "start00331a" in ids
    assert "start00331tk" not in ids


@pytest.mark.asyncio
async def test_mirror_query_swallows_only_database_style_errors() -> None:
    from contextlib import asynccontextmanager

    from sqlalchemy.exc import OperationalError

    from amane.crawlers.r18dev import R18Database

    def database(error: Exception) -> MagicMock:
        @asynccontextmanager
        async def broken_session():
            raise error
            yield

        db = MagicMock(spec=R18Database)
        db.session.side_effect = broken_session
        return db

    logger = MagicMock()
    for error in (OperationalError("s", {}, Exception("timeout")), OSError("down"), TimeoutError()):
        assert await dmm_editions._mirror_products(database(error), "START-331", None, logger) is None
    with pytest.raises(ValueError, match="bug"):
        await dmm_editions._mirror_products(database(ValueError("bug")), "START-331", None, logger)


@pytest.mark.asyncio
async def test_edition_anchor_follows_the_digital_candidate_picked_against_the_mono_page(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """核对实体页后改选了第二个配信候选 (排第一的是同号别片): 版次查询的镜像锚点也要换成选中的那个."""
    from amane.crawlers.editions import url_cid

    other = "https://video.dmm.co.jp/av/content/?id=414moon00026&i3_ref=search"
    right = "https://video.dmm.co.jp/av/content/?id=1moon00026&i3_ref=search"
    mono = "https://www.dmm.co.jp/mono/dvd/-/detail/=/cid=1moon026/"
    pages = {
        "414moon00026": ("ずっと昔の全然違う別作品タイトル", 60),
        "1moon00026": ("新しい作品の本当のタイトル", 120),
        "1moon026": ("新しい作品の本当のタイトル", 120),
    }
    crawler = DmmCrawler(AsyncMock(spec=HttpClient))

    async def search(_query: object) -> list[str]:
        return [other, right, mono]

    async def scrape(url: str, _options: object) -> MediaMetadata:
        title, runtime = pages[url_cid(url) or ""]
        return MediaMetadata.model_validate(
            {"number": "MOON-026", "title": title, "runtime": runtime, "source_url": url}
        )

    monkeypatch.setattr(crawler, "_search_urls", search)
    monkeypatch.setattr(crawler, "_scrape", scrape)
    asked = _mirror(monkeypatch, [])
    meta = await crawler.fetch(SearchQuery("MOON-026", file_duration=_file(140)))
    assert meta is not None and url_cid(meta.source_url or "") == "1moon00026"
    assert asked == [("MOON-026", "1moon00026")]


def test_mirror_product_without_runtime_falls_back_to_the_suffix_rule() -> None:
    """镜像里有这个后缀商品但没有片长: 判不出版次, 按后缀规则决定抓不抓 (与镜像不可用时一致)."""
    products = [
        EditionProduct(product_id="start00331", service="digital", runtime=120),
        EditionProduct(product_id="start00331a", suffix="a", service="digital", runtime=None),
        EditionProduct(product_id="start00331tk", suffix="tk", service="digital", runtime=None),
    ]
    assert dmm_editions._worth_fetching("START-331", _A_URL, products) is True
    assert dmm_editions._worth_fetching("START-331", _A_URL, None) is True
    assert dmm_editions._worth_fetching("START-331", _TK_URL, products) is False


@pytest.mark.asyncio
async def test_slow_mirror_query_gives_up_without_failing_the_scrape(monkeypatch: pytest.MonkeyPatch) -> None:
    """镜像查询超过总时限: 当作镜像不可用 (返回 ``None``), 不拖垮整站抓取."""
    import asyncio
    from contextlib import asynccontextmanager

    from amane.crawlers.r18dev import R18Database

    @asynccontextmanager
    async def slow_session():
        await asyncio.sleep(10)
        yield

    db = MagicMock(spec=R18Database)
    db.session.side_effect = slow_session
    monkeypatch.setattr(dmm_editions, "_MIRROR_TIMEOUT_S", 0.05)
    assert await dmm_editions._mirror_products(db, "START-331", None, MagicMock()) is None


def _mono_reissue_html(cover_cid: str, sale: str, digital: str | None) -> str:
    cover = f"https://pics.dmm.co.jp/mono/movie/adult/{cover_cid}/{cover_cid}ps.jpg"
    rows = f"<tr><td>配信開始日：</td><td>{digital}</td></tr>" if digital else ""
    return (
        f'<html><head><meta property="og:image" content="{cover}"/></head><body><h1>T</h1>'
        f"<table>{rows}<tr><td>発売日：</td><td>{sale}</td></tr></table></body></html>"
    )


@pytest.mark.asyncio
@pytest.mark.parametrize(
    ("cid", "sale", "digital", "reissue"),
    [
        ("7gvg268so", "2018/10/18", "2016/02/18", True),  # so + 比配信日晚两年: 再版 (GVG-268)
        ("1nsps675so", "2018/02/25", "2018/02/25", False),  # so + 同日: 普通版 (NSPS-675)
        ("1nsps675so", "2018/02/25", None, False),  # 只有后缀、同页没有可比的日期: 不判再版 (聚合时再按别的站的日期判)
        ("7gvg268", "2018/10/18", "2016/02/18", False),  # 没有后缀不判
    ],
)
async def test_mono_reissue_suffix_needs_date_evidence(cid: str, sale: str, digital: str | None, reissue: bool) -> None:
    client = AsyncMock(spec=HttpClient)
    client.get_html.return_value = _mono_reissue_html(cid, sale, digital)
    url = "https://www.dmm.co.jp/mono/dvd/-/detail/=/cid=" + cid.removesuffix("so") + "/"
    meta = await DmmCrawler(client)._scrape_mono(url, {})
    assert meta is not None
    if reissue:
        assert meta.release_physical is None and meta.release_reissue == sale.replace("/", "-")
    else:
        assert meta.release_physical == sale.replace("/", "-") and meta.release_reissue is None


# (fork) 搜索查不到时, 按系列清单里 DMM 给的 DVD 商品编号直接开详情页


def _listed_client() -> AsyncMock:
    client = AsyncMock(spec=HttpClient)

    async def get_html(url: str, **_: object) -> str:
        if "/search/" in url:
            return "<html>検索結果なし</html>"
        if url == _mono_url("1start331"):
            return _mono_html()
        raise RequestError(url, "not found")

    client.get_html.side_effect = get_html
    return client


def _mono_page_requests(client: AsyncMock) -> list[str]:
    return [c.args[0] for c in client.get_html.await_args_list if "/mono/" in c.args[0]]


@pytest.mark.asyncio
@pytest.mark.parametrize(("listed", "found"), [(["1start331"], "START-331"), ([], None)])
async def test_search_miss_opens_the_listed_dvd_page(listed: list[str], found: str | None) -> None:
    client = _listed_client()
    lookup = AsyncMock(return_value=listed)
    meta = await DmmCrawler(client, catalog_mono_cids=lookup).fetch(SearchQuery("START-331"))
    assert (meta.number if meta is not None else None) == found
    assert _mono_page_requests(client) == [_mono_url(cid) for cid in listed]
    lookup.assert_awaited_once_with("START-331")


@pytest.mark.asyncio
@pytest.mark.parametrize(("probes", "tried"), [(None, 2), (1, 1), (3, 3)])
async def test_search_miss_probes_are_limited_by_the_site_setting(probes: int | None, tried: int) -> None:
    client = _listed_client()
    cids = ["1zzz001", "1zzz002", "1zzz003", "1zzz004"]
    config = None if probes is None else SiteConfig(search_miss_cid_probes=probes)
    crawler = DmmCrawler(client, config, catalog_mono_cids=AsyncMock(return_value=cids))
    assert await crawler.fetch(SearchQuery("START-331")) is None
    assert _mono_page_requests(client) == [_mono_url(cid) for cid in cids[:tried]]


@pytest.mark.asyncio
async def test_direct_dvd_page_probes_are_recorded() -> None:
    client = _listed_client()

    async def get_html(url: str, **_: object) -> str:
        if "/search/" in url:
            return "<html>検索結果なし</html>"
        raise RequestError(url, RequestFailure(kind=FailureKind.HTTP_STATUS, status=404, message="HTTP 404"))

    client.get_html.side_effect = get_html
    crawler = DmmCrawler(client, catalog_mono_cids=AsyncMock(return_value=["1zzz001"]))
    with collect_details() as collector:
        assert await crawler.fetch(SearchQuery("START-331")) is None
    assert [(page.url, page.http_status, page.body) for page in collector.pages] == [(_mono_url("1zzz001"), 404, b"")]
    assert collector.notes == ["按编号直接开通販页 cid=1zzz001: HTTP 404"]


@pytest.mark.asyncio
async def test_successful_direct_dvd_page_keeps_the_search_pages() -> None:
    client = _listed_client()
    crawler = DmmCrawler(client, catalog_mono_cids=AsyncMock(return_value=["1start331"]))
    with collect_details() as collector:
        collector.search(
            method="GET",
            url="https://www.dmm.co.jp/search/",
            final_url=None,
            http_status=200,
            content_type="text/html",
            body=b"<html></html>",
            rendered=False,
        )
        assert await crawler.fetch(SearchQuery("START-331")) is not None
    assert [page.url for page in collector.pages] == ["https://www.dmm.co.jp/search/"]
    assert collector.search.pages == []
    assert collector.notes == ["按编号直接开通販页 cid=1start331: 取到"]


@pytest.mark.asyncio
async def test_catalog_lookup_failure_is_logged_not_raised() -> None:
    client = _listed_client()
    lookup = AsyncMock(side_effect=RuntimeError("db down"))
    assert await DmmCrawler(client, catalog_mono_cids=lookup).fetch(SearchQuery("START-331")) is None
    assert _mono_page_requests(client) == []

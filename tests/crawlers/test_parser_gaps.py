"""几个来源解析漏字段、抄错的修复: 每条一个编的最小页面 (结构照真实页面, 番号与名字都是编的)."""

from __future__ import annotations

import json
from unittest.mock import AsyncMock

import pytest

from amane.crawlers.http import HttpClient
from amane.crawlers.models import MediaMetadata, film_actors
from amane.crawlers.sites import avwiki, javtrailers, mgstage, sougouwiki_film, stashbox
from amane.crawlers.sites.dahlia import DahliaCrawler
from amane.crawlers.sites.hmv import HmvCrawler
from amane.crawlers.sites.official import OfficialCrawler
from amane.crawlers.sites.prestige import PrestigeCrawler
from amane.crawlers.sites.surugaya import Product, merge_work


def _web(**responses: object) -> AsyncMock:
    web = AsyncMock()
    for name, value in responses.items():
        getattr(web, name).return_value = value
    return web


# --- prestige ---


def _prestige_product(**extra: object) -> dict[str, object]:
    return {
        "uuid": "u-1",
        "title": "テスト作品",
        "mgsStartAt": "2030-03-09T15:00:00.000Z",
        "sku": [{"deliveryItemId": "ZZZ-001", "salesStartAt": "2030-04-30T15:00:00.000Z"}],
        "maker": {"name": "テスト別レーベル"},
        "label": {"name": "ZZZ"},
        **extra,
    }


async def _prestige(data: dict[str, object]) -> MediaMetadata | None:
    crawler = PrestigeCrawler(HttpClient(web=_web(get_json=data)))
    return await crawler._scrape("https://www.prestige-av.com/api/product/u-1")


@pytest.mark.asyncio
async def test_prestige_dates_are_japan_time_and_maker_from_page() -> None:
    result = await _prestige(_prestige_product())

    assert result is not None
    assert (result.release_digital, result.release_physical, result.release) == (None, "2030-05-01", "2030-05-01")
    assert result.studio == "テスト別レーベル"


@pytest.mark.asyncio
async def test_prestige_without_maker_or_sales_date_keeps_defaults() -> None:
    data = _prestige_product(mgsStartAt="2030-03-10T01:00:00.000Z", maker=None, sku=[{"deliveryItemId": "ZZZ-001"}])

    result = await _prestige(data)

    assert result is not None
    assert (result.release, result.release_digital, result.release_physical) == (None, None, None)
    assert result.studio == "プレステージ"


@pytest.mark.asyncio
async def test_prestige_placeholder_year_is_dropped() -> None:
    sku = [{"deliveryItemId": "ZZZ-001", "salesStartAt": "3000-07-19T01:00:00.000Z"}]

    result = await _prestige(_prestige_product(sku=sku))

    assert result is not None
    assert (result.release, result.release_physical) == (None, None)


# --- official ---


def _official_page(
    *, rows: str, h2: str | None = "長い方の 正式な作品名　副題まで全部", suffix: str = "テストメーカー"
) -> str:
    heading = f'<h2 class="p-workPage__title">  {h2}  </h2>' if h2 else ""
    return (
        f"<html><head><title>短くした作品名 | 説明のAVメーカー【{suffix}(テスト)】公式サイト</title></head><body>"
        f'{heading}<div class="p-workPage__table">{rows}'
        '<div class="item"><div class="th">品番</div><div class="td"><div class="item"><p><span>DVD</span>ZZZ001</p>'
        "</div></div></div></div></body></html>"
    )


def _official_row(label: str, value: str) -> str:
    # レーベル / メーカー 栏的值是标题栏的兄弟节点, 后面跟一个空的 ``div.td``.
    return f'<div class="item"><div class="th">{label}</div><div class="item"><a>{value}</a></div><div class="td"></div></div>'


def test_official_title_maker_label_and_plain_text_actors() -> None:
    rows = (
        '<div class="item"><div class="th">女優</div><div class="td">'
        '<div class="item"><p>架空 花子</p></div><div class="item"><a href="/actress/detail/1">架空 月子</a></div>'
        "</div></div>" + _official_row("メーカー", "テスト子メーカー") + _official_row("レーベル", "テストレーベル")
    )

    result = OfficialCrawler.parse_detail_page(_official_page(rows=rows), "https://example.com/works/detail/zzz001")

    assert result is not None
    assert result.title == "長い方の 正式な作品名　副題まで全部"
    assert [a.name for a in result.actors] == ["架空花子", "架空月子"]
    assert result.studio == "テスト子メーカー"
    assert result.publisher == "テストレーベル"


def test_official_without_rows_falls_back_to_page_title() -> None:
    result = OfficialCrawler.parse_detail_page(
        _official_page(rows="", h2=None), "https://example.com/works/detail/zzz001"
    )

    assert result is not None
    assert (result.title, result.studio, result.publisher, result.actors) == (
        "短くした作品名",
        "テストメーカー",
        None,
        [],
    )


# --- mgstage ---


def _mgs_page(*, cast: str, genre: str = "テスト", review: str = "") -> str:
    return (
        '<div id="center_column"><div><h1>テスト作品</h1></div></div><table>'
        f"<tr><th>出演：</th><td>{cast}</td></tr><tr><th>ジャンル：</th><td><a>{genre}</a></td></tr>{review}</table>"
    )


def _mgs(text: str) -> MediaMetadata:
    result = mgstage.parse_detail_page(text, "https://www.mgstage.com/product/product_detail/ZZZ-001/")
    assert result is not None
    return result


def test_mgstage_score_is_out_of_five_with_count() -> None:
    review = '<tr><th>評価：</th><td class="review"><span class="star_35_39"></span>3.7\n (12 件)\n <a>レビューを見る</a></td></tr>'

    result = _mgs(_mgs_page(cast="", review=review))

    assert (result.score, result.score_max, result.score_count) == (3.7, 5.0, 12)


def test_mgstage_no_reviews_means_no_score() -> None:
    review = '<tr><th>評価：</th><td class="review"><span class="star_00"></span>0.0 (0 件)</td></tr>'

    result = _mgs(_mgs_page(cast="", review=review))

    assert (result.score, result.score_count) == (None, None)


def test_mgstage_amateur_item_keeps_real_full_names_only() -> None:
    real = _mgs(_mgs_page(cast="<a>架空花子</a>", genre="素人"))
    fake = _mgs(
        _mgs_page(cast="<a>花子さん 25歳 受付</a><a>つき</a><a>仮子(仮名)</a><a>山田花子 23歳</a>", genre="素人")
    )

    assert [a.name for a in real.actors] == ["架空花子"]
    assert fake.actors == []


def test_mgstage_regular_item_cast_is_unchanged() -> None:
    assert [a.name for a in _mgs(_mgs_page(cast="<a>つき</a>")).actors] == ["つき"]


# --- sougouwiki_film (现行代码已清洗; 存量是旧代码解析的, 靠重新解析跟上) ---


def test_sougouwiki_table_cast_drops_head_counts_and_splits_dots() -> None:
    page = (
        "<table><tr><th>NO</th><th>TITLE</th><th>ACTRESS</th></tr>"
        "<tr><td>ZZZ-001</td><td>テスト</td><td>架空花子ほか計5名／架空月子・架空星子／ミア・テスター</td></tr></table>"
    )

    row = sougouwiki_film.parse_table_page(page).rows[0]

    assert row.cast == ("架空花子", "架空月子", "架空星子", "ミア・テスター")


# --- 占位符 (公共层) ---


def test_symbol_only_values_are_dropped_in_every_field() -> None:
    result = MediaMetadata(
        number="ZZZ-001",
        actors=film_actors(["---", "-", "????", "？？？", "N/A", "架空花子"]),
        directors=["----"],
        studio="---",
        publisher="----",
        series="-",
    )

    assert [a.name for a in result.actors] == ["架空花子"]
    assert (result.directors, result.studio, result.publisher, result.series) == ([], None, None, None)


# --- stash-box ---


@pytest.mark.parametrize(
    ("director", "expected"),
    [
        ("架空太郎, 架空次郎", ["架空太郎", "架空次郎"]),
        ("架空太郎、架空次郎", ["架空太郎", "架空次郎"]),
        ("John Tester, Jr.", ["John Tester, Jr."]),
        ("架空太郎", ["架空太郎"]),
        ("  ", []),
    ],
)
def test_stashbox_directors_are_split(director: str, expected: list[str]) -> None:
    assert stashbox.split_directors(director) == expected


# --- javtrailers / avwiki ---


def test_javtrailers_studio_and_series() -> None:
    video = {
        "dvdId": "ZZZ-001",
        "studio": {"jpName": "テストメーカー", "name": "Test"},
        "series": {"name": "Only English"},
    }

    result = javtrailers.parse_video({"video": video}, "https://javtrailers.com/video/zzz00001")
    bare = javtrailers.parse_video({"video": {"dvdId": "ZZZ-001"}}, "https://javtrailers.com/video/zzz00001")

    assert result is not None
    assert bare is not None
    # 英文名是站点的机器翻译, 不拿来当系列名.
    assert (result.studio, result.series) == ("テストメーカー", None)
    assert (bare.studio, bare.series) == (None, None)


def test_avwiki_series() -> None:
    page = '<dl class="dltable"><dt>シリーズ</dt><dd>テストシリーズ</dd><dt>メーカー品番</dt><dd>ZZZ-001</dd></dl>'

    result = avwiki.parse_work_page(page, "https://av-wiki.net/zzz-001/")

    assert result is not None
    assert result.series == "テストシリーズ"


# --- 実体 / 配信日 ---


@pytest.mark.asyncio
async def test_wp_works_physical_and_digital_dates() -> None:
    post = {
        "slug": "zzz001",
        "acf": {"作品名": "テスト", "配信開始日（表示用）": "2030/3/1", "発売日（表示用）": "2030/4/2"},
    }
    crawler = DahliaCrawler(HttpClient(web=_web(get_json=[post])))

    result = await crawler._scrape("https://dahlia-av.jp/wp-json/wp/v2/works?slug=zzz001")
    post["acf"] = {"作品名": "テスト", "配信開始日（表示用）": "2030/3/1", "発売日（表示用）": ""}
    digital_only = await crawler._scrape("https://dahlia-av.jp/wp-json/wp/v2/works?slug=zzz001")

    assert result is not None
    assert digital_only is not None
    assert (result.release, result.release_physical, result.release_digital) == (
        "2030-04-02",
        "2030-04-02",
        "2030-03-01",
    )
    assert (digital_only.release, digital_only.release_physical) == ("2030-03-01", None)


def test_surugaya_release_is_the_physical_date() -> None:
    product = Product(
        product_id="1",
        url="https://www.suruga-ya.jp/product/detail/1",
        model="ZZZ-001",
        maker="テスト",
        release="2030-04-02",
        reissue=False,
        title="テスト",
        actors=[],
        plot=None,
        has_cover=False,
    )

    result = merge_work([product])

    assert (result.release, result.release_physical) == ("2030-04-02", "2030-04-02")


# --- hmv ---


def _hmv_page(plot: str, fmt: str | None = None) -> str:
    product = {"@type": "Product", "productID": "ZZZ001", "name": "テスト作品", "releaseDate": "2030-04-02"}
    return (
        "<html><head><title>テスト作品</title>"
        f'<script type="application/ld+json">{json.dumps(product, ensure_ascii=False)}</script></head><body>'
        '<div><div><h2 class="heading">内容詳細</h2></div><div><p class="normalText">'
        f"{plot}</p></div></div>"
        + (
            ""
            if fmt is None
            else '<div class="singleBasicInfo"><div class="listShort"><div class="left">フォーマット</div>'
            f'<div class="right">{fmt}</div></div></div>'
        )
        + "</body></html>"
    )


@pytest.mark.asyncio
async def test_hmv_runtime_from_description() -> None:
    url = "https://www.hmv.co.jp/item_1"

    with_runtime = await HmvCrawler(HttpClient(web=_web(get_text=_hmv_page("紹介。収録時間: 110分<br>"))))._scrape(url)
    without = await HmvCrawler(HttpClient(web=_web(get_text=_hmv_page("紹介。"))))._scrape(url)

    assert with_runtime is not None
    assert without is not None
    assert (with_runtime.runtime, without.runtime) == (110, None)


@pytest.mark.asyncio
async def test_hmv_takes_video_discs_only() -> None:
    url = "https://www.hmv.co.jp/item_1"

    results = [
        await HmvCrawler(HttpClient(web=_web(get_text=_hmv_page("紹介。", fmt))))._scrape(url)
        for fmt in ("CD", "LPレコード", "DVD", "ブルーレイディスク")
    ]

    assert [result is not None for result in results] == [False, False, True, True]

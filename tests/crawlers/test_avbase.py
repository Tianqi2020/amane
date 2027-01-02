"""avbase 图片候选链的边界分支: 地址去重 / 仅海报商品 / 无图字段 / DMM 海报推导; (fork) 下架片剧照兜底用的剧照 (见文件后半的说明)."""

from __future__ import annotations

import gzip
from pathlib import Path
from typing import Any
from urllib.parse import urlsplit

import pytest

from amane.crawlers.parsing import next_data_props
from amane.crawlers.sites.avbase import _build_images, build_metadata, verified_stills

MGS_COVER = "https://image.mgstage.com/images/sample/pake.jpg"
MGS_POSTER = "https://image.mgstage.com/images/sample/h1.jpg"


@pytest.mark.parametrize(
    ("products", "expected_poster", "expected_thumb"),
    [
        # 同一地址只在链里出现一次.
        (
            [
                {"image_url": MGS_COVER, "thumbnail_url": MGS_POSTER},
                {"image_url": MGS_COVER},
            ],
            [MGS_POSTER],
            [MGS_COVER],
        ),
        # DMM 封面按 pl → ps 推导海报, 海报只留高清候选 (pics 的 ps 是 147x200 小预览图).
        (
            [
                {
                    "image_url": "https://pics.dmm.co.jp/digital/video/abc001/abc001pl.jpg",
                    "thumbnail_url": "https://pics.dmm.co.jp/digital/video/abc001/abc001ps.jpg",
                }
            ],
            ["https://awsimgsrc.dmm.co.jp/pics_dig/digital/video/abc001/abc001ps.jpg"],
            [
                "https://awsimgsrc.dmm.co.jp/pics_dig/digital/video/abc001/abc001pl.jpg",
                "https://pics.dmm.co.jp/digital/video/abc001/abc001pl.jpg",
            ],
        ),
        # 只有海报的商品只补海报链.
        (
            [{"thumbnail_url": MGS_POSTER}],
            [MGS_POSTER],
            [],
        ),
    ],
)
def test_build_images_edges(
    products: list[dict[str, Any]], expected_poster: list[str], expected_thumb: list[str]
) -> None:
    poster, thumb, _ = _build_images(products)
    assert poster == expected_poster
    assert thumb == expected_thumb


def test_no_image_fields_returns_empty() -> None:
    products = [{"sample_image_urls": [{"l": "https://pic.duga.jp/u/sample/1/cap/1.jpg"}]}]
    assert _build_images(products) == ([], [], [])


def test_avbase_is_an_actors_and_label_rescue_source() -> None:
    from amane.crawlers.sites.avbase import AvbaseCrawler
    from amane.enums import MetadataField
    from amane.plugins.models import SourceTrait

    profile = AvbaseCrawler.profile()
    assert SourceTrait.RESCUE in profile.traits
    assert profile.rescue_fields == frozenset({MetadataField.ACTORS, MetadataField.PUBLISHER})  # (fork) 厂牌也能补
    descriptor = profile.to_descriptor()
    assert descriptor.rescue_fields == frozenset({"actors", "publisher"}) and "rescue" in descriptor.traits


@pytest.mark.asyncio
async def test_unknown_number_is_not_found_not_an_unusable_result() -> None:
    """搜不到 = 站内查无此片: 抛 NOT_FOUND, 引擎不把它记成失败站."""
    from unittest.mock import AsyncMock

    from amane.crawlers.http import HttpClient
    from amane.crawlers.models import SearchQuery
    from amane.crawlers.sites.avbase import AvbaseCrawler
    from amane.net.errors import FailureReason, SourceError

    web = AsyncMock()
    web.get_text.return_value = (
        '<html><script id="__NEXT_DATA__" type="application/json">{"props":{"pageProps":{"works":[]}}}</script></html>'
    )
    with pytest.raises(SourceError) as info:
        await AvbaseCrawler(HttpClient(web=web)).fetch(SearchQuery("TSTA-123"))
    assert info.value.reason is FailureReason.NOT_FOUND


# ---------------------------------------------------------------------------------------------------------------------
# (fork) 下架片剧照兜底: 剧照只产出非 DMM 主机、商品编号核对得上的那一组
#
# ``fixtures/avbase/`` 是 2026-12-15 直连 (无代理) 用 curl 现取的真实页面 (Chrome UA, 请求间隔 >= 6 秒, gzip 保存, 未改动):
# ``search_zmen022`` = ``/works?q=ZMEN-022``; ``work_zmen022`` = ``/works/zmen:ZMEN-022`` (duga 商品 ``zmen-0022``, 剧照 10 张);
# ``work_stsk020`` = ``/works/STSK-020`` (duga 商品 ``shirouto39-0020``, 审计里首张 404, 编号核不回本番号);
# ``work_ncac116`` = ``/works/NCAC-116`` (duga 商品 ``shinseiki-0098``, duga 自己的编号, 编号核不回本番号; 两页都靠同页商品的内容旁证认下).
# ---------------------------------------------------------------------------------------------------------------------

FIXTURES = Path(__file__).parent / "fixtures" / "avbase"


def _page(name: str) -> str:
    return gzip.decompress((FIXTURES / f"{name}.html.gz").read_bytes()).decode("utf-8")


def _work(name: str) -> dict[str, Any]:
    props = next_data_props(_page(name))
    assert props is not None
    return props["work"]


def _is_dmm(url: str) -> bool:
    host = urlsplit(url).hostname or ""
    return host.endswith(("dmm.co.jp", "dmm.com"))


def test_duga_stills_with_matching_product_id() -> None:
    meta = build_metadata(_work("work_zmen022"), url="https://www.avbase.net/works/zmen:ZMEN-022")
    assert meta is not None
    assert len(meta.verified_stills) == 10
    assert (
        meta.verified_stills[0] == "https://pic.duga.jp/unsecure/zmen/0022/cap/0001.jpg"
    )  # 大图 (l), 不是 noauth/scap 小图
    assert not any(_is_dmm(u) for u in meta.verified_stills)
    assert "verified_stills" in meta.model_dump()


@pytest.mark.parametrize(
    ("name", "number", "shop_id"),
    [("work_stsk020", "STSK-020", "shirouto39/0020"), ("work_ncac116", "NCAC-116", "shinseiki/0098")],
)
def test_duga_own_id_corroborated_by_matching_product(name: str, number: str, shop_id: str) -> None:
    """duga 自家编号核不回本番号, 但与同页番号核得上的商品内容一致: 认下它的剧照 (下不到时回合按首张探测整站放弃)."""
    meta = build_metadata(_work(name), url=f"https://www.avbase.net/works/{number}")
    assert meta is not None
    assert len(meta.verified_stills) == 10
    assert all(u.startswith(f"https://pic.duga.jp/unsecure/{shop_id}/cap/") for u in meta.verified_stills)


@pytest.mark.parametrize("name", ["work_stsk020", "work_ncac116"])
def test_duga_own_id_without_matching_product_is_dropped(name: str) -> None:
    """只剩 duga 商品、没有番号核得上的商品旁证: 不产出."""
    products = [p for p in _work(name)["products"] if p.get("source") == "duga"]
    assert products and verified_stills(products, name.removeprefix("work_").upper()) == []


def test_dmm_stills_are_never_produced() -> None:
    products = [
        {
            "product_id": "h_1605stsk00020",
            "source": "fanza",
            "sample_image_urls": [
                {"l": "https://pics.dmm.co.jp/digital/video/h_1605stsk00020/h_1605stsk00020jp-1.jpg"}
            ],
        },
        {
            "product_id": "STSK-020",
            "source": "fanza",
            "sample_image_urls": [{"l": "https://awsimgsrc.dmm.co.jp/pics_dig/digital/video/x/xjp-1.jpg"}],
        },
    ]
    assert verified_stills(products, "STSK-020") == []


@pytest.mark.parametrize(
    ("product_id", "kept"),
    [
        ("zmen-0022", True),  # 前导零不同
        ("ZMEN022", True),  # 无短横线
        ("549ZMEN-022", True),  # 只差开头数字段 (MGS 品番)
        ("zmen-0023", False),
        ("shirouto39-0022", False),
        ("", False),
    ],
)
def test_product_id_check(product_id: str, kept: bool) -> None:
    products = [
        {"product_id": product_id, "sample_image_urls": [{"l": "https://pic.duga.jp/unsecure/a/1/cap/0001.jpg"}]}
    ]
    assert bool(verified_stills(products, "ZMEN-022")) is kept


def test_first_matching_product_with_non_dmm_stills_wins() -> None:
    products = [
        {"product_id": "ZMEN-022", "sample_image_urls": [{"l": "https://pics.dmm.co.jp/a/jp-1.jpg"}]},  # 只有 DMM 图
        {
            "product_id": "zmen-0022",
            "sample_image_urls": [{"s": "https://pic.duga.jp/x/scap/0001.jpg"}],
        },  # 只有小图也取
        {"product_id": "zmen-0022", "sample_image_urls": [{"l": "https://pic.duga.jp/y/cap/0001.jpg"}]},
    ]
    assert verified_stills(products, "ZMEN-022") == ["https://pic.duga.jp/x/scap/0001.jpg"]


@pytest.mark.asyncio
async def test_crawler_end_to_end_with_real_pages() -> None:
    from unittest.mock import AsyncMock

    from amane.crawlers.http import HttpClient
    from amane.crawlers.models import SearchQuery
    from amane.crawlers.sites.avbase import AvbaseCrawler

    pages = {
        "https://www.avbase.net/works?q=ZMEN-022": _page("search_zmen022"),
        "https://www.avbase.net/works/zmen:ZMEN-022": _page("work_zmen022"),
    }
    web = AsyncMock()

    async def get_text(url: str, **_kw: object) -> str:
        return pages[url]

    web.get_text.side_effect = get_text
    meta = await AvbaseCrawler(HttpClient(web=web)).fetch(SearchQuery("ZMEN-022"))
    assert meta is not None
    assert meta.number == "ZMEN-022"
    assert len(meta.verified_stills) == 10 and not any(_is_dmm(u) for u in meta.verified_stills)


@pytest.mark.parametrize("name", ["work_zmen022", "work_stsk020", "work_ncac116"])
def test_extrafanart_keeps_upstream_semantics(name: str) -> None:
    """(fork) ``extrafanart`` 与上游一致 (``_build_images`` 的剧照, 不经商品编号核对), 快照哈希不因本分支变; 核对过的剧照另在 ``verified_stills``."""
    work = _work(name)
    products = [p for p in work["products"] if isinstance(p, dict)]
    meta = build_metadata(work, url="https://www.avbase.net/works/x")
    assert meta is not None
    assert meta.extrafanart == _build_images(products)[2]


def _shop(source: str, product_id: str, title: str, *, volume: str = "120", samples: bool = False) -> dict:
    """(fork) 一件商城商品 (剧照兜底的内容旁证用例)."""
    urls = [{"s": "", "l": f"https://pic.duga.jp/unsecure/maker/{product_id}/cap/0001.jpg"}] if samples else []
    return {
        "source": source,
        "product_id": product_id,
        "title": title,
        "maker": {"name": "テスト社"},
        "label": {"name": "label（レーベル）"},
        "iteminfo": {"volume": volume},
        "sample_image_urls": urls,
    }


@pytest.mark.parametrize(
    ("anchor", "duga", "accepted"),
    [
        # DUGA 用自家编号: 标题 (只差打码字)、片商、时长都对得上
        (("fanza", "h_123tst116", "山の〇景 その2"), ("maker-0098", "山の風景 その2", "121"), True),
        (("mgstage", "300TST-116", "山の風景 その2"), ("maker-0098", "山の風景 その2", "120"), True),
        # 版本标记写在括号里, 不能去掉再比
        (("fanza", "h_123tst116", "山の風景 その2"), ("maker-0098", "【リマスター版】山の風景 その2", "120"), False),
        (("fanza", "h_123tst116", "山の風景 その2"), ("maker-0098", "山の風景 その3", "120"), False),
        (("fanza", "h_123tst116", "山の風景 その2"), ("maker-0098", "山の風景 その2", "60"), False),
        (("fanza", "h_123tst116", "山の風景 その2"), ("maker-0098", "山の風景 その2", ""), False),
        # 没有番号核得上的商品可以旁证
        (("fanza", "h_123tst999", "山の風景 その2"), ("maker-0098", "山の風景 その2", "120"), False),
        # 字母段就是番号字母段而数字不同: 另一个品番
        (("fanza", "h_123tst116", "山の風景 その2"), ("tst-0117", "山の風景 その2", "120"), False),
    ],
)
def test_duga_stills_corroborated_by_content(
    anchor: tuple[str, str, str], duga: tuple[str, str, str], accepted: bool
) -> None:
    """(fork) 编号核不上的 DUGA 商品, 与番号核得上的商品内容一致才认它的剧照."""
    product_id, title, volume = duga
    products = [_shop(*anchor), _shop("duga", product_id, title, volume=volume, samples=True)]
    expected = [f"https://pic.duga.jp/unsecure/maker/{product_id}/cap/0001.jpg"] if accepted else []
    assert verified_stills(products, "TST-116") == expected


@pytest.mark.parametrize(("value", "minutes"), [("118分", 118), ("118", 118), ("1:58:00", 118), ("約118分", None)])
def test_runtime_forms(value: str, minutes: int | None) -> None:
    from amane.crawlers.sites.avbase import parse_runtime

    assert parse_runtime(value) == minutes

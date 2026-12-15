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
        # DMM 封面按 pl → ps 推导海报, 两者各自带高清候选.
        (
            [
                {
                    "image_url": "https://pics.dmm.co.jp/digital/video/abc001/abc001pl.jpg",
                    "thumbnail_url": "https://pics.dmm.co.jp/digital/video/abc001/abc001ps.jpg",
                }
            ],
            [
                "https://awsimgsrc.dmm.co.jp/pics_dig/digital/video/abc001/abc001ps.jpg",
                "https://pics.dmm.co.jp/digital/video/abc001/abc001ps.jpg",
            ],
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


def test_avbase_is_an_actors_only_rescue_source() -> None:
    from amane.crawlers.sites.avbase import AvbaseCrawler
    from amane.enums import MetadataField
    from amane.plugins.models import SourceTrait

    profile = AvbaseCrawler.profile()
    assert SourceTrait.RESCUE in profile.traits
    assert profile.rescue_fields == frozenset({MetadataField.ACTORS})
    descriptor = profile.to_descriptor()
    assert descriptor.rescue_fields == frozenset({"actors"}) and "rescue" in descriptor.traits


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
# ``work_stsk020`` = ``/works/STSK-020`` (duga 商品 ``shirouto39-0020``, 审计里首张 404, 核不回本番号);
# ``work_ncac116`` = ``/works/NCAC-116`` (duga 商品 ``shinseiki-0098``, duga 自己的编号, 核不回本番号).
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


@pytest.mark.parametrize("name", ["work_stsk020", "work_ncac116"])
def test_duga_product_not_matching_number_is_dropped(name: str) -> None:
    """duga 商品编号核不回本番号 (STSK-020 → shirouto39-0020, NCAC-116 → shinseiki-0098): 不产出; 同页 DMM 商品的剧照也剔除."""
    work = _work(name)
    assert any(p.get("source") == "duga" and p.get("sample_image_urls") for p in work["products"])
    meta = build_metadata(work, url="https://www.avbase.net/works/x")
    assert meta is not None
    assert meta.verified_stills == []
    assert "verified_stills" not in meta.model_dump()  # 空时不写进快照 (旧快照哈希不变)
    assert meta.actors or name == "work_ncac116"  # 演员照常 (常规兜底只用它补演员)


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

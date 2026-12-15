"""グローリークエスト官网: 商品页解析, 不存在 (空页) 判定, 番号写法, 番号路由.

夹具是真实页面, 只裁掉页头页脚与侧栏 (保留商品信息区, 不改任何字段); 网络一律假通道.
采集: ``curl -x http://127.0.0.1:25970 "https://www.gloryquest.tv/item.php?id=GVH-801"`` (2026-12-09).
不存在的番号 (``GVH-99999``) 与站内已下架的旧作 (``GVH-001``) 都回 200 的空页.
"""

from __future__ import annotations

from pathlib import Path
from unittest.mock import AsyncMock

import pytest

from amane.crawlers.http import HttpClient
from amane.crawlers.models import FilmActor, MediaMetadata, SearchQuery
from amane.crawlers.sites.gloryquest import GloryQuestCrawler, page_number
from amane.enums import ActorGender
from amane.net.errors import FailureReason, SourceError

FIXTURES = Path(__file__).parent / "fixtures" / "gloryquest"
URL = "https://www.gloryquest.tv/item.php?id=GVH-801"


def _crawler(page: str) -> tuple[GloryQuestCrawler, AsyncMock]:
    web = AsyncMock()
    web.get_text.return_value = (FIXTURES / page).read_text(encoding="utf-8")
    return GloryQuestCrawler(HttpClient(web=web)), web


@pytest.mark.asyncio
async def test_hit_parses_all_fields() -> None:
    crawler, web = _crawler("gvh-801.html")

    result = await crawler.fetch(SearchQuery(number="GVH-801"))

    # 简介是站点原文整段, 只核对首尾与长度, 其余字段全等.
    assert result is not None
    assert result.plot is not None
    assert result.plot.startswith("こんなに可愛くて、こんなにフェラが好きなんて…。")
    assert result.plot.endswith("理想のごっくん生活がここに！＃班長P")
    assert len(result.plot) == 200
    assert result == MediaMetadata(
        number="GVH-801",
        title="舐めたがりカノジョと、いつでもフェラとごっくん生活。",
        actors=[FilmActor(name="福田もも", gender=ActorGender.FEMALE)],
        studio="グローリークエスト",
        release="2025-12-09",
        release_physical="2025-12-09",
        runtime=165,
        directors=["春花幸男"],
        plot=result.plot if result else None,
        # 封面是正反面合一的横版全封, 没有竖版正面地址, 因此不给 poster.
        thumb_urls=["https://www.gloryquest.tv/package/800/gvh801.jpg"],
        source_url=URL,
    )
    web.get_text.assert_awaited_once()
    assert web.get_text.await_args.args == (URL,)


@pytest.mark.asyncio
async def test_empty_page_is_not_found() -> None:
    """不存在的番号回 200, 标题 / 品番 / 简介全空, 封面退化成 ``/package/800/.jpg``: 判成「站里没有这部片」(Q216)."""
    crawler, _ = _crawler("missing.html")

    with pytest.raises(SourceError) as caught:
        await crawler.fetch(SearchQuery(number="GVH-99999"))
    assert caught.value.reason is FailureReason.NOT_FOUND


@pytest.mark.asyncio
@pytest.mark.parametrize("number", ["GVH-801", "gvh801", "GVH801", "GVH 801", "gvh_801"])
async def test_number_spellings_hit_same_page(number: str) -> None:
    crawler, web = _crawler("gvh-801.html")

    assert await crawler._search(SearchQuery(number=number)) == URL
    web.get_text.assert_not_awaited()


@pytest.mark.parametrize(
    ("number", "expected"),
    [("gvh801", "GVH-801"), ("GQE-5", "GQE-005"), ("TKGVH-801", "TKGVH-801"), ("", None), ("GVH", None)],
)
def test_page_number(number: str, expected: str | None) -> None:
    assert page_number(number) == expected


@pytest.mark.parametrize(
    ("number", "accepted"),
    [
        ("GVH-801", True),
        ("gvh801", True),
        ("TKGVH-801", True),
        ("AA-001", False),  # 两字母与泛用短前缀 (占比 <95%) 不进内置表, 用户可走 extra_number_prefixes
        ("SSIS-001", False),
        ("GV-801", False),  # 前缀必须整段相等
        ("", False),
    ],
)
def test_accepts_only_own_prefixes_without_requests(number: str, accepted: bool) -> None:
    crawler, web = _crawler("gvh-801.html")

    assert crawler.accepts(SearchQuery(number=number)) is accepted
    web.get_text.assert_not_awaited()


@pytest.mark.asyncio
async def test_page_with_other_number_is_rejected() -> None:
    """站点把入参转到相近番号的另一部时, 页面自报的品番与请求不一致就是未命中."""
    crawler, _ = _crawler("gvh-801.html")

    assert await crawler.fetch(SearchQuery(number="GVH-802")) is None


@pytest.mark.asyncio
async def test_page_without_number_cell_is_rejected() -> None:
    crawler, web = _crawler("gvh-801.html")
    web.get_text.return_value = web.get_text.return_value.replace("GVH-801", "")

    assert await crawler.fetch(SearchQuery(number="GVH-801")) is None


@pytest.mark.asyncio
async def test_unrecognised_page_without_empty_template_marks_is_a_failure_not_a_miss() -> None:
    """只有空模板的正面特征 (品番行在且值空、封面是 /package/800/.jpg) 才判「站里没有」; 其它没标题的页面 (改版 / 被拦) 仍返回 None."""
    web = AsyncMock()
    web.get_text.return_value = "<html><body><p>Access denied</p></body></html>"
    crawler = GloryQuestCrawler(HttpClient(web=web))
    assert await crawler.fetch(SearchQuery(number="GVH-801")) is None
    # 品番行在、值空, 但封面是正常文件名: 不是空模板 (页面结构变了), 不当查无此片
    page = (
        (FIXTURES / "missing.html").read_text(encoding="utf-8").replace("/package/800/.jpg", "/package/800/gvh801.jpg")
    )
    web.get_text.return_value = page
    assert await crawler.fetch(SearchQuery(number="GVH-801")) is None

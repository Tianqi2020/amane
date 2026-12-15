"""オーロラプロジェクト・アネックス官网: 两步年龄确认, 详情页解析, 不存在判定, 番号路由.

``fixtures/aurora/product.html`` 是手作的最小页面: 只复刻真实详情页的 DOM 结构 (``h1.pro_title`` / ``#product_pkg`` /
``#product_info`` / ``#product_exp``), 值全是虚构的; 该站的真实作品页文案不适合入库. ``missing.html`` 是真实不存在页
(``goods_id=APNS-99999``) 的本文区块, ``age_gate.html`` 是年龄页的最小形态. 年龄确认的两步行为 (第一次入口领会话, 第二次
入口换取确认) 是 2026-12-09 实测: 单次入口后商品页仍回年龄页. 网络一律假通道.

(fork) 下架片剧照兜底的场景图用例要真实页面: ``product_apns058.html.gz`` 是 2026-12-15 直连 (无代理) 用 curl 现取的
``goods_id=APNS-058`` 详情页 (两步年龄确认后取, 桌面浏览器 UA, 请求间隔不小于 5 秒; gzip 保存, 未改动), 页内有 13 张场景图.
"""

from __future__ import annotations

import gzip
from pathlib import Path
from unittest.mock import AsyncMock

import pytest

from amane.crawlers.http import HttpClient
from amane.crawlers.models import FilmActor, MediaMetadata, SearchQuery
from amane.crawlers.sites.aurora import AuroraCrawler, page_number
from amane.enums import ActorGender
from amane.net.errors import FailureReason, SourceError

FIXTURES = Path(__file__).parent / "fixtures" / "aurora"
BASE = "https://www.aurora-pro.com"
ENTRY = f"{BASE}/-/index/p/answer_yes=1/"
PRODUCT = f"{BASE}/shop/-/product/p/goods_id=APAO-999/"


def _page(name: str) -> str:
    return (FIXTURES / name).read_text(encoding="utf-8")


def _crawler(pages: list[str]) -> tuple[AuroraCrawler, list[str]]:
    """按序应答的假通道 (入口与商品页共用一条队列); 返回请求过的 URL."""
    web = AsyncMock()
    queue = list(pages)
    requested: list[str] = []

    async def get_text(url: str, **kwargs: object) -> str:
        requested.append(url)
        assert queue, f"多出的请求: {url}"
        return queue.pop(0)

    web.get_text.side_effect = get_text
    return AuroraCrawler(HttpClient(web=web)), requested


@pytest.mark.asyncio
async def test_hit_parses_all_fields_after_two_step_age_confirmation() -> None:
    home = "<html><body>home</body></html>"
    crawler, requested = _crawler([_page("age_gate.html"), home, _page("product.html")])

    result = await crawler.fetch(SearchQuery(number="APAO-999"))

    assert result == MediaMetadata(
        number="APAO-999",
        title="テスト作品タイトル",
        actors=[
            FilmActor(name="テスト女優A", gender=ActorGender.FEMALE),
            FilmActor(name="テスト女優B", gender=ActorGender.FEMALE),
        ],
        studio="オーロラプロジェクト・アネックス",
        release="2026-12-08",
        release_physical="2026-12-08",
        runtime=120,
        tags=["ドラマ", "総集編・オムニバス"],
        directors=["テスト監督"],
        plot="テスト用の作品紹介 1 行目。\nテスト用の作品紹介 2 行目。",
        thumb_urls=["https://rsc.aurora-pro.com/rsc/imgs/pkg/apao-999/apao-999_open_xl.jpg"],
        source_url=PRODUCT,
    )
    assert requested == [ENTRY, ENTRY, PRODUCT]


@pytest.mark.asyncio
async def test_session_is_confirmed_once_per_crawler() -> None:
    crawler, requested = _crawler(["a", "b", _page("product.html"), _page("product.html")])

    await crawler.fetch(SearchQuery(number="APAO-999"))
    await crawler.fetch(SearchQuery(number="APAO-999"))

    assert requested == [ENTRY, ENTRY, PRODUCT, PRODUCT]


@pytest.mark.asyncio
async def test_age_page_after_confirmation_reconfirms_and_retries_once() -> None:
    gate = _page("age_gate.html")
    crawler, requested = _crawler(["a", "b", gate, "c", "d", _page("product.html")])

    result = await crawler.fetch(SearchQuery(number="APAO-999"))

    assert result is not None
    assert requested == [ENTRY, ENTRY, PRODUCT, ENTRY, ENTRY, PRODUCT]


@pytest.mark.asyncio
async def test_persistent_age_page_reports_age_verification() -> None:
    gate = _page("age_gate.html")
    crawler, _ = _crawler(["a", "b", gate, "c", "d", gate])

    with pytest.raises(SourceError) as excinfo:
        await crawler.fetch(SearchQuery(number="APAO-999"))

    assert excinfo.value.reason is FailureReason.AGE_VERIFICATION


@pytest.mark.asyncio
async def test_missing_product_returns_none() -> None:
    """不存在的品番回 200 的「実行に失敗しました」页."""
    crawler, _ = _crawler(["a", "b", _page("missing.html")])

    assert await crawler.fetch(SearchQuery(number="APNS-99999")) is None


@pytest.mark.asyncio
@pytest.mark.parametrize("number", ["APAO-999", "apao999", "APAO 999"])
async def test_number_spellings_hit_same_page(number: str) -> None:
    crawler, requested = _crawler([])

    assert await crawler._search(SearchQuery(number=number)) == PRODUCT
    assert requested == []


@pytest.mark.parametrize(
    ("number", "expected"), [("apns432", "APNS-432"), ("APAO-5", "APAO-005"), ("", None), ("APNS", None)]
)
def test_page_number(number: str, expected: str | None) -> None:
    assert page_number(number) == expected


@pytest.mark.parametrize(
    ("number", "accepted"),
    [("APNS-432", True), ("apar001", True), ("APNH-001", True), ("AVOP-001", False), ("SSIS-001", False), ("", False)],
)
def test_accepts_only_own_prefixes_without_requests(number: str, accepted: bool) -> None:
    crawler, requested = _crawler([])

    assert crawler.accepts(SearchQuery(number=number)) is accepted
    assert requested == []


@pytest.mark.asyncio
async def test_product_with_other_number_is_rejected() -> None:
    """页面自报的作品番号与请求不一致 (站点转到相近品番) 是未命中."""
    crawler, _ = _crawler(["a", "b", _page("product.html")])

    assert await crawler.fetch(SearchQuery(number="APAO-998")) is None


@pytest.mark.asyncio
async def test_product_without_parsable_number_is_rejected() -> None:
    page = _page("product.html").replace('<a href="/shop/-/list/p/type=1/lbl=APAO/">APAO</a> -999', "未定")
    assert "未定" in page
    crawler, _ = _crawler(["a", "b", page])

    assert await crawler.fetch(SearchQuery(number="APAO-999")) is None


# (fork) 下架片剧照兜底: 官网场景图进快照的独立字段 ``scene_images``, 不写 extrafanart (不改主路由的剧照顺序).
APNS058 = f"{BASE}/shop/-/product/p/goods_id=APNS-058/"


@pytest.mark.asyncio
@pytest.mark.parametrize("number", ["APNS-058", "APNS058", "apns-58"])
async def test_scene_images_go_to_their_own_field(number: str) -> None:
    page = gzip.decompress((FIXTURES / "product_apns058.html.gz").read_bytes()).decode("utf-8")
    crawler, requested = _crawler(["a", "b", page])

    result = await crawler.fetch(SearchQuery(number=number))

    assert result is not None
    assert result.number == "APNS-058"
    assert requested == [ENTRY, ENTRY, APNS058]
    assert result.extrafanart == []
    assert len(result.scene_images) == 13
    assert result.scene_images[0] == (
        "https://www.aurora-pro.com/resource/product/scene/apns-058/apns-058_scene_f01_full_m.jpg"
    )
    assert all(u.endswith("_full_m.jpg") for u in result.scene_images)
    assert len(set(result.scene_images)) == 13
    assert "scene_images" in result.model_dump()


@pytest.mark.asyncio
async def test_page_without_scene_block_has_no_scene_images() -> None:
    crawler, _ = _crawler(["a", "b", _page("product.html")])
    result = await crawler.fetch(SearchQuery(number="APAO-999"))
    assert result is not None
    assert result.scene_images == []
    assert "scene_images" not in result.model_dump()  # 空时不写进快照 (旧快照的哈希不变)

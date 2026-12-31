"""影片版本自动识别 (``release_version.detect``): 柜台认定、登记表顺序、只能手动选的版本、手动选时片长取自哪件商品."""

from typing import Any

import pytest

from amane.config.manager import ReleaseService, ReleaseVersionCategory, ReleaseVersionsConfig
from amane.crawlers.editions import EditionKind
from amane.crawlers.models import MediaMetadata
from amane.enums import SiteName
from amane.release_version.detect import FileFacts, category_matches, detect, product_service, runtime_product

N = "ABC-123"
TITLE = "普通のタイトル"
SPECIAL = TITLE + "【MGSだけのおまけ映像付き+15分】"
CATEGORIES = ReleaseVersionsConfig().categories


def _snap(**fields: Any) -> dict[str, Any]:
    return {"number": N, "title": TITLE, **fields}


DIGITAL = _snap(runtime=120, external_id="abc00123")
MONO = _snap(runtime=120, external_id="118abc123")
MGS_SPECIAL = _snap(runtime=135, title=SPECIAL)


@pytest.mark.parametrize(
    ("site", "fields", "expected"),
    [
        (
            "dmm",
            {"source_url": "https://www.dmm.co.jp/digital/videoa/-/detail/=/cid=abc00123/"},
            ReleaseService.DIGITAL,
        ),
        ("dmm", {"source_url": "https://video.dmm.co.jp/av/content/?id=abc00123"}, ReleaseService.DIGITAL),
        ("dmm", {"source_url": "https://www.dmm.co.jp/mono/dvd/-/detail/=/cid=118abc123/"}, ReleaseService.MONO),
        ("dmm", {"source_url": "https://www.dmm.co.jp/rental/ppr/-/detail/=/cid=abc123r/"}, ReleaseService.RENTAL),
        # 详情页地址优先于商品编号
        (
            "dmm",
            {"source_url": "https://www.dmm.co.jp/mono/dvd/-/detail/=/cid=x/", "external_id": "abc00123"},
            ReleaseService.MONO,
        ),
        ("r18dev", {"external_id": "abc00123"}, ReleaseService.DIGITAL),
        ("r18dev", {"external_id": "118abc123"}, ReleaseService.MONO),
        ("wayback_dmm", {"external_id": "abc123so"}, ReleaseService.MONO),
        # 本来就是 5 位、不以 0 开头: 分不出
        ("r18dev", {"external_id": "abc12345"}, None),
        ("dmm", {}, None),
        ("dmm", {"external_id": "   "}, None),
        # 商品图路径不算依据
        ("dmm", {"poster_urls": ["https://pics.dmm.co.jp/mono/movie/adult/abc123/abc123pl.jpg"]}, None),
        # 非 DMM 一系的站不认柜台
        ("mgstage", {"external_id": "abc00123"}, None),
        ("javbus", {"source_url": "https://www.dmm.co.jp/digital/videoa/"}, None),
    ],
)
def test_product_service(site: str, fields: dict[str, Any], expected: ReleaseService | None) -> None:
    assert product_service(site, MediaMetadata.model_validate(_snap(**fields))) is expected


@pytest.mark.parametrize(
    ("raw", "seconds", "runtime", "name", "alternatives"),
    [
        # 文件对上配信 120 分
        ({"dmm": DIGITAL}, 120 * 60, None, "DMM 数字版", []),
        ({"dmm": MONO}, 120 * 60, None, "DVD", []),
        # 配信与通販片长相同: 登记表靠前的是结果, 另一个列为「也可能是」
        ({"dmm": DIGITAL, "wayback_dmm": MONO}, 120 * 60, None, "DMM 数字版", ["DVD"]),
        # 文件对上 MGS 特典版的 135 分
        ({"dmm": DIGITAL, "mgstage": MGS_SPECIAL}, 135 * 60, None, "MGSTAGE 特典版", []),
        ({"dmm": DIGITAL, "mgstage": MGS_SPECIAL}, 120 * 60, None, "DMM 数字版", []),
        # 文件时长未知: 按影片片长
        ({"dmm": DIGITAL, "mgstage": MGS_SPECIAL}, None, 120, "DMM 数字版", []),
        # (fork) 文件与网上每个来源都对不上: 不按影片片长代选, 版次待定
        ({"dmm": DIGITAL}, 60 * 60, 120, None, []),
        # 片长都对不上: 认不出
        ({"dmm": DIGITAL}, 60 * 60, 90, None, []),
        # 旧 NFO 不算商品; 被判为别的片的快照不算证据
        ({"local_nfo": DIGITAL}, 120 * 60, None, None, []),
        (
            {"dmm": {**DIGITAL, "_identity": {"state": "excluded", "at": "2026-01-01T00:00:00+00:00"}}},
            120 * 60,
            None,
            None,
            [],
        ),
        # 别的站 (登记表没有条件对得上的) 认不出
        ({"javbus": _snap(runtime=120)}, 120 * 60, None, None, []),
        ({}, 120 * 60, None, None, []),
    ],
)
def test_detect(
    raw: dict[str, Any], seconds: float | None, runtime: int | None, name: str | None, alternatives: list[str]
) -> None:
    result = detect(raw, CATEGORIES, FileFacts(seconds=seconds), runtime=runtime)
    assert (result.name, result.alternatives) == (name, alternatives)
    assert result.basis


def test_basis_lists_each_product_once() -> None:
    raw = {"dmm": DIGITAL, "dmm:en": DIGITAL}
    result = detect(raw, CATEGORIES, FileFacts(seconds=120 * 60))
    assert result.basis.count("dmm 配信 普通版 120 分") == 1


def test_manual_only_category_never_matches() -> None:
    dod = next(c for c in CATEGORIES if c.name == "DOD")
    assert not (dod.sites or dod.services or dod.kinds)
    result = detect({"dmm": DIGITAL}, [dod], FileFacts(seconds=120 * 60))
    assert result.name is None
    assert all(not category_matches(dod, p) for p in result.products)


def test_registry_order_decides() -> None:
    """登记表把 DVD 排到配信前面时, 片长相同就认作 DVD: 顺序由用户在设置里调."""
    reordered = sorted(CATEGORIES, key=lambda c: c.name != "DVD")
    result = detect({"dmm": DIGITAL, "wayback_dmm": MONO}, reordered, FileFacts(seconds=120 * 60))
    assert (result.name, result.alternatives) == ("DVD", ["DMM 数字版"])


@pytest.mark.parametrize(
    ("category", "seconds", "key"),
    [
        # 选 MGS 特典版: 文件是普通版长度, 特典版商品被降级, 仍取它的片长
        ("MGSTAGE 特典版", 120 * 60, "mgstage"),
        ("DMM 数字版", 135 * 60, "dmm"),
        ("DOD", 120 * 60, None),
        ("蓝光", 120 * 60, None),
    ],
)
def test_runtime_product(category: str, seconds: float, key: str | None) -> None:
    chosen = next(c for c in CATEGORIES if c.name == category)
    result = detect({"dmm": DIGITAL, "mgstage": MGS_SPECIAL}, CATEGORIES, FileFacts(seconds=seconds))
    product = runtime_product(result, chosen, seconds)
    assert (product.key if product else None) == key


def test_runtime_product_prefers_the_one_fitting_the_file() -> None:
    category = ReleaseVersionCategory(
        name="任意 DMM", sites=[SiteName.DMM, SiteName.WAYBACK_DMM], kinds=[EditionKind.STANDARD]
    )
    raw = {"dmm": _snap(runtime=118, external_id="abc00123"), "wayback_dmm": _snap(runtime=130, external_id="abc123")}
    result = detect(raw, [category], FileFacts(seconds=130 * 60))
    product = runtime_product(result, category, 130 * 60)
    assert product is not None and product.key == "wayback_dmm"


@pytest.mark.parametrize(
    ("categories", "error"),
    [
        ([{"name": "A"}, {"name": " A "}], "版本名称重复: A"),
        ([{"name": ""}], "at least 1 character"),
        ([{"name": "  "}], "版本名称不能为空"),
        ([{"name": "A", "unknown": 1}], "Extra inputs"),
        ([{"name": "A", "sites": ["no_such_site"]}], "sites"),
        ([{"name": "A", "kinds": ["no_such_kind"]}], "kinds"),
    ],
)
def test_registry_validation(categories: list[dict[str, Any]], error: str) -> None:
    with pytest.raises(ValueError, match=error):
        ReleaseVersionsConfig.model_validate({"categories": categories})

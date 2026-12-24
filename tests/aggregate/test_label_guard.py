"""(fork) 厂牌栏抄的是片商名时不采用: DMM / r18dev 明确没有厂牌时, 别的站厂牌与自己片商同名的值不进聚合、不进证据补位."""

from collections import defaultdict

import pytest

from amane.aggregate import aggregate
from amane.aggregate.label_guard import label_copies_maker
from amane.crawlers.models import MediaMetadata, SearchQuery
from amane.enums import SiteName
from tests.aggregate.test_engine import MockCrawler


def _m(studio: str | None = None, publisher: str | None = None) -> MediaMetadata:
    return MediaMetadata(number="X-1", title="t", studio=studio, publisher=publisher)


@pytest.mark.parametrize(
    ("key", "data", "snapshots", "expected"),
    [
        # DMM 快照在、厂牌空, 别的站厂牌 = 自己的片商: 不采用
        ("mgstage", _m("ナチュラルハイ", "ナチュラルハイ"), {"dmm": _m("ナチュラルハイ")}, True),
        # 比对键相同 (全半角 / 大小写) 也算同名
        ("waap", _m("ＶＩＶＩＤ", "vivid"), {"r18dev:jp": _m("VIVID")}, True),
        # r18dev 多个语言快照都空
        ("avbase", _m("A社", "A社"), {"r18dev:jp": _m("A社"), "r18dev:zh_cn": _m("A社")}, True),
        # (fork) 别的来源给了和片商不同名的厂牌: 不采用抄片商名的这个
        ("mgstage", _m("A社", "A社"), {"dmm": _m("A社", "Aレーベル")}, True),
        ("mgstage", _m("A社", "A社"), {"dmm": _m("A社"), "r18dev:jp": _m("A社", "Aレーベル")}, True),
        ("mgstage", _m("A社", "A社"), {"javbus": _m("A社", "Aレーベル")}, True),
        # 别的来源也只是抄它自己的片商 (另一种写法), 或只有旧 NFO 给了别的厂牌: 没有依据
        ("mgstage", _m("A社", "A社"), {"javbus": _m("Ashe", "Ashe")}, False),
        ("mgstage", _m("A社", "A社"), {"local_nfo": _m("A社", "Aレーベル")}, False),
        # DMM / r18dev 没有快照 (没收录 / 被排除记成空结果): 没有「明确没有厂牌」的依据
        ("mgstage", _m("A社", "A社"), {}, False),
        ("mgstage", _m("A社", "A社"), {"dmm": None}, False),
        # 厂牌与片商不同名: 是这个站真写的厂牌
        ("mgstage", _m("A社", "Aレーベル"), {"dmm": _m("A社")}, False),
        # 站自己没有片商, 或没有厂牌
        ("mgstage", _m(None, "A社"), {"dmm": _m("A社")}, False),
        ("mgstage", _m("A社", None), {"dmm": _m("A社")}, False),
        ("mgstage", _m("A社", "  "), {"dmm": _m("A社")}, False),
        # DMM / r18dev 自己的厂牌与片商同名: 网站原值, 照常采用
        ("dmm", _m("TMA", "TMA"), {"dmm": _m("TMA", "TMA")}, False),
        ("r18dev:jp", _m("TMA", "TMA"), {"dmm": _m("TMA")}, False),
    ],
)
def test_label_copies_maker(
    key: str, data: MediaMetadata, snapshots: dict[str, MediaMetadata | None], expected: bool
) -> None:
    assert label_copies_maker(key, data, snapshots) is expected


@pytest.mark.asyncio
@pytest.mark.parametrize(
    ("dmm", "expected_label", "expected_fill"),
    [
        # DMM 明确没有厂牌: mgstage 抄的片商名不采用, 也不进证据补位, 留笔记
        (_m("ナチュラルハイ"), None, []),
        # DMM 有厂牌: 照常取 DMM 的; mgstage 抄的片商名也不进证据补位
        (_m("ナチュラルハイ", "NHDTB"), "NHDTB", ["dmm"]),
        # DMM 没有这部片: mgstage 的值照常采用
        (None, "ナチュラルハイ", ["mgstage"]),
    ],
)
async def test_engine_skips_label_copied_from_maker(
    dmm: MediaMetadata | None, expected_label: str | None, expected_fill: list[str]
) -> None:
    routes = defaultdict(lambda: [SiteName.DMM, SiteName.MGSTAGE])
    crawlers = {
        str(SiteName.DMM): MockCrawler(dmm),
        str(SiteName.MGSTAGE): MockCrawler(_m("ナチュラルハイ", "ナチュラルハイ")),
    }
    result = await aggregate(SearchQuery("X-1"), crawlers, routes)
    assert (result.metadata.publisher or None) == expected_label
    assert result.evidence_fill_sites["publisher"] == expected_fill
    copied = "label_is_maker:mgstage" in result.field_notes.get("publisher", [])
    assert copied is (expected_label is None)

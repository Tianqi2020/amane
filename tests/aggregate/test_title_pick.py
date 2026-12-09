"""聚合取标题: 乱码永不采用; 目标语言为日文时中文写法不当作日文原名; 全链无合格候选时兜底不落空."""

from collections import defaultdict

import pytest

from amane.aggregate import build_graph, execute_graph
from amane.crawlers.models import MediaMetadata, SearchQuery
from amane.enums import Language, MetadataField, SiteName
from tests.aggregate.test_engine import MockCrawler

DMM, BUS, DB = SiteName.DMM, SiteName.JAVBUS, SiteName.JAVDB
JA = "テスト作品の題名"
ZH = "这是测试作品的标题"
BAD = "テスト�作品"


async def _pick(
    titles: dict[SiteName, str], chain: list[SiteName], target: Language | None
) -> tuple[str | None, str | None]:
    graph = build_graph(defaultdict(lambda: list(chain)), {MetadataField.TITLE: target} if target else {})
    crawlers = {str(site): MockCrawler(MediaMetadata(number="X", title=title)) for site, title in titles.items()}
    state = await execute_graph(graph, crawlers, SearchQuery("X"))
    return state.result.title, state.result.field_sources.get(MetadataField.TITLE)


@pytest.mark.asyncio
@pytest.mark.parametrize(
    ("desc", "titles", "chain", "target", "expected"),
    [
        ("目标日文: 链首的中文写法被跳过", {DB: ZH, DMM: JA}, [DB, DMM], Language.JP, (JA, "dmm")),
        ("目标中文: 中文写法正常采用", {DB: ZH, DMM: JA}, [DB, DMM], Language.ZH_CN, (ZH, "javdb")),
        ("未配置目标语言: 不设限", {DB: ZH, DMM: JA}, [DB, DMM], None, (ZH, "javdb")),
        ("乱码候选被跳过", {DMM: BAD, BUS: JA}, [DMM, BUS], Language.JP, (JA, "javbus")),
        ("乱码候选在任何语言下都被跳过", {DMM: BAD, BUS: ZH}, [DMM, BUS], Language.ZH_CN, (ZH, "javbus")),
        (
            "全链只有中文写法: 兜底采用, 标题不落空",
            {DB: ZH, BUS: "这是另一个标题"},
            [DB, BUS],
            Language.JP,
            (ZH, "javdb"),
        ),
        ("兜底也不取乱码", {DMM: BAD, DB: ZH}, [DMM, DB], Language.JP, (ZH, "javdb")),
        ("只有乱码: 不采用", {DMM: BAD}, [DMM], Language.JP, (None, None)),
    ],
    ids=[
        "jp_skip_zh",
        "zh_ok",
        "no_target",
        "skip_garbled",
        "garbled_any_lang",
        "fallback_zh",
        "fallback_not_garbled",
        "only_garbled",
    ],
)
async def test_title_pick(desc, titles, chain, target, expected) -> None:
    assert await _pick(titles, chain, target) == expected, desc

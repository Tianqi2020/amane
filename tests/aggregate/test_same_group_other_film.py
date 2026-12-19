"""(fork) BUG-023 合成形状: 文件 130.2 分; 对的片 (2018) 在 dmm / r18dev / javdb (130 / 131 分), 选错的 2008 年旧片 (115~120 分) 在
javlibrary / avbase / javtrailers / javbus, 存档站 wayback_dmm 也是旧片 (与 dmm 同站点组). 选错片的站不能借同组进主群, 路由顺序也不能让旧片的值混进来."""

from collections import defaultdict

import pytest

from amane.aggregate import aggregate
from amane.aggregate.identity import FileWitness, build_views, judge_sites
from amane.crawlers.models import MediaMetadata, SearchQuery
from tests.aggregate.test_engine import MockCrawler
from tests.aggregate.test_same_number_cross_site import NEW, NUMBER, OLD, _fd, _film

SPEC = {
    "dmm": (2018, 130, NEW),
    "r18dev": (2018, 131, NEW),
    "javdb": (2018, 130, NEW),
    "javlibrary": (2008, 120, OLD),
    "avbase": (2008, 118, OLD),
    "javtrailers": (2008, 115, OLD),
    "wayback_dmm": (2008, 120, OLD),
    "javbus": (2008, 119, OLD),
}


def _spec_film(site: str) -> MediaMetadata:
    year, runtime, (title, actor, studio) = SPEC[site]
    return _film(year, runtime, title, actor, studio, site)


def _sites() -> dict[str, MockCrawler]:
    return {s: MockCrawler(_spec_film(s)) for s in SPEC}


@pytest.mark.asyncio
@pytest.mark.parametrize("old_first", [False, True])
async def test_wrong_film_sites_neither_join_the_main_group_nor_supply_values(old_first: bool) -> None:
    order = list(SPEC)
    if old_first:
        order = [s for s in SPEC if SPEC[s][0] == 2008] + [s for s in SPEC if SPEC[s][0] == 2018]
    result = await aggregate(
        SearchQuery(NUMBER, file_duration=_fd(130.2)),
        _sites(),
        defaultdict(lambda: order),
        witness=FileWitness(file_duration=_fd(130.2)),
    )
    meta = result.metadata
    assert meta.title == NEW[0] and meta.release == "2018-03-08" and meta.studio == NEW[2]
    assert meta.runtime == 130
    assert meta.field_sources["title"] in {"dmm", "r18dev", "javdb"}


def test_same_group_site_with_a_hard_conflict_does_not_join_the_main_group() -> None:
    views = build_views((s, _spec_film(s)) for s in SPEC)
    judgement = judge_sites(views, "dmm", FileWitness(file_duration=_fd(130.2)))
    assert set(judgement.main) == {"dmm", "r18dev", "javdb"}
    assert "wayback_dmm" not in judgement.main

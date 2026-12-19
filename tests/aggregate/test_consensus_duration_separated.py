"""(fork) 同号多部片的跨站一致性核对: 片长分得开就不按站点数定 (BUG-022 / BUG-023 / MDTM-003 形状)."""

from amane.aggregate.identity import build_views
from amane.aggregate.same_number_consensus import judge_consensus
from amane.crawlers.models import FileDuration
from tests.aggregate.test_same_number_cross_site import NEW, OLD, _film


def _fd(minutes: float) -> FileDuration:
    return FileDuration(minutes * 60, 15.0, 10.0)


def _judge(minutes: float, spec: list[tuple[str, int, int, tuple[str, str, str]]]):
    metas = [(site, _film(year, runtime, *who, site)) for site, year, runtime, who in spec]
    return judge_consensus(build_views(metas), _fd(minutes))


def test_bug023_shape_separated_runtime_is_not_overridden_by_site_count() -> None:
    """文件 130.2: 对的片 (2018) 130 / 131 分只在 3 个站, 错的片 (2008) 115~120 分在 5 个站: 片长分得开, 不按站点数推翻."""
    spec = [
        ("dmm", 2018, 130, NEW),
        ("r18dev", 2018, 131, NEW),
        ("javdb", 2018, 130, NEW),
        ("javlibrary", 2008, 120, OLD),
        ("avbase", 2008, 118, OLD),
        ("javtrailers", 2008, 115, OLD),
        ("wayback_dmm", 2008, 120, OLD),
        ("javbus", 2008, 119, OLD),
    ]
    assert _judge(130.2, spec) is None


def test_bug022_shape_separated_runtime_is_not_overridden() -> None:
    spec = [
        ("dmm", 2018, 130, NEW),
        ("r18dev", 2018, 130, NEW),
        ("javbus", 2008, 119, OLD),
        ("javdb", 2008, 119, OLD),
        ("javlibrary", 2008, 119, OLD),
    ]
    assert _judge(130, spec) is None


def test_mdtm003_shape_closest_runtime_wins_over_more_sites() -> None:
    spec = [
        ("dmm", 2018, 113, NEW),
        ("javbus", 2008, 120, OLD),
        ("javdb", 2008, 120, OLD),
        ("mgstage", 2008, 120, OLD),
    ]
    assert _judge(113.4, spec) is None


def test_abf083_tied_runtimes_still_decided_by_independent_site_groups() -> None:
    spec = [
        ("dmm", 2015, 150, OLD),
        ("javlibrary", 2015, 150, OLD),
        ("mgstage", 2024, 150, NEW),
        ("javbus", 2024, 150, NEW),
        ("javdb", 2024, 150, NEW),
    ]
    consensus = _judge(153.3, spec)
    assert consensus is not None and set(consensus.winner) == {"mgstage", "javbus", "javdb"}

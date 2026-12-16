"""同号撞车 (BUG-023): 补救阶段把文件时长算进核对; 片商只作旁证."""

from amane.aggregate.identity import Dimension, Relation, build_views, compare_views
from amane.aggregate.rescue import RescueReason, judge_rescue
from amane.crawlers.models import FileDuration, MediaMetadata

NUMBER = "BUG-023"


def _meta(**kw: object) -> MediaMetadata:
    base: dict[str, object] = {"number": NUMBER}
    base.update(kw)
    return MediaMetadata(**base)  # type: ignore[arg-type]


_WRONG = {"title": "奉行の作品", "release": "2008-03-01", "runtime": 120, "actors": ["別人花子"], "studio": "奉行"}
_RIGHT = {
    "title": "バミューダの作品",
    "release": "2018-12-21",
    "runtime": 131,
    "actors": ["ひなた澪"],
    "studio": "ゴールドバグ",
}


def _file(minutes: float) -> FileDuration:
    return FileDuration(minutes * 60, tolerance_percent=10.0, tolerance_minutes=5.0)


def test_rescue_kept_when_matching_file_duration_and_supported_by_independent_source() -> None:
    refs = build_views([("dmm", _meta(**_WRONG))])
    javdb = _meta(**_RIGHT)
    supporter = build_views([("javbus", _meta(**_RIGHT))])
    verdict = judge_rescue("javdb", javdb, refs, (), _file(130.2), supporter)
    assert verdict.accepted and verdict.supported_by == ("javbus",)
    assert Dimension.DATE in verdict.conflict  # 与错误的主群仍有冲突, 只是不再因此丢弃


def test_rescue_still_discarded_without_independent_support() -> None:
    """只有文件时长吻合 (或只和旧 NFO 吻合) 不够: 没有别的独立来源支持就照旧丢弃."""
    refs = build_views([("dmm", _meta(**_WRONG))])
    verdict = judge_rescue("javdb", _meta(**_RIGHT), refs, (), _file(130.2), [])
    assert not verdict.accepted and verdict.reason is RescueReason.CONFLICT


def test_rescue_discarded_when_file_duration_does_not_tell_them_apart() -> None:
    refs = build_views([("dmm", _meta(**{**_WRONG, "runtime": 128}))])
    supporter = build_views([("javbus", _meta(**_RIGHT))])
    verdict = judge_rescue("javdb", _meta(**_RIGHT), refs, (), _file(130.2), supporter)
    assert not verdict.accepted


def test_supporter_from_the_same_site_group_does_not_count() -> None:
    refs = build_views([("dmm", _meta(**_WRONG))])
    supporter = build_views([("r18dev", _meta(**_RIGHT))])  # 与 dmm 同源, 但它不是 javdb 的同组; 照常可作支持
    assert judge_rescue("javdb", _meta(**_RIGHT), refs, (), _file(130.2), supporter).accepted
    own = build_views([("javdb", _meta(**_RIGHT))])
    assert not judge_rescue("javdb", _meta(**_RIGHT), refs, (), _file(130.2), own).accepted


def test_maker_conflict_only_counts_together_with_another_conflict() -> None:
    a = build_views([("dmm", _meta(**_WRONG))])[0]
    b = build_views([("javdb", _meta(**_RIGHT))])[0]
    pair = compare_views(a, b)
    assert Dimension.MAKER in pair.conflict and pair.relation is Relation.DIFFERENT
    # 同一部片, 只有片商写法不同: 不算冲突
    same = build_views(
        [
            ("dmm", _meta(**{**_RIGHT, "studio": "ゴールドバグ"})),
            ("javdb", _meta(**{**_RIGHT, "studio": "ゴールド バグ株式会社"})),
        ]
    )
    assert not compare_views(same[0], same[1]).conflict
    # 片商写法无从比 (日文对罗马字): 比不出, 不算冲突
    mixed = build_views(
        [("dmm", _meta(**{**_RIGHT, "studio": "ゴールドバグ"})), ("javdb", _meta(**{**_RIGHT, "studio": "Gold Bug"}))]
    )
    assert Dimension.MAKER not in compare_views(mixed[0], mixed[1]).conflict
    # 只有片商不同、其余都一致: 片商单独不构成冲突
    lone = build_views([("dmm", _meta(**{**_RIGHT, "studio": "奉行"})), ("javdb", _meta(**_RIGHT))])
    assert not compare_views(lone[0], lone[1]).conflict

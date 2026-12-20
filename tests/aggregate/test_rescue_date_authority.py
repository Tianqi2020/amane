"""兜底来源的日期冲突: 权威锚在一致方、冲突方全是聚合站且只差日期时不排除 (VDD-001); 兜底结果写的是本片后来的发行日、与它同日的是权威参照时
照样采用, 但日期不供值 (DOCP-290). 快照形状取自真实数据, 番号只是样例."""

from amane.aggregate.identity import build_views
from amane.aggregate.rescue import LATER_RELEASE, judge_rescue
from amane.crawlers.models import MediaMetadata


def _m(number: str, **kw: object) -> MediaMetadata:
    return MediaMetadata.model_validate({"number": number, **kw})


_VDD = "VDD-001"
_VDD_TITLE = "秘書in… ［脅迫スイートルーム］ Secretary Riko（28）"


def _vdd_refs():
    return build_views(
        [
            ("r18dev", _m(_VDD, title=_VDD_TITLE, release="2007-02-21", runtime=99, studio="ドリームチケット")),
            ("javbus", _m(_VDD, title=_VDD_TITLE, release="2006-06-05", runtime=99, studio="ドリームチケット")),
            ("javstash", _m(_VDD, title=_VDD_TITLE, release="2006-06-05", runtime=99, studio="DREAM TICKET")),
        ]
    )


def test_archive_agreeing_with_authority_is_not_outvoted_by_aggregators() -> None:
    archive = _m(_VDD, title=_VDD_TITLE, release="2007-02-21", runtime=99, studio="ドリームチケット")
    verdict = judge_rescue("wayback_dmm", archive, _vdd_refs())
    assert verdict.accepted
    # 与权威参照同日、日期比聚合站晚: 记作后来的发行日 (参照里 r18dev 已经给出同一个日期, 兜底的日期不再需要)
    assert set(verdict.softened) == {"javbus", "javstash"}


def test_majority_rule_ignores_aggregator_date_conflict_when_authority_agrees() -> None:
    from amane.aggregate.identity import Dimension, PairComparison
    from amane.aggregate.rescue import _majority_excludes

    refs = _vdd_refs()
    pairs = [
        (refs[0], PairComparison("r18dev", "x", (Dimension.DATE, Dimension.RUNTIME), ())),
        (refs[1], PairComparison("javbus", "x", (Dimension.RUNTIME,), (Dimension.DATE,))),
        (refs[2], PairComparison("javstash", "x", (Dimension.RUNTIME,), (Dimension.DATE, Dimension.MAKER))),
    ]
    assert not _majority_excludes(pairs)
    pairs[2] = (refs[2], PairComparison("javstash", "x", (), (Dimension.DATE, Dimension.TITLE)))
    assert _majority_excludes(pairs)  # 冲突方不止日期: 照旧


def test_aggregators_against_rescue_still_count_without_authority_backing() -> None:
    # 一致方没有权威参照 (只有一个聚合站同日): 两组对一组照旧排除
    refs = build_views(
        [
            ("jav321", _m(_VDD, title=_VDD_TITLE, release="2007-02-21", runtime=99)),
            ("javbus", _m(_VDD, title=_VDD_TITLE, release="2006-06-05", runtime=99)),
            ("javstash", _m(_VDD, title=_VDD_TITLE, release="2006-06-05", runtime=99)),
        ]
    )
    archive = _m(_VDD, title=_VDD_TITLE, release="2007-02-21", runtime=99)
    assert not judge_rescue("avwiki", archive, refs).accepted


def test_authority_against_rescue_still_excludes() -> None:
    # 冲突方里有权威站: 不适用
    refs = build_views(
        [
            ("dmm", _m(_VDD, title=_VDD_TITLE, release="2006-06-05", runtime=99)),
            ("javbus", _m(_VDD, title=_VDD_TITLE, release="2006-06-05", runtime=99)),
            ("javstash", _m(_VDD, title=_VDD_TITLE, release="2006-06-05", runtime=99)),
        ]
    )
    archive = _m(_VDD, title=_VDD_TITLE, release="2007-02-21", runtime=99)
    assert not judge_rescue("avwiki", archive, refs).accepted


_DOCP = "DOCP-290"
_DOCP_TITLE = "予約半年待ちリピ率100％ 某メンズエステ店 密室×密着 イキ過ぎた禁断サービス"


def test_rescue_with_later_release_date_of_authority_is_accepted_without_dates() -> None:
    refs = build_views(
        [
            ("mgstage", _m(_DOCP, title=_DOCP_TITLE, release="2021-05-07", runtime=215, studio="DOC")),
            ("r18dev", _m(_DOCP, title=_DOCP_TITLE, release="2021-05-07", runtime=215, studio="プレステージ")),
            ("javbus", _m(_DOCP, title=_DOCP_TITLE, release="2021-05-07", runtime=215, studio="DOC")),
            ("dmm", _m(_DOCP, title=_DOCP_TITLE, release="2023-10-31", runtime=216, studio="DOC")),
        ]
    )
    avwiki = _m(_DOCP, title=_DOCP_TITLE, release="2023-10-31", studio="DOC")
    verdict = judge_rescue("avwiki", avwiki, refs)
    assert verdict.accepted
    assert verdict.withhold_dates
    assert any(f"date:{LATER_RELEASE}" in notes for notes in verdict.softened.values())


def test_later_date_without_authority_on_its_side_is_still_a_conflict() -> None:
    refs = build_views(
        [
            ("mgstage", _m(_DOCP, title=_DOCP_TITLE, release="2021-05-07", runtime=215, studio="DOC")),
            ("javbus", _m(_DOCP, title=_DOCP_TITLE, release="2021-05-07", runtime=215, studio="DOC")),
        ]
    )
    avwiki = _m(_DOCP, title=_DOCP_TITLE, release="2023-10-31", studio="DOC")
    assert not judge_rescue("avwiki", avwiki, refs).accepted

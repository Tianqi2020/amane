"""第六批 E 路: 大模型答不了时的「同一部片」规则、``vote`` 不再留待审、旧待审理由里读多数."""

from __future__ import annotations

import pytest

from amane.aggregate.reconcile import (
    DifferenceAssessment,
    DifferenceReason,
    FieldComparison,
    Verdict,
    rule_same_film,
)
from amane.db.models import IdentityVerdict
from amane.enums import MetadataField
from amane.handlers.identity import witness_identity_finding, witness_vote_majority
from amane.handlers.legacy_nfo import RULE_SAME_FILM_NOTE, judge_identity, rule_identity_note
from amane.llm.adjudicator import IdentityRuling, SameFilm, failed_identity

F = MetadataField


def _cmp(
    title: tuple[str, str] = ("最高の愛人と、最高の中出し性交。 9", "最高の愛人と、最高の中出し性交。9"),
    release: tuple[str | None, str | None] = ("2017-01-19", "2017-01-27"),
    runtime: tuple[int | None, int | None] = (133, 130),
) -> list[FieldComparison]:
    return [
        FieldComparison(F.TITLE, Verdict.CONFLICT, *title),
        FieldComparison(F.ACTORS, Verdict.CONFLICT, ["本多由奈"], ["ゆな"]),
        FieldComparison(F.RELEASE, Verdict.CONFLICT, *release),
        FieldComparison(F.RUNTIME, Verdict.CONFLICT, *runtime),
    ]


def test_same_film_rule_needs_title_date_runtime_and_file_to_agree() -> None:
    assert rule_same_film(_cmp(), 132 * 60.0) is not None
    assert rule_same_film(_cmp()) is not None  # 文件时长未知: 其余三项够
    # 任一项对不上都不认
    assert rule_same_film(_cmp(title=("十周年プレミアム 近親相姦ドラマ集", "緊縛飼育 危険な毒花"))) is None
    assert rule_same_film(_cmp(release=("2011-08-20", "2019-04-01"))) is None
    assert rule_same_film(_cmp(release=("2017-01-19", None))) is None
    assert rule_same_film(_cmp(runtime=(133, 90))) is None
    assert rule_same_film(_cmp(runtime=(133, None))) is None
    assert rule_same_film(_cmp(), 60 * 60.0) is None  # 文件时长与两边都差很远
    # 同系列不同卷: 数字不同, 标题不吻合
    assert (
        rule_same_film(_cmp(title=("最高の愛人と、最高の中出し性交。 9", "最高の愛人と、最高の中出し性交。10"))) is None
    )


def test_judge_identity_uses_the_rule_only_when_the_model_could_not_answer() -> None:
    assessment = DifferenceAssessment(reasons=(DifferenceReason.ACTORS_DISJOINT,))
    same = _cmp()
    for no_answer in (None, failed_identity("内容审核拦截")):
        assert judge_identity(assessment, same, no_answer, file_duration=7900.0, min_confidence=0.5) is None
    # 规则判不了: 仍记「不可用」待审
    other = _cmp(release=("2011-08-20", "2019-04-01"))
    finding = judge_identity(
        assessment, other, failed_identity("内容审核拦截"), file_duration=7900.0, min_confidence=0.5
    )
    assert finding is not None and finding.verdict is IdentityVerdict.UNAVAILABLE
    # 模型明确答了的 (不是 / 判不了) 不被规则改写
    for answer in (
        IdentityRuling(same_film=SameFilm.NO, confidence=0.9, reason="不是"),
        IdentityRuling(same_film=SameFilm.UNDECIDED, confidence=0, reason="判不了"),
    ):
        assert judge_identity(assessment, same, answer, file_duration=7900.0, min_confidence=0.5) is not None


def test_rule_same_film_basis_is_left_as_a_note_when_the_model_could_not_answer() -> None:
    """规则认定同一部而没留待审时, 依据 (标题吻合 / 发行日差 / 时长相符) 写成留痕说明, 第二层查得到; 其它情形不写."""
    assessment = DifferenceAssessment(reasons=(DifferenceReason.ACTORS_DISJOINT,))
    for no_answer in (None, failed_identity("内容审核拦截")):
        note = rule_identity_note(assessment, _cmp(), no_answer, file_duration=7900.0)
        assert note is not None and note.startswith(f"{RULE_SAME_FILM_NOTE}:") and "发行日相差 8 天" in note
    # 规则判不了 / 模型明确答了 / 差别不大: 不写
    other = _cmp(release=("2011-08-20", "2019-04-01"))
    assert rule_identity_note(assessment, other, None, file_duration=7900.0) is None
    answer = IdentityRuling(same_film=SameFilm.NO, confidence=0.9, reason="不是")
    assert rule_identity_note(assessment, _cmp(), answer, file_duration=7900.0) is None
    assert rule_identity_note(DifferenceAssessment(reasons=()), _cmp(), None, file_duration=7900.0) is None


def test_a_vote_leaves_no_witness_review_but_a_held_witness_still_does() -> None:
    row = {"site": "prestige", "differences": [{"field": "release", "nfo": "a", "online": "b", "site": "prestige"}]}
    vote = {"decision": "vote", "note": "旧 NFO 与 mgstage、javbus (2 组) 同片, 对立 1 组"}
    assert witness_identity_finding(vote, [], [{**row, "basis": "file_witness"}], 7200.0) is None
    held = witness_identity_finding({"decision": "held", "note": "定不下"}, [row], [], 7200.0)
    assert held is not None and held.difference_reasons == [str(DifferenceReason.WITNESS_CONFLICT)]
    assert witness_identity_finding({"decision": "held"}, [], [], 7200.0) is None


@pytest.mark.parametrize(
    ("reason", "expected"),
    [
        (
            "用户文件的证据推翻了网上来源的多数 (r18dev), 请确认; 旧 NFO 与 dmm、mgstage、javbus (3 组) 同片, 对立 1 组; 没有文件时长印证",
            (3, 1),
        ),
        ("旧 NFO 与 mgstage、javbus (2 组) 同片, 对立 2 组", (2, 2)),
        ("没有这句", None),
        ("", None),
    ],
)
def test_vote_counts_are_read_back_from_old_review_reasons(reason: str, expected: tuple[int, int] | None) -> None:
    assert witness_vote_majority(reason) == expected

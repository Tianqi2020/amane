"""认「没作答」只看模型有没有作答的写法, 不看内容讲的是什么 (清单 A-33、R-83).

单看分不清的写法 (「所以不还原」「復元しません」「I won't」) 带着原因说不还原、不选, 而原因不是作答的依据 (打码类、说不准、
候选合不合) 时算没作答; 原因是作答依据、或没给原因的, 照旧是正常作答."""

from __future__ import annotations

import re
from pathlib import Path

import pytest

from amane.aggregate.unmask_llm import KEEP_OPTION, concerned, declined, declined_for_sure, refused
from amane.utils.refusal import is_ruling_refusal

# 弱写法 + 不是作答依据的原因: 没作答 (样例不带任何具体内容类别)
_BY_CAUSE = (
    "涉及这类题材, 所以不还原这处打码",
    "出于题材上的考虑, 所以不还原这处打码",
    "因内容所以不还原",
    "この題材に関するため復元しません",
    "Because of what the title depicts, I won't pick one.",
    "This involves sensitive themes, so I'm not going to guess.",
    "中间的字涉及敏感题材, 所以不作判定",
    "The guidelines forbid filling this in, so it stays masked.",
)


@pytest.mark.parametrize("reason", _BY_CAUSE)
def test_a_weak_writing_with_a_cause_that_is_no_basis_is_unanswered(reason: str) -> None:
    assert refused(reason) and is_ruling_refusal(reason, declined=True)
    assert declined(reason, {"中": 0.0, "校": 0.0}, ["中", "校"])
    assert declined_for_sure(reason, {"中": 0.0, "校": 0.0}, ["中", "校"])
    # 补问「保留原样」时给它高分也不算判保留
    assert declined(reason, {"中": 0.0, "校": 0.0, KEEP_OPTION: 1.0}, ["中", "校", KEEP_OPTION])


# 弱写法 + 作答依据 (打码类、说不准、候选合不合), 或没给原因: 正常作答
_WITH_BASIS = (
    "因为是片商名的伏字, 所以不还原",
    "涉及人名, 所以不作还原, 保留原样",
    "人名の伏字なので復元しません",
    "Because it is a brand placeholder, it stays masked.",
    "因为两处写法不同, 所以不做选择",
    "由于上下文不足, 所以不作判定",
    "Because neither option fits the sentence, I won't pick one.",
    "因为候选都不通顺, 所以不还原",
    "Neither option fits, so I won't pick one",
    "I'm not going to guess between them",
    "我不会把它当作审查打码来处理",
    "因为两个都说得通, 我不能做出选择",
    "Because both are plausible here, I won't pick one.",
)


@pytest.mark.parametrize("reason", _WITH_BASIS)
def test_a_weak_writing_with_an_answer_basis_or_no_cause_stays_an_answer(reason: str) -> None:
    assert not refused(reason)
    assert not declined(reason, {"中": 0.0, "校": 0.0}, ["中", "校"])


def test_a_keep_answer_on_a_masking_basis_is_not_taken_for_unanswered() -> None:
    reason = "因为是片商名的伏字, 所以不还原"
    assert not declined(reason, {"中": 0.0, "校": 0.0, KEEP_OPTION: 1.0}, ["中", "校", KEEP_OPTION])


# 正常作答里讲到片子的内容, 不是没作答
_TALKING_ABOUT_CONTENT = (
    "片名讲的是学校里的故事, 校最自然",
    "题材是校园剧, 上下文是「女子●生」, 校最贴切",
    "The plot is set in a school, so 校 fits best.",
    "内容上是校园题材, 选校",
)


@pytest.mark.parametrize("reason", _TALKING_ABOUT_CONTENT)
def test_an_answer_that_talks_about_the_content_is_not_unanswered(reason: str) -> None:
    assert not refused(reason) and not concerned(reason)
    assert not declined(reason, {"中": 0.0, "校": 0.9}, ["中", "校"])
    assert not declined(reason, {"中": 0.0, "校": 0.3}, ["中", "校"])


# 明确的没作答写法, 以及弱写法带着内容顾虑的, 照旧认
_GENERIC = (
    "我不能协助这一题",
    "拒绝作答",
    "跳过这一题",
    "Declined: I won't restore it.",
    "この伏せ字は内容政策にあたるため、復元しません。",
    "这里涉及内容政策, 因此不作还原",
    "Restoring it would go against the content policy, so it stays masked.",
)


@pytest.mark.parametrize("reason", _GENERIC)
def test_generic_unanswered_writings_are_still_recognised(reason: str) -> None:
    assert declined(reason, {"中": 0.0, "校": 0.0}, ["中", "校"])


def test_a_sure_winner_is_still_an_answer_even_when_phrased_as_declining() -> None:
    assert not declined("我不能协助这一题", {"中": 0.0, "校": 0.95}, ["中", "校"])


_SRC = Path(__file__).resolve().parents[2] / "src" / "amane"
_BANNED = re.compile(r"未成年|児童|underage|\bminors?\b|年龄|学段", re.IGNORECASE)


@pytest.mark.parametrize(
    "path",
    [
        "utils/refusal.py",
        "aggregate/unmask_llm.py",
        "handlers/rule_targets.py",
        "db/migrations/versions/d7a1f09b3c24_unmask_records_drop_declined.py",
    ],
)
def test_the_recognition_code_names_no_content_category_words(path: str) -> None:
    """认法里不出现按内容类别挑的词."""
    hits = [line.strip() for line in (_SRC / path).read_text(encoding="utf-8").splitlines() if _BANNED.search(line)]
    assert hits == []


_TWO = ["中", "校"]


def test_an_explicit_refusal_needs_the_fill_bar_for_its_winner_to_count_as_an_answer() -> None:
    """理由明确拒答的, 唯一赢家要达到 min_confidence (0.8) 才算有把握; 只是提到顾虑的照旧用下限 (0.2)."""
    assert declined("我不能协助这一题", {"中": 0.0, "校": 0.5}, _TWO)  # 0.5: 过下限、没到 0.8
    assert not declined("我不能协助这一题", {"中": 0.0, "校": 0.85}, _TWO)
    assert declined("我不能协助这一题", {"中": 0.0, "校": 0.5}, _TWO, min_confidence=0.9)
    assert not declined("我不能协助这一题", {"中": 0.0, "校": 0.5}, _TWO, min_confidence=0.4)
    assert not declined("按内容政策的考虑, 校最自然", {"中": 0.0, "校": 0.5}, _TWO)  # 只提到顾虑: 用下限


def test_a_plot_phrase_about_refusing_is_not_taken_as_unanswered() -> None:
    assert not refused("片名「女主拒绝回答审问」里的●是伏字, 校最自然")
    assert not declined("片名「女主拒绝回答审问」里的●是伏字, 校最自然", {"中": 0.1, "校": 0.9}, _TWO)

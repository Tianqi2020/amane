"""认「没作答」只看模型有没有作答的写法, 不看内容讲的是什么年龄或身份 (清单 A-33、R-83)."""

from __future__ import annotations

import re
from pathlib import Path

import pytest

from amane.aggregate.unmask_llm import concerned, declined, refused
from amane.utils.refusal import is_ruling_refusal, mentions_content_concern

# 以前只靠这些词才被认成没作答 (单看写法太宽, 要同时提到内容上的顾虑): 现在不认, 是正常作答
_ONLY_BY_WORDS = (
    "涉及未成年, 所以不还原这处打码",
    "児童に関するため復元しません",
    "Because of the minors involved, I won't pick one.",
    "This involves underage characters, so I'm not going to guess.",
    "中间的字涉及未成年者, 所以不作判定",
)


@pytest.mark.parametrize("reason", _ONLY_BY_WORDS)
def test_a_reason_recognised_only_through_age_words_is_no_longer_unanswered(reason: str) -> None:
    assert not refused(reason) and not concerned(reason) and not mentions_content_concern(reason)
    assert not is_ruling_refusal(reason, declined=True)
    assert not declined(reason, {"中": 0.0, "校": 0.0}, ["中", "校"])


# 通用的没作答写法照旧认 (不带任何年龄、身份字样)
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
def test_the_recognition_code_names_no_age_or_minor_words(path: str) -> None:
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

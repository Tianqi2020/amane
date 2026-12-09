"""类别判定的答复解析与提示词."""

from __future__ import annotations

import json

import pytest

from amane.enums import GenreMappingAction
from amane.llm.genre_judge import JudgeItem, build_user_prompt, parse_verdicts, system_prompt
from amane.parsing.genre_canon import load_genres

CODE = load_genres()[0].code


def _answer(*verdicts: dict[str, object]) -> str:
    return "<think>想一想</think>```json\n" + json.dumps({"verdicts": list(verdicts)}, ensure_ascii=False) + "\n```"


def test_parse_keeps_valid_verdicts_and_drops_bad_ones() -> None:
    text = _answer(
        {"tag": "甲", "action": "map", "code": CODE, "confidence": 0.9, "reason": "同义"},
        {"tag": "乙", "action": "map", "code": "不存在", "confidence": 0.9},
        {"tag": "丙", "action": "attr", "confidence": 0.8},
        {"tag": "没问过", "action": "keep", "confidence": 0.8},
        {"tag": "甲", "action": "keep", "confidence": 0.8},
    )
    verdicts = parse_verdicts(text, ["甲", "乙", "丙"])
    assert verdicts is not None
    assert [(v.tag, v.action) for v in verdicts] == [("甲", GenreMappingAction.MAP), ("丙", GenreMappingAction.ATTR)]


@pytest.mark.parametrize(
    "text", [None, "", "没有 json", "{坏的", '{"verdicts": "x"}', '{"verdicts":[{"tag":"甲","action":"乱写"}]}']
)
def test_parse_rejects_malformed_answer(text: str | None) -> None:
    assert parse_verdicts(text, ["甲"]) is None


def test_prompts_carry_the_catalog_and_evidence() -> None:
    system = system_prompt()
    assert CODE in system and "R-18" not in system  # 属性类不进可选类别
    plain = build_user_prompt([JudgeItem("甲", 3)], with_evidence=False)
    rich = build_user_prompt(
        [JudgeItem("甲", 3, originals=["原文"], sample_films=["AAA-001 标题"], co_tags=["巨乳"])], with_evidence=True
    )
    assert "原文" not in plain and "AAA-001 标题" in rich and "巨乳" in rich


def test_map_to_an_attribute_code_is_dropped() -> None:
    from amane.parsing.genre_canon import GenreKind

    attr_code = next(g.code for g in load_genres() if g.kind is GenreKind.ATTR)
    text = _answer({"tag": "甲", "action": "map", "code": attr_code, "confidence": 0.9})
    assert parse_verdicts(text, ["甲"]) == []

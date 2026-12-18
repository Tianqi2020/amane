from amane.db.repo_types import FacetProfile
from amane.llm.facet_dedup import SYSTEM_PROMPT, DedupItem, build_user_prompt, parse_groups


def test_prompt_carries_profile_and_allows_undecided() -> None:
    profile = FacetProfile(
        studios=[("SOD", 3)], publishers=[("SODスター", 2)], series_ids=["12345"], year_min=2018, year_max=2020
    )
    prompt = build_user_prompt([DedupItem(name="甲", count=3, prefixes=("SDDE",), profile=profile.render())], [])
    assert "证据: 片商 SOD(3); 厂牌 SODスター(2); DMM系列编号 12345; 年份 2018-2020" in prompt
    assert "undecided" in SYSTEM_PROMPT and "拿不准的哪里都不要出现" not in SYSTEM_PROMPT


def test_parse_undecided_group() -> None:
    text = '{"groups": [], "undecided": [{"names": ["甲", "乙"], "confidence": 0.2, "reason": "证据少"}]}'
    [group] = parse_groups(text, ["甲", "乙"]) or []
    assert group.undecided and group.reason == "证据少" and not group.different

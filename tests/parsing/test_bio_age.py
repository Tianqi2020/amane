"""人物简介里「现在多少岁」的写法去掉, 过去某件事发生时的年龄留着."""

import pytest

from amane.crawlers.actor.models import ActorMetadata
from amane.parsing.bio_age import strip_current_age


@pytest.mark.parametrize(
    ("raw", "expected"),
    [
        (
            "试验花子（Shiken Hanako），1999年1月30日出生，27岁，身高160厘米。",
            "试验花子（Shiken Hanako），1999年1月30日出生，身高160厘米。",
        ),
        ("花子，2003年11月30日出生，22岁；身高153厘米。", "花子，2003年11月30日出生；身高153厘米。"),
        ("花子(Hanako),2002年7月13日出生,23岁,身高158厘米。", "花子(Hanako),2002年7月13日出生,身高158厘米。"),
        ("花子，2003年8月15日出生，22岁。\n所属事务所是试验社。", "花子，2003年8月15日出生。\n所属事务所是试验社。"),
        ("花子は1999年1月30日生まれ（27歳）、東京都出身。", "花子は1999年1月30日生まれ、東京都出身。"),
        ("1995-08-29 (31歲)", "1995-08-29"),
        ("花子出生于2002年7月7日，现年20岁。", "花子出生于2002年7月7日。"),
        ("今年32岁的花子是一位模特。", "花子是一位模特。"),
        ("今年30歲嘅花子，之前係賽車女郎。\n年齡：30歲\n身高：160cm", "花子，之前係賽車女郎。\n身高：160cm"),
        ("「花子」今年19岁，外型亮丽。", "「花子」外型亮丽。"),
        ("她年仅21岁，但已经展现出了才华。", "她已经展现出了才华。"),
        ("Hanako Shiken is a 30 year old JAV Idol.", "Hanako Shiken is a JAV Idol."),
        ("Hanako Shiken is a 20-year-old actress.", "Hanako Shiken is an actress."),
        ("年齡：30歲", None),
        ("", ""),
        (None, None),
    ],
)
def test_current_age_is_removed(raw: str | None, expected: str | None) -> None:
    assert strip_current_age(raw) == expected
    assert strip_current_age(expected) == expected  # 幂等
    assert ActorMetadata(overview=raw).overview == expected  # 旧快照重新校验时同样经过


@pytest.mark.parametrize(
    "text",
    [
        "花子は20歳でAVデビュー。",
        "初体験は16歳の時、相手は同級生。",
        "花子于34岁时出道。",
        "2013年8月17日，年仅12岁的中学一年级生花子开始以别的名义活动。",
        "她年仅18岁，就以新人身份出道。",
        "第一次经历是在大学一年级（18岁），到出道为止经历过的人数是两人。",
        "1999年1月30日出生，20岁时出道。",
        "人妻花子（29岁），通过保养维持身材。",  # 出片时的年龄, 分不清: 不动
        "She was a 20 year old student when she debuted.",
        "2018年今年の新人賞を受賞した。",
    ],
)
def test_past_ages_are_kept(text: str) -> None:
    assert strip_current_age(text) == text

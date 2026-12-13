"""译文残留假名的判定 (``llm/term_keep``): 只有专有名词才算合法保留, 常用词、助词与活用碎片、整句都不算."""

from __future__ import annotations

import pytest

from amane.llm.term_keep import MIN_KEPT_LEN, is_proper_noun, judge_residue, kana_residue

LONG = "，她在这场没有退路的调教里一步步失去了抵抗的力气，现场的所有人都屏住了呼吸。"


@pytest.mark.parametrize(
    ("run", "source", "expected"),
    [
        # 专有名词: 两侧是括号 / 句首句尾 / 标点, 片假名造词, 够长
        ("イラマリオネット", "喉イラマ人形（イラマリオネット）。小柄な身体", True),
        ("ウルトラスーパーショー", "番組「ウルトラスーパーショー」に出演。", True),
        ("ウルトラスーパーショー", "ウルトラスーパーショー", True),
        ("ウルトラスーパーショー", "出演: ウルトラスーパーショー、他", True),
        # 常用外来语 / 常用词 (括号里也不算): 太短、类别表里有、叠词、纯平假名
        ("マッサージ", "「マッサージ」を受ける", False),
        ("ナンパ", "「ナンパ」される", False),
        ("ナース", "「ナース」の制服", False),
        ("エステ", "「エステ」に通う", False),
        ("おっぱい", "「おっぱい」を見せる", False),
        ("ドキドキ", "「ドキドキ」が止まらない", False),
        ("ムチムチ", "「ムチムチ」の身体", False),
        ("いちゃいちゃ", "「いちゃいちゃ」する", False),
        # 助词 / 动词活用的碎片: 前后紧挨汉字或平假名
        ("でおねだり", "全裸でおねだり", False),
        ("しくイク", "激しくイク瞬間", False),
        ("ウルトラスーパーショー", "ウルトラスーパーショーに出演", False),
        ("ウルトラスーパーショー", "新ウルトラスーパーショー", False),
        # 带谓语词尾的一句话
        ("マジックはあります", "「マジックはあります」", False),
        # 原文里没有的 (模型编造 / 只译了一半)
        ("マジカルナイトショー", "「ミラクルナイトショー」", False),
    ],
)
def test_is_proper_noun(run: str, source: str, expected: bool) -> None:
    assert is_proper_noun(run, source) is expected


def test_min_kept_len_documented() -> None:
    assert MIN_KEPT_LEN == 5


@pytest.mark.parametrize(
    ("translated", "source", "kept", "failed"),
    [
        (
            "喉性交人偶（イラマリオネット）" + LONG,
            "喉イラマ人形（イラマリオネット）。小柄な身体",
            ["イラマリオネット"],
            [],
        ),
        (
            "在深夜的综艺节目「ウルトラスーパーショー」中出场" + LONG,
            "番組「ウルトラスーパーショー」に出演",
            ["ウルトラスーパーショー"],
            [],
        ),
        # 整句漏译: 失败
        (
            "【成人式マジックはあります】「今天我来" + LONG,
            "【成人式マジックはあります】「今日は",
            [],
            ["マジックはあります"],
        ),
        # 活用碎片 / 常用词留在译文里: 失败
        ("她全裸でおねだり" + LONG, "彼女は全裸でおねだり", [], ["でおねだり"]),
        ("那一瞬间激しくイク瞬间" + LONG, "激しくイク瞬間", [], ["しくイク"]),
        ("提供「マッサージ」服务" + LONG, "「マッサージ」を提供", [], ["マッサージ"]),
        # 主体没译: 全部失败
        ("ウルトラスーパーショー登场", "「ウルトラスーパーショー」登場", [], ["ウルトラスーパーショー"]),
        # 没有残留 / 分隔线 / 注音
        ("她在公司里工作。", "彼女は会社で働く。", [], []),
        ("结束了！！\nーーーーーーーーーー\n从小一起", "終わり！！\nーーーーーーーーーー\n", [], []),
        ("堀田真央（ほったまお）在MOODYZ出道", "堀田真央（ほったまお）がデビュー", [], []),
        ("", "", [], []),
    ],
)
def test_judge_residue(translated: str, source: str, kept: list[str], failed: list[str]) -> None:
    judgement = judge_residue(translated, source, ())
    assert (list(judgement.kept), list(judgement.failed)) == (kept, failed)


def test_judge_residue_ignores_actor_names() -> None:
    translated = "木下ひまり主演的作品，在「ウルトラスーパーショー」登场" + LONG
    judgement = judge_residue(translated, "木下ひまり主演、「ウルトラスーパーショー」に登場。", ["木下ひまり"])
    assert list(judgement.kept) == ["ウルトラスーパーショー"] and judgement.failed == ()
    assert kana_residue("木下ひまり主演", ["木下ひまり"]) == []
    # 译文里姓写法不同、假名部分相同 (SONE-544「宇野みれい」)
    assert kana_residue("宇野さくらこ小千", ["東雲さくらこ"]) == []


def test_three_kana_is_not_residue() -> None:
    assert kana_residue("在这里吃カラダ", []) == []

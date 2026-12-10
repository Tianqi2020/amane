"""名字的文字 / 语言判断: 假名、简繁、新旧字形、来源站平局裁决、判不了的情形."""

import json
from pathlib import Path

import pytest

from amane.utils.script_lang import NameScript, guess_name_script

FIXTURE = Path(__file__).parent / "data" / "dev_actor_names.json"


@pytest.mark.parametrize(
    ("name", "script"),
    [
        ("つぼみ", NameScript.JA),
        ("ワンダフル", NameScript.JA),
        ("ｻﾝﾌﾟﾙ", NameScript.JA),
        ("中出し", NameScript.JA),  # 含假名的词
        ("Nozomi Ishihara", NameScript.EN),
        ("SODクリエイト", NameScript.JA),  # 假名汉字多于字母
        ("SOD女子社員", NameScript.MIXED),  # 汉字与字母相当, 没有主要文字
        ("Studio 無修正のみ", NameScript.MIXED),
        ("123", NameScript.OTHER),
        ("한국", NameScript.OTHER),
        ("", NameScript.OTHER),
    ],
)
def test_script_without_sources(name: str, script: NameScript) -> None:
    assert guess_name_script(name).script is script


@pytest.mark.parametrize(
    ("name", "script", "evidence"),
    [
        ("沢北杏南", NameScript.JA, "沢"),  # 日本新字体: 中文没有这个写法
        ("楽園", NameScript.JA, "楽"),
        ("畑中", NameScript.JA, "畑"),  # 和制汉字
        ("泽北杏南", NameScript.ZH_HANS, "泽"),
        ("张雨", NameScript.ZH_HANS, "张"),
        ("澤北杏南", NameScript.ZH_HANT, "澤"),  # 日本新字体对应的旧字形
        ("條內", NameScript.ZH_HANT, "條內"),
        ("國分", NameScript.ZH_HANT, "國"),
    ],
)
def test_han_by_glyph(name: str, script: NameScript, evidence: str) -> None:
    guess = guess_name_script(name)
    assert guess.script is script
    assert evidence in guess.basis


@pytest.mark.parametrize("name", ["石原希望", "国分", "条内", "愛", "張雨", "中出"])
def test_ambiguous_han_is_not_guessed(name: str) -> None:
    """条、内、国 是简体, 也是日本新字体; 愛、張 是繁体, 日文也用: 字形没有证据, 没有来源就标汉字."""
    guess = guess_name_script(name)
    assert guess.script is NameScript.HAN
    assert guess.basis


def test_conflicting_glyphs_are_not_guessed() -> None:
    """日文独有字与简体独有字同时出现: 互相矛盾, 判不了."""
    guess = guess_name_script("泽桜")
    assert guess.script is NameScript.HAN
    assert "矛盾" in guess.basis


@pytest.mark.parametrize(
    ("sites", "kind", "script"),
    [
        (["dmm"], None, NameScript.JA),
        (["sougouwiki", "local_nfo"], "actor", NameScript.JA),
        (["javbus"], "actor", NameScript.HAN),  # 中文版站点的演员名多是日文原样, 不算中文来源
        (["javbus"], "tag", NameScript.ZH),  # 标签才是中文
        (["javdb", "llm"], "tag", NameScript.ZH),
        (["llm"], "actor", NameScript.ZH),
        (["wikipedia"], "actor", NameScript.HAN),  # wikipedia 不算中文站
        (["r18dev:jp"], "actor", NameScript.JA),  # 语言后缀优先
        (["r18dev:zh_cn"], "actor", NameScript.ZH),
        (["javbus:jp"], "tag", NameScript.JA),
        (["dmm", "r18dev:zh_cn"], "actor", NameScript.HAN),  # 两边都有
        (["dmm", "javbus"], "tag", NameScript.HAN),
        (["unknown-site"], None, NameScript.HAN),
        ([], None, NameScript.HAN),
    ],
)
def test_ambiguous_han_follows_source_language(sites: list[str], kind: str | None, script: NameScript) -> None:
    assert guess_name_script("石原希望", sites, kind).script is script


def test_old_glyph_with_a_japanese_source_is_japanese() -> None:
    assert guess_name_script("澤北杏南", ["dmm"]).script is NameScript.JA
    assert guess_name_script("澤北杏南", ["dmm", "javbus"]).script is NameScript.JA
    assert guess_name_script("澤北杏南", ["javbus"], "tag").script is NameScript.ZH_HANT
    assert guess_name_script("澤北杏南").script is NameScript.ZH_HANT


def test_glyph_evidence_beats_sources() -> None:
    """字形有证据时不看来源: 简体独有字即使只来自日文站也标简体."""
    assert guess_name_script("泽北杏南", ["dmm"]).script is NameScript.ZH_HANS
    assert guess_name_script("沢北杏南", ["javbus"]).script is NameScript.JA


@pytest.mark.parametrize("name", ["中里美穂", "東凛", "奥田咲", "本庄鈴", "八蜜凛", "宍戸里帆", "柊木里音"])
def test_japanese_kanji_in_jis_are_not_simplified_evidence(name: str) -> None:
    """穂、凛、奥、鈴 等字 zhconv 认作简体, 但日文字符集里有: 不能因此标简体."""
    assert guess_name_script(name, ["dmm"]).script is not NameScript.ZH_HANS
    assert guess_name_script(name).script is not NameScript.ZH_HANS


def test_dev_library_actor_names_from_japanese_sources_are_never_simplified() -> None:
    """开发库全部演员名 (只读导出, 连同给出它们的快照键): 来源只有日文站的纯汉字名不能标成简体; 整体也没有简体."""
    names: dict[str, list[str]] = json.loads(FIXTURE.read_text(encoding="utf-8"))
    assert len(names) > 700
    japanese_only = 0
    for name, sites in names.items():
        guess = guess_name_script(name, sites, "actor")
        if sites and all(
            site.split(":")[0] in {"dmm", "local_nfo", "official", "r18dev", "javlibrary"} for site in sites
        ):
            japanese_only += 1
        assert guess.script is not NameScript.ZH_HANS, (name, sites, guess)
    assert japanese_only > 0

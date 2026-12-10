"""名字的文字 / 语言判断: 假名、简繁、新旧字形、来源站平局裁决、判不了的情形."""

import pytest

from amane.utils.script_lang import NameScript, guess_name_script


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
    ("sites", "script"),
    [
        (["dmm"], NameScript.JA),
        (["sougouwiki", "local_nfo"], NameScript.JA),
        (["javbus"], NameScript.ZH),
        (["javdb:zh_cn", "llm"], NameScript.ZH),
        (["dmm", "javbus"], NameScript.HAN),  # 两边都有
        (["unknown-site"], NameScript.HAN),
        ([], NameScript.HAN),
    ],
)
def test_ambiguous_han_follows_source_language(sites: list[str], script: NameScript) -> None:
    assert guess_name_script("石原希望", sites).script is script


def test_old_glyph_only_from_japanese_sites_is_japanese() -> None:
    assert guess_name_script("澤北杏南", ["dmm"]).script is NameScript.JA
    assert guess_name_script("澤北杏南", ["dmm", "javbus"]).script is NameScript.ZH_HANT
    assert guess_name_script("澤北杏南", ["javbus"]).script is NameScript.ZH_HANT


def test_glyph_evidence_beats_sources() -> None:
    """字形有证据时不看来源: 简体独有字即使只来自日文站也标简体."""
    assert guess_name_script("泽北杏南", ["dmm"]).script is NameScript.ZH_HANS
    assert guess_name_script("沢北杏南", ["javbus"]).script is NameScript.JA

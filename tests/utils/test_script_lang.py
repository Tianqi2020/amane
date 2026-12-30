"""名字的文字 / 语言判断: 假名、简繁、新旧字形、来源站平局裁决、判不了的情形."""

import json
import os
from pathlib import Path

import pytest

from amane.utils.script_lang import NameScript, guess_name_script

CASES = Path(__file__).parent / "fixtures" / "script_lang_cases.json"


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
    guess = guess_name_script(name, ["llm"])  # 旧字形只有中文来源在场才判繁体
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
        (["r18dev:zh_cn"], "actor", NameScript.HAN),  # 演员名的 zh 后缀给的是日文原文
        (["r18dev:zh_cn"], "tag", NameScript.ZH),
        (["javbus:jp"], "tag", NameScript.JA),
        (["dmm", "r18dev:zh_cn"], "actor", NameScript.JA),
        (["dmm", "r18dev:zh_cn"], "tag", NameScript.HAN),  # 标签两边都有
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
    assert guess_name_script("澤北杏南").script is NameScript.HAN  # 日本人名也用旧字形, 没有来源不乱标


def test_glyph_evidence_beats_sources() -> None:
    """字形有证据时不看来源: 简体独有字即使只来自日文站也标简体."""
    assert guess_name_script("泽北杏南", ["dmm"]).script is NameScript.ZH_HANS
    assert guess_name_script("沢北杏南", ["javbus"]).script is NameScript.JA


@pytest.mark.parametrize("name", ["中里美穂", "東凛", "奥田咲", "本庄鈴", "八蜜凛", "宍戸里帆", "柊木里音"])
def test_japanese_kanji_in_jis_are_not_simplified_evidence(name: str) -> None:
    """穂、凛、奥、鈴 等字 zhconv 认作简体, 但日文字符集里有: 不能因此标简体."""
    assert guess_name_script(name, ["dmm"]).script is not NameScript.ZH_HANS
    assert guess_name_script(name).script is not NameScript.ZH_HANS


def _load_cases() -> list[dict[str, object]]:
    return json.loads(CASES.read_text(encoding="utf-8"))


@pytest.mark.parametrize("case", _load_cases(), ids=lambda c: f"{c['name']}|{','.join(c['sites'])}|{c['kind']}")
def test_curated_cases(case: dict[str, object]) -> None:
    """人工挑的公开艺名 / 片商名 / 标签 (tests/utils/fixtures/script_lang_cases.json), 带预期结果."""
    guess = guess_name_script(str(case["name"]), case["sites"], str(case["kind"]))  # type: ignore[arg-type]
    assert guess.script.value == case["expected"], guess


def test_japanese_sourced_han_names_are_mostly_japanese() -> None:
    """来源里有日文站的纯汉字名, 判成 [日] 的比例要高; 不能退成 [汉字], 更不能判成简体."""
    scripts = [
        guess_name_script(str(c["name"]), c["sites"], str(c["kind"])).script  # type: ignore[arg-type]
        for c in _load_cases()
        if c["kind"] == "actor" and any(site.split(":")[0] in {"dmm", "local_nfo", "r18dev"} for site in c["sites"])  # type: ignore[attr-defined]
    ]
    assert len(scripts) >= 20
    assert scripts.count(NameScript.JA) / len(scripts) >= 0.9


def test_zh_suffix_is_chinese_evidence_only_for_tags() -> None:
    """r18dev:zh_cn 给的演员名 / 片商名是日文原文, 不算中文证据; 标签的中文后缀才算."""
    assert guess_name_script("石原希望", ["r18dev:jp", "r18dev:zh_cn"], "actor").script is NameScript.JA
    assert guess_name_script("石原希望", ["r18dev:zh_cn"], "actor").script is NameScript.HAN
    assert guess_name_script("石原希望", ["r18dev:zh_cn"], "studio").script is NameScript.HAN
    assert guess_name_script("中出", ["r18dev:zh_cn"], "tag").script is NameScript.ZH


@pytest.mark.parametrize("name", ["里", "叶", "岩", "凛", "奥", "庄", "遥", "啓", "栢", "峯"])
def test_single_japanese_name_chars_are_not_chinese_evidence(name: str) -> None:
    """日文名常用字: 既不判简体 / 繁体, 也不凭 Shift_JIS 判成日文独有 (港台也用的字); 来源是日文站才标日."""
    assert guess_name_script(name).script in {NameScript.HAN, NameScript.JA}
    assert guess_name_script(name, ["dmm"], "actor").script is NameScript.JA


def test_kanji_that_are_used_in_hong_kong_are_not_japan_only() -> None:
    """栢、峯、啓、衞、裏、眞 港台在用 (Big5-HKSCS), 不能凭它们判成日文."""
    for name in ("張栢芝", "衞裏眞"):
        assert guess_name_script(name).script is not NameScript.JA


@pytest.mark.parametrize("name", ["开关养", "圣宁", "复灵"])
def test_simplified_chars_missing_from_cp932_are_simplified_evidence(name: str) -> None:
    """JIS X 0213 收了、日文实际不用的简体字 (开关养圣宁复灵) 仍是简体证据."""
    assert guess_name_script(name).script is NameScript.ZH_HANS


def test_old_glyph_only_without_chinese_source_is_undecided() -> None:
    assert guess_name_script("竹內真琴", ["javlibrary"], "actor").script is NameScript.HAN
    assert guess_name_script("麻豆傳媒", ["llm"], "studio").script is NameScript.ZH_HANT


def test_dev_library_actor_names_local_only() -> None:
    """开发库全部演员名 (仓库外的夹具, 环境变量 AMANE_DEV_NAMES_FIXTURE 指向; 没设就跳过): 没有简体, 日文站来源的多半标日."""
    path = os.environ.get("AMANE_DEV_NAMES_FIXTURE")
    if not path or not Path(path).is_file():
        pytest.skip("要开发库导出的演员名单 (私有数据, 不进仓库), CI 不跑; 本机设 AMANE_DEV_NAMES_FIXTURE")
    names: dict[str, list[str]] = json.loads(Path(path).read_text(encoding="utf-8"))
    japanese = [
        guess_name_script(name, sites, "actor").script
        for name, sites in names.items()
        if any(site.split(":")[0] in {"dmm", "local_nfo", "r18dev"} for site in sites)
    ]
    assert NameScript.ZH_HANS not in {guess_name_script(n, s, "actor").script for n, s in names.items()}
    assert japanese
    assert japanese.count(NameScript.JA) / len(japanese) >= 0.9

"""名称中文版的取值规则: 字形转换、去读音、多来源一致、机翻结果检查、决定顺序."""

from __future__ import annotations

import pytest

from amane.db.localized_name_models import LocalizedName, LocalizedNameStatus, NameOrigin
from amane.enums import Language, NameKind
from amane.localized_names.generate import check_machine_output, decide, recognized_for_actor
from amane.localized_names.rules import agree, fold, rule_value, source_key
from amane.localized_names.sources import parse_mdcx_actor_xml, wiki_labels

ZH = Language.ZH_CN
TW = Language.ZH_TW


@pytest.mark.parametrize(
    ("text", "target", "expected"),
    [
        ("三上悠亜", ZH, "三上悠亚"),
        ("三上悠亜", TW, "三上悠亞"),
        ("佐々木明", ZH, "佐佐木明"),
        ("斎藤 架乃由羅", ZH, "斋藤 架乃由罗"),
        # 括号里的假名不当读音去掉 (多是所属公司), 整个名字走公认 / 机翻
        ("BAZOOKA（バズーカ）", ZH, None),
        ("人妻（ホットエンターテイメント）", ZH, None),
        ("撃（MAD）", ZH, "击（MAD）"),
        ("変態紳士倶楽部", ZH, "变态绅士俱乐部"),
        ("伊東美姫", ZH, "伊东美姬"),
        ("三浜唯", ZH, "三浜唯"),  # 浜 也是中文字 (沙家浜), 不折
        ("S1 NO.1 STYLE", ZH, "S1 NO.1 STYLE"),
        ("美人妻 痴漢電車", ZH, "美人妻 痴汉电车"),
        ("佐々木あき", ZH, None),
        ("ムーディーズ", ZH, None),
        ("ナンパ（なんぱ）", ZH, None),
        ("", ZH, None),
        ("   ", ZH, None),
    ],
)
def test_rule_value(text: str, target: Language, expected: str | None) -> None:
    assert rule_value(text, target) == expected


def test_source_key_ignores_outer_spaces_only() -> None:
    assert source_key(" 三上悠亜 ") == source_key("三上悠亜")
    assert source_key("三上悠亜") != source_key("三上 悠亜")
    assert len(source_key("x")) == 32


@pytest.mark.parametrize(
    ("candidates", "min_sources", "expected"),
    [
        ({"mdcx": ["三上悠亚"], "wiki": ["三上悠亞"]}, 2, "三上悠亚"),
        ({"mdcx": ["葵司"], "wiki": ["葵 司"]}, 2, "葵司"),
        ({"mdcx": ["三上悠亚"]}, 2, None),
        ({"mdcx": ["三上悠亚"], "wiki": ["别人"]}, 2, None),
        ({"mdcx": ["三上悠亚", "别人"], "wiki": ["三上悠亚"]}, 2, None),
        ({"mdcx": ["みかみ"], "wiki": ["みかみ"]}, 2, None),
        ({"mdcx": ["三上悠亚"], "wiki": ["三上悠亚"]}, 3, None),
        ({"mdcx": [""], "wiki": ["  "]}, 2, None),
    ],
)
def test_agree(candidates: dict[str, list[str]], min_sources: int, expected: str | None) -> None:
    got = agree(candidates, ZH, min_sources=min_sources)
    assert (got.value if got is not None else None) == expected


def test_fold_compares_glyph_and_spacing() -> None:
    assert fold("葵 つかさ", ZH) == fold("葵つかさ", ZH)
    assert fold("佐々木", ZH) == fold("佐佐木", ZH)
    assert fold("三上悠亞", ZH) == fold("三上悠亚", ZH)


MDCX = """<?xml version='1.0' encoding='utf-8'?>
<actor>
  <a zh_cn="三上悠亚" zh_tw="三上悠亞" jp="三上悠亜" keyword=",三上悠亜," />
  <a zh_cn="葵司" zh_tw="葵司" jp="葵つかさ" keyword=",葵つかさ,葵司," href="x" />
  <a zh_cn="葵司" zh_tw="葵司" jp="葵つかさ" keyword=",dup," />
  <a zh_cn="つぼみ" zh_tw="つぼみ" jp="つぼみ" keyword=",つぼみ," />
  <a zh_cn="&#26126;&#37324;" zh_tw="明里" jp="明里つむぎ" />
  <a zh_cn="" jp="空" />
  <!ENTITY lol "lol">
</actor>"""


def test_parse_mdcx_keeps_only_usable_chinese() -> None:
    assert parse_mdcx_actor_xml(MDCX, ZH) == {"三上悠亜": ["三上悠亚"], "葵つかさ": ["葵司"], "明里つむぎ": ["明里"]}
    assert parse_mdcx_actor_xml(MDCX, TW)["三上悠亜"] == ["三上悠亞"]
    assert parse_mdcx_actor_xml("not xml at all", ZH) == {}


@pytest.mark.parametrize(
    ("raw", "expected"),
    [
        (
            {"wikipedia": {"name_labels": {"ja": "葵つかさ", "zh": "葵司", "zh-tw": "葵司", "en": "Tsukasa Aoi"}}},
            ["葵司"],
        ),
        ({"wikidata": {"name_labels": {"ja": "葵 つかさ", "zh-hans": "葵司"}}}, ["葵司"]),
        # 维基实体的日文标签是别的艺名: 中文标签可能是那个艺名的写法, 不收.
        ({"wikipedia": {"name_labels": {"ja": "管野しずか", "zh": "管野静香"}}}, []),
        ({"wikipedia": {"name_labels": {"zh": "葵司"}}}, []),
        ({"wikipedia": {"aliases": ["葵司"]}}, []),
        ({"wikipedia": {"name_labels": {"ja": "葵つかさ", "zh": "あおい"}}}, []),
        ({}, []),
    ],
)
def test_wiki_labels(raw: dict[str, dict[str, object]], expected: list[str]) -> None:
    assert wiki_labels(raw, "葵つかさ", ZH) == expected


def _row(
    origin: NameOrigin, status: LocalizedNameStatus = LocalizedNameStatus.OK, value: str | None = "x"
) -> LocalizedName:
    return LocalizedName(
        kind=NameKind.ACTOR, source_key="", source_text="t", target=ZH, value=value, origin=origin, status=status
    )


def test_decide_order() -> None:
    recognized = recognized_for_actor("葵つかさ", ZH, mdcx={"葵つかさ": ["葵司"]}, wiki=["葵司"], min_sources=2)
    assert recognized is not None
    got = decide(NameKind.ACTOR, "葵つかさ", ZH, existing=None, recognized=recognized, machine_allowed=True)
    assert got.draft is not None and (got.draft.value, got.draft.origin) == ("葵司", NameOrigin.RECOGNIZED)
    # 手动的不动.
    manual = decide(
        NameKind.ACTOR, "葵つかさ", ZH, existing=_row(NameOrigin.MANUAL), recognized=recognized, machine_allowed=True
    )
    assert manual.draft is None and not manual.needs_machine
    # 纯汉字: 字形转换为准, 公认的另一写法只记依据.
    other = recognized_for_actor("神納花", ZH, mdcx={"神納花": ["管野静香"]}, wiki=["管野静香"], min_sources=2)
    han = decide(NameKind.ACTOR, "神納花", ZH, existing=None, recognized=other, machine_allowed=True)
    assert han.draft is not None and (han.draft.value, han.draft.origin) == ("神纳花", NameOrigin.RULE)
    assert "recognized_other" in han.draft.evidence
    # 含假名、没有公认: 已有成功的机翻沿用, 失败的 / 没有的要机翻, 不允许机翻的种类不排.
    kept = decide(
        NameKind.ACTOR, "あおい", ZH, existing=_row(NameOrigin.MACHINE), recognized=None, machine_allowed=True
    )
    assert kept.draft is None and not kept.needs_machine
    # 已有公认行, 这一轮公认来源缺席: 保留, 不要机翻也不删.
    stays = decide(
        NameKind.ACTOR, "あおい", ZH, existing=_row(NameOrigin.RECOGNIZED), recognized=None, machine_allowed=True
    )
    assert stays.draft is None and not stays.needs_machine and not stays.drop
    failed = _row(NameOrigin.MACHINE, LocalizedNameStatus.FAILED, None)
    assert decide(NameKind.ACTOR, "あおい", ZH, existing=failed, recognized=None, machine_allowed=True).needs_machine
    assert not decide(
        NameKind.STUDIO, "ムーディーズ", ZH, existing=None, recognized=None, machine_allowed=False
    ).needs_machine


@pytest.mark.parametrize(
    ("kind", "text", "output", "expected"),
    [
        (NameKind.ACTOR, "あおい", "葵", ("葵", None)),
        (NameKind.ACTOR, "あおい", "蒼井（あおい）", (None, "kana_left")),
        (NameKind.ACTOR, "あおい", "あおい", (None, "unchanged")),
        (NameKind.ACTOR, "あおい", "", (None, "empty")),
        (NameKind.ACTOR, "あおい", None, (None, "empty")),
        (NameKind.SERIES, "ナンパ", "这是一个非常非常长的解释性回答而不是名字本身", (None, "too_long")),
        (NameKind.SERIES, "ナンパ", "搭訕", ("搭讪", None)),
        (NameKind.TITLE, "妻が寝取られた", "妻子被夺走了", ("妻子被夺走了", None)),
        (NameKind.TITLE, "妻が寝取られた", "妻が寝取られた。", (None, "kana_left")),
    ],
)
def test_check_machine_output(
    kind: NameKind, text: str, output: str | None, expected: tuple[str | None, str | None]
) -> None:
    assert check_machine_output(kind, text, output, ZH) == expected

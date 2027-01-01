"""旧 NFO 生成型标签的判定、拼坏标签的拆分."""

import pytest

from amane.config import NfoTagRule
from amane.enums import NfoTagCategory, NfoTagElement
from amane.parsing.generated_tags import (
    GLUED_PART_TAG,
    clean_imported_tags,
    is_generated_tag,
    is_promo_tag,
    number_prefixes,
    split_glued_tag,
)
from amane.utils.name_key import match_key

_TAG = NfoTagElement.TAG
DEFAULTS = {
    NfoTagCategory.GENRES: NfoTagRule(element=NfoTagElement.BOTH, template="{value}"),
    NfoTagCategory.STUDIO: NfoTagRule(element=_TAG, template="片商:{value}"),
    NfoTagCategory.PUBLISHER: NfoTagRule(element=_TAG, template="发行商:{value}"),
    NfoTagCategory.DEFINITION: NfoTagRule(element=_TAG, template="分辨率:{value}"),
    NfoTagCategory.FRAME_RATE: NfoTagRule(element=_TAG, template="帧率:{value}"),
    NfoTagCategory.SUBTITLE: NfoTagRule(element=_TAG, template="中文字幕"),
    NfoTagCategory.DISCARDED: NfoTagRule(element=_TAG, template="弃置"),
}
CUSTOM = {
    **DEFAULTS,
    NfoTagCategory.STUDIO: NfoTagRule(element=_TAG, template="[制作]{value}"),
    NfoTagCategory.SUBTITLE: NfoTagRule(element=_TAG, template="内嵌字幕"),
    NfoTagCategory.FRAME_RATE: NfoTagRule(element=_TAG, template="{value}帧"),
    # 非法 (设置校验不允许) 的只有 {value} 写法也不能把所有标签当生成型.
    NfoTagCategory.PUBLISHER: NfoTagRule(element=_TAG, template="{value}"),
}


@pytest.mark.parametrize(
    ("name", "number", "expected"),
    [
        # 无值标记与默认写法 (半角或全角冒号、冒号两侧空白)
        ("中文字幕", None, True),
        ("弃置", None, True),
        ("帧率:60FPS", None, True),
        ("帧率：29.97fps", None, True),
        ("分辨率:1080P", None, True),
        ("分辨率: 4K", None, True),
        ("片商:MOODYZ", None, True),
        ("片商: MOODYZ", None, True),
        ("发行商：MOODYZ DIVA", None, True),
        # 各分类前缀伪标签 (不依赖当前设置)
        ("系列: 某系列", None, True),
        ("导演：某导演", None, True),
        ("演员: 某演员", None, True),
        # 番号前缀样式
        ("116SHN", "116SHN-040", True),
        ("T28", "T28-595", True),
        ("abc", "ABC-123", True),
        ("MIDE", "MIDE-907", True),
        # 促销样式
        ("50％OFFセール第7弾", None, True),
        ("ケイ·エム·プロデュース他30％OFF", None, True),
        ("舞台40%OFF出售", None, True),
        ("SODグループ40％オフセール", None, True),
        ("期间限定セール", None, True),
        ("日替わりセール★", None, True),
        ("オトナのサマーキャンペーン", None, True),
        ("ムーディーズキャンペーン", None, True),
        # 正常标签不动
        ("4K", None, False),
        ("ハイビジョン", None, False),
        ("3P・4P", None, False),
        ("人妻・主婦", None, False),
        ("寝取り・寝取られ・NTR", None, False),
        ("パンスト・タイツ", None, False),
        ("セールスマン", None, False),
        # (fork) 限时促销类别换了叫法; DMM 真类型「ファン感謝・訪問」不算
        ("ネクストグループ感謝祭", None, True),
        ("GW大感謝祭", None, True),
        ("ファン感謝・訪問", None, False),
        ("年末 感謝祭", None, True),
        ("FANZA感謝祭", None, True),
        ("感謝祭", None, False),
        (" 感謝祭 ", None, False),
        ("ファン感謝祭", None, False),
        ("ファン 感謝祭", None, False),
        ("ファン\u3000感謝祭", None, False),
        ("ﾌｧﾝ感謝祭", None, False),
        ("\u3000感謝祭", None, False),
        ("感謝祭2024", None, True),
        ("感謝祭企画", None, True),
        ("ファン大感謝祭", None, True),
        ("SOD感謝祭", None, True),
        ("キャンペーンガール", None, False),
        ("イベント・キャンペーンガール", None, False),
        ("NTR", "ABC-123", False),
        ("116SHN", "ABC-123", False),
        ("T28", "T-123", False),
        ("2020年代前半（DOD）", None, False),
        ("巨乳", "ABC-123", False),
        ("", None, False),
        ("  ", None, False),
        # 冒号前不是已知名字的不算 (备注: 自定义)
        ("备注: 自定义", None, False),
        ("分辨率", None, False),
    ],
)
def test_is_generated_tag(name: str, number: str | None, expected: bool) -> None:
    assert is_generated_tag(name, [DEFAULTS], number) is expected


@pytest.mark.parametrize(
    ("name", "expected"),
    [
        # 当前设置的写法
        ("[制作]某片商", True),
        ("内嵌字幕", True),
        ("60fps帧", True),
        ("29.97 FPS帧", True),
        ("60帧", False),
        # 默认写法依然认 (旧 NFO 是按默认写的)
        ("片商:某片商", True),
        ("中文字幕", True),
        # 只有 {value} 的写法不参与, 帧率写法的值要在取值域里
        ("巨乳", False),
        ("很多帧", False),
        ("[制作]", False),
    ],
)
def test_is_generated_tag_with_custom_rules(name: str, expected: bool) -> None:
    assert is_generated_tag(name, [CUSTOM, DEFAULTS]) is expected


@pytest.mark.parametrize("category", [NfoTagCategory.DEFINITION, NfoTagCategory.FRAME_RATE, NfoTagCategory.STUDIO])
@pytest.mark.parametrize("name", ["4K", "1080P", "60fps", "巨乳"])
def test_bare_value_template_never_matches(category: NfoTagCategory, name: str) -> None:
    """只有 {value} 的写法与影片类型无法区分, 任何分类都不参与匹配 (设置校验之外的兜底)."""
    rules = {**DEFAULTS, category: NfoTagRule(element=_TAG, template="{value}")}
    assert not is_generated_tag(name, [{k: v for k, v in rules.items() if k is category}])


def test_is_generated_tag_ignores_rules_with_empty_template() -> None:
    rules = {**DEFAULTS, NfoTagCategory.SUBTITLE: NfoTagRule(element=NfoTagElement.NONE, template="")}
    assert not is_generated_tag("字幕", [rules])


@pytest.mark.parametrize(
    ("number", "expected"),
    [
        ("116SHN-040", {"116shn"}),
        ("T28-595", {"t28", "t"}),
        ("ABC-123", {"abc"}),
        ("ABC123", {"abc"}),
        ("", set()),
        (None, set()),
    ],
)
def test_number_prefixes(number: str | None, expected: set[str]) -> None:
    # 首段与开头的字母都算 (后者是旧行为: 与番号前缀字母相同的标签丢弃).
    assert number_prefixes(number) == expected


@pytest.mark.parametrize(
    ("name", "expected"),
    [
        ("OL·4P", ["OL", GLUED_PART_TAG]),
        ("中出し·4P", ["中出し", GLUED_PART_TAG]),
        ("単体作品·4P", ["単体作品", GLUED_PART_TAG]),
        ("美乳·4P", ["美乳", GLUED_PART_TAG]),
        # X 本身带中点: 只拆最后的 ·4P
        ("淫乱·ハード系·4P", ["淫乱·ハード系", GLUED_PART_TAG]),
        ("キス·接吻·4P", ["キス·接吻", GLUED_PART_TAG]),
        ("パンスト·タイツ·4P", ["パンスト·タイツ", GLUED_PART_TAG]),
        ("OL・4P", ["OL", GLUED_PART_TAG]),
        ("OL·4p", ["OL", GLUED_PART_TAG]),
        # 正常的分类名与不是这种写法的不动
        ("3P・4P", None),
        ("3P·4P", None),
        ("3P、4P", None),
        ("人妻·主妇", None),
        ("パンスト·タイツ", None),
        ("寝取り・寝取られ・NTR", None),
        ("·4P", None),
        ("··4P", None),
        ("OL·4PX", None),
        ("巨乳", None),
        ("", None),
    ],
)
def test_split_glued_tag(name: str, expected: list[str] | None) -> None:
    assert split_glued_tag(name) == expected


def test_split_glued_tag_requires_known_head_when_asked() -> None:
    known = {match_key("OL"), match_key("淫乱・ハード系")}
    assert split_glued_tag("OL·4P", known) == ["OL", GLUED_PART_TAG]
    assert split_glued_tag("淫乱·ハード系·4P", known) == ["淫乱·ハード系", GLUED_PART_TAG]
    assert split_glued_tag("謎·4P", known) is None
    assert split_glued_tag("OL·4P", set()) is None


@pytest.mark.parametrize(
    ("name", "expected"),
    [
        (name, False)
        for name in (
            "ファン 感謝祭",
            "ファン\u3000感謝祭",
            "ﾌｧﾝ感謝祭",
            "ファン感謝祭",
            " 感謝祭 ",
            "\u3000感謝祭",
            "感謝祭",
            "ファン感謝・訪問",
            "感谢祭",
            " 感谢祭 ",
            "ファン感谢祭",
        )
    ]
    + [
        (name, True)
        for name in (
            "感謝祭2024",
            "感謝祭企画",
            "ファン大感謝祭",
            "SOD感謝祭",
            "GW大感謝祭",
            "年末 感謝祭",
            "ネクストグループ感謝祭",
            "GW大感谢祭",
            "ネクストグループ感谢祭",
        )
    ],
)
def test_thanksgiving_sales_are_promo_tags(name: str, expected: bool) -> None:
    """(fork)"""
    assert is_promo_tag(name) is expected


def test_clean_imported_tags() -> None:
    tags = [
        "116SHN",
        "中文字幕",
        "ハイビジョン",
        "帧率:60FPS",
        "OL·4P",
        "3P・4P",
        "50％OFFセール第7弾",
        "巨乳",
        "巨乳",
        "片商: X",
    ]
    assert clean_imported_tags(tags, [DEFAULTS], "116SHN-040") == ["ハイビジョン", "OL", "3P・4P", "巨乳"]
    assert clean_imported_tags([], [DEFAULTS], None) == []
    # 拆出的部分也要过一遍: 中文字幕·4P 只留 3P・4P, 促销·4P 同理.
    assert clean_imported_tags(["中文字幕·4P", "50％OFFセール·4P", "OL·4P"], [DEFAULTS], None) == [GLUED_PART_TAG, "OL"]


@pytest.mark.parametrize(
    ("tag", "makers", "raws", "expected"),
    [
        pytest.param("ながえSTYLE", ["Nagae Style", "ながえSTYLE"], (), True, id="与发行商同名"),
        pytest.param("ながえSTYLE PREMIUM", ["Nagae Style", "ながえSTYLE premiere"], (), True, id="厂牌加英文后缀"),
        pytest.param("长江STYLE", ["ながえSTYLE"], ("ながえSTYLE",), True, id="库里是译文, 按原文比"),
        pytest.param("长江STYLE", ["ながえSTYLE"], (), False, id="没有原文时译文对不上不判"),
        pytest.param("巨乳", ["ながえSTYLE"], (), False, id="普通标签不受影响"),
        pytest.param("MAX", ["MAX"], (), False, id="太短的厂牌名不判"),
        pytest.param("ながえSTYLE人妻", ["ながえSTYLE"], (), False, id="后缀是日文的是另一个标签"),
        pytest.param("ながえSTYLE", [None, ""], (), False, id="没有片商"),
    ],
)
def test_is_maker_tag(tag: str, makers: list[str | None], raws: tuple[str, ...], expected: bool) -> None:
    from amane.parsing.generated_tags import is_maker_tag

    assert is_maker_tag(tag, makers, raw_names=raws) is expected

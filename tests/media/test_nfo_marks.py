"""NFO 文件相关标记原地补丁: 纯文本变换 (逐字节比对) 与视频旁 NFO 的读写."""

import os
import stat
from pathlib import Path

import pytest

from amane.config import NfoConfig
from amane.enums import NfoTagElement
from amane.media.nfo_marks import (
    FileMarksNfoOutcome,
    PatchOutcome,
    build_rules,
    patch_nfo_discard_mark,
    patch_nfo_file_marks,
    patch_tags,
)

TAG = "中文字幕"
BOTH, GENRE, TAGONLY = NfoTagElement.BOTH, NfoTagElement.GENRE, NfoTagElement.TAG

MDCX = (
    '<?xml version="1.0" encoding="UTF-8" ?>\r\n'
    "<movie>\r\n"
    "  <plot><![CDATA[含 <genre>中文字幕</genre> 的简介]]></plot>\r\n"
    "  <title>ABC-123 标题 & 副标题</title>\r\n"
    "  <actor>\r\n"
    "    <name>演员</name>\r\n"
    "  </actor>\r\n"
    "  <tag>巨乳</tag>\r\n"
    "  <genre>巨乳</genre>\r\n"
    "  <genre>片商: X</genre>\r\n"
    "  <lockdata>true</lockdata>\r\n"
    "</movie>\r\n"
)
LF = MDCX.replace("\r\n", "\n")


def _sub(text: str, tag: str, *, has_subtitle: bool, elements: NfoTagElement):
    """只含字幕规则的纯文本补丁 (其余类别不写)."""
    options = NfoConfig.model_validate(
        {
            "tags": {
                "subtitle": {"element": elements.value, "template": tag},
                "definition": {"element": "none", "template": "x{value}"},
                "frame_rate": {"element": "none", "template": "x{value}"},
            }
        }
    )
    rules = build_rules(options, has_subtitle=has_subtitle, definition_label=None, frame_rate_label=None)
    return patch_tags(text, rules)


def _with(text: str, after: str, extra: str) -> str:
    assert after in text
    return text.replace(after, after + extra, 1)


# (名称, 原文, has_subtitle, tag_elements, 期望结果, 期望文本)
TEXT_CASES: list[tuple[str, str, bool, NfoTagElement, PatchOutcome, str]] = [
    (
        "both 新增: 各自插在最后一个同类元素后",
        LF,
        True,
        BOTH,
        PatchOutcome.CHANGED,
        _with(
            _with(LF, "  <tag>巨乳</tag>\n", "  <tag>中文字幕</tag>\n"),
            "  <genre>片商: X</genre>\n",
            "  <genre>中文字幕</genre>\n",
        ),
    ),
    (
        "genre 新增",
        LF,
        True,
        GENRE,
        PatchOutcome.CHANGED,
        _with(LF, "  <genre>片商: X</genre>\n", "  <genre>中文字幕</genre>\n"),
    ),
    ("tag 新增", LF, True, TAGONLY, PatchOutcome.CHANGED, _with(LF, "  <tag>巨乳</tag>\n", "  <tag>中文字幕</tag>\n")),
    (
        "CRLF: 新行用 CRLF, 其余不变",
        MDCX,
        True,
        GENRE,
        PatchOutcome.CHANGED,
        _with(MDCX, "  <genre>片商: X</genre>\r\n", "  <genre>中文字幕</genre>\r\n"),
    ),
    (
        "已存在不变 (含两侧空白与未转义写法)",
        "<movie>\n  <genre> 中文字幕 </genre>\n</movie>\n",
        True,
        GENRE,
        PatchOutcome.UNCHANGED,
        "<movie>\n  <genre> 中文字幕 </genre>\n</movie>\n",
    ),
    (
        "CDATA 里的同名元素不算已存在",
        LF,
        True,
        GENRE,
        PatchOutcome.CHANGED,
        _with(LF, "  <genre>片商: X</genre>\n", "  <genre>中文字幕</genre>\n"),
    ),
    (
        "无同类元素: 插在根闭合前, 缩进取上一行",
        "<movie>\n  <title>T</title>\n</movie>\n",
        True,
        GENRE,
        PatchOutcome.CHANGED,
        "<movie>\n  <title>T</title>\n  <genre>中文字幕</genre>\n</movie>\n",
    ),
    (
        "无同类元素: 上一行是根开始标签时缩进加两格",
        "<movie>\n</movie>",
        True,
        TAGONLY,
        PatchOutcome.CHANGED,
        "<movie>\n  <tag>中文字幕</tag>\n</movie>",
    ),
    (
        "无同类元素: 上一行是带属性的根开始标签",
        '<movie xmlns="x">\n</movie>\n',
        True,
        TAGONLY,
        PatchOutcome.CHANGED,
        '<movie xmlns="x">\n  <tag>中文字幕</tag>\n</movie>\n',
    ),
    (
        "both 无任何同类元素: 先后两行",
        "<movie>\r\n\t<num>1</num>\r\n</movie>",
        True,
        BOTH,
        PatchOutcome.CHANGED,
        "<movie>\r\n\t<num>1</num>\r\n\t<genre>中文字幕</genre>\r\n\t<tag>中文字幕</tag>\r\n</movie>",
    ),
    (
        "单行 NFO: 就地插入, 不加换行",
        "<movie><title>T</title><genre>A</genre></movie>",
        True,
        GENRE,
        PatchOutcome.CHANGED,
        "<movie><title>T</title><genre>A</genre><genre>中文字幕</genre></movie>",
    ),
    (
        "单行 NFO 无同类元素",
        "<movie><title>T</title></movie>",
        True,
        TAGONLY,
        PatchOutcome.CHANGED,
        "<movie><title>T</title><tag>中文字幕</tag></movie>",
    ),
    (
        "名字相近的 <tagline> 不算 <tag>",
        "<movie>\n  <tagline>中文字幕</tagline>\n</movie>\n",
        True,
        TAGONLY,
        PatchOutcome.CHANGED,
        "<movie>\n  <tagline>中文字幕</tagline>\n  <tag>中文字幕</tag>\n</movie>\n",
    ),
    (
        "XML 声明与注释后取根元素",
        '<?xml version="1.0"?>\n<!-- <x> -->\n<movie>\n</movie>\n',
        True,
        GENRE,
        PatchOutcome.CHANGED,
        '<?xml version="1.0"?>\n<!-- <x> -->\n<movie>\n  <genre>中文字幕</genre>\n</movie>\n',
    ),
    (
        "无字幕删除: 独占一行连换行删去 (both 与 genre 配置都删两种元素)",
        _with(LF, "  <genre>片商: X</genre>\n", "  <genre>中文字幕</genre>\n  <tag>中文字幕</tag>\n"),
        False,
        GENRE,
        PatchOutcome.CHANGED,
        LF,
    ),
    (
        "无字幕删除: 同行多个元素只删元素文本",
        "<movie><genre>A</genre><genre>中文字幕</genre></movie>",
        False,
        BOTH,
        PatchOutcome.CHANGED,
        "<movie><genre>A</genre></movie>",
    ),
    (
        "无字幕删除: CRLF",
        _with(MDCX, "  <genre>片商: X</genre>\r\n", "  <genre>中文字幕</genre>\r\n"),
        False,
        BOTH,
        PatchOutcome.CHANGED,
        MDCX,
    ),
    (
        "无字幕删除: 最后一行无换行",
        "<movie>\n  <genre>A</genre>\n  <genre>中文字幕</genre>",
        False,
        BOTH,
        PatchOutcome.CHANGED,
        "<movie>\n  <genre>A</genre>\n",
    ),
    ("无字幕且无此标签", LF, False, BOTH, PatchOutcome.UNCHANGED, LF),
    (
        "无字幕: 只删值恰好相等的元素",
        "<movie>\n  <genre>中文字幕版</genre>\n</movie>\n",
        False,
        BOTH,
        PatchOutcome.UNCHANGED,
        "<movie>\n  <genre>中文字幕版</genre>\n</movie>\n",
    ),
    (
        "缺根闭合标签 → failed",
        "<movie>\n  <genre>A</genre>\n",
        True,
        TAGONLY,
        PatchOutcome.FAILED,
        "<movie>\n  <genre>A</genre>\n",
    ),
    ("没有任何元素 → failed", "不是 XML", True, GENRE, PatchOutcome.FAILED, "不是 XML"),
]


@pytest.mark.parametrize(
    ("name", "text", "has_subtitle", "elements", "outcome", "expected"), TEXT_CASES, ids=[c[0] for c in TEXT_CASES]
)
def test_patch_subtitle_tag(
    name: str, text: str, has_subtitle: bool, elements: NfoTagElement, outcome: PatchOutcome, expected: str
) -> None:
    result = _sub(text, TAG, has_subtitle=has_subtitle, elements=elements)
    assert result.outcome is outcome
    assert result.text == expected
    assert (result.reason is not None) is (outcome is PatchOutcome.FAILED)


def test_patch_subtitle_tag_escapes_value_and_matches_both_spellings() -> None:
    tag = "字幕 & <中>"
    text = "<movie>\n  <genre>A</genre>\n</movie>"
    added = _sub(text, tag, has_subtitle=True, elements=GENRE)
    assert added.text == "<movie>\n  <genre>A</genre>\n  <genre>字幕 &amp; &lt;中&gt;</genre>\n</movie>"
    assert _sub(added.text, tag, has_subtitle=True, elements=GENRE).outcome is PatchOutcome.UNCHANGED
    bare = "<movie>\n  <genre>字幕 & x</genre>\n</movie>"
    assert _sub(bare, "字幕 & x", has_subtitle=True, elements=GENRE).outcome is PatchOutcome.UNCHANGED
    removed = _sub(added.text, tag, has_subtitle=False, elements=GENRE)
    assert removed.text == text


def test_patch_subtitle_tag_empty_tag_is_noop() -> None:
    result = _sub(LF, "", has_subtitle=True, elements=BOTH)
    assert (result.outcome, result.text) == (PatchOutcome.UNCHANGED, LF)


# ---------------------------------------------------------------- 字幕、分辨率、帧率按类别处理

BASE = "<movie>\n  <genre>A</genre>\n  <tag>A</tag>\n</movie>\n"


def _tags_cfg(**rules: tuple[str, str]) -> NfoConfig:
    """未列出的文件相关类别不写 (element=none); 键为类别名, 值为 (元素, 写法)."""
    defaults = {
        "subtitle": ("none", "中文字幕"),
        "definition": ("none", "分辨率:{value}"),
        "frame_rate": ("none", "帧率:{value}"),
    }
    merged = defaults | rules
    return NfoConfig.model_validate({"tags": {k: {"element": e, "template": t} for k, (e, t) in merged.items()}})


def _lines(*items: tuple[str, str]) -> str:
    """BASE 之后追加若干 (元素, 值) 行."""
    body = "".join(f"  <{kind}>{value}</{kind}>\n" for kind, value in items)
    return "<movie>\n  <genre>A</genre>\n  <tag>A</tag>\n" + body + "</movie>\n"


def _patch(
    text: str, options: NfoConfig, *, subtitle: bool = False, definition: str | None = None, fps: str | None = None
):
    rules = build_rules(options, has_subtitle=subtitle, definition_label=definition, frame_rate_label=fps)
    return patch_tags(text, rules)


# (名称, 原文, 配置, 入参, 期望文本, 期望 added, 期望 removed)
RULE_CASES: list[tuple[str, str, NfoConfig, dict[str, object], str, list[str], list[str]]] = [
    (
        "分辨率新增到 tag",
        BASE,
        _tags_cfg(definition=("tag", "分辨率:{value}")),
        {"definition": "1080P"},
        _lines(("tag", "分辨率:1080P")),
        ["分辨率:1080P"],
        [],
    ),
    (
        "分辨率 both: 两种元素都写",
        BASE,
        _tags_cfg(definition=("both", "分辨率:{value}")),
        {"definition": "2160P"},
        "<movie>\n  <genre>A</genre>\n  <genre>分辨率:2160P</genre>\n  <tag>A</tag>\n  <tag>分辨率:2160P</tag>\n</movie>\n",
        ["分辨率:2160P"],
        [],
    ),
    (
        "替换旧档位 (genre 与 tag 里的旧行都换)",
        _lines(("genre", "分辨率:1080P"), ("tag", "分辨率:1080P")),
        _tags_cfg(definition=("both", "分辨率:{value}")),
        {"definition": "2160P"},
        "<movie>\n  <genre>A</genre>\n  <genre>分辨率:2160P</genre>\n  <tag>A</tag>\n  <tag>分辨率:2160P</tag>\n</movie>\n",
        ["分辨率:2160P"],
        ["分辨率:1080P"],
    ),
    (
        "旧行在 genre, 当前只写 tag: 旧行删去, tag 补上",
        _lines(("genre", "分辨率:720P")),
        _tags_cfg(definition=("tag", "分辨率:{value}")),
        {"definition": "720P"},
        _lines(("tag", "分辨率:720P")),
        ["分辨率:720P"],
        ["分辨率:720P"],
    ),
    (
        "值与位置都相同: 不动",
        _lines(("tag", "分辨率:720P")),
        _tags_cfg(definition=("tag", "分辨率:{value}")),
        {"definition": "720P"},
        _lines(("tag", "分辨率:720P")),
        [],
        [],
    ),
    (
        "分辨率读不出 (None): 不碰已有同类标签",
        _lines(("genre", "分辨率:1080P"), ("tag", "分辨率:480P")),
        _tags_cfg(definition=("tag", "分辨率:{value}")),
        {},
        _lines(("genre", "分辨率:1080P"), ("tag", "分辨率:480P")),
        [],
        [],
    ),
    (
        "只认取值域内的值: 非档位的同前缀标签保留, 档位的被替换",
        _lines(("tag", "分辨率:高清"), ("tag", "分辨率:480P")),
        _tags_cfg(definition=("tag", "分辨率:{value}")),
        {"definition": "720P"},
        _lines(("tag", "分辨率:高清"), ("tag", "分辨率:720P")),
        ["分辨率:720P"],
        ["分辨率:480P"],
    ),
    (
        "取值域含 VR 的 K 档位",
        _lines(("tag", "分辨率:8K"), ("tag", "分辨率:4k")),
        _tags_cfg(definition=("tag", "分辨率:{value}")),
        {"definition": "6K"},
        _lines(("tag", "分辨率:4k"), ("tag", "分辨率:6K")),
        ["分辨率:6K"],
        ["分辨率:8K"],
    ),
    (
        "写法 {value}P: 真实类型标签 VIP 保留, 旧档位换新",
        _lines(("genre", "VIP"), ("genre", "480PP"), ("genre", "P")),
        _tags_cfg(definition=("genre", "{value}P")),
        {"definition": "720P"},
        _lines(("genre", "VIP"), ("genre", "P"), ("genre", "720PP")),
        ["720PP"],
        ["480PP"],
    ),
    (
        "写法 {value}P: 分辨率读不出时 VIP 与旧档位都不动",
        _lines(("genre", "VIP"), ("genre", "480PP")),
        _tags_cfg(definition=("genre", "{value}P")),
        {},
        _lines(("genre", "VIP"), ("genre", "480PP")),
        [],
        [],
    ),
    (
        "写法 {value}fps: 120fps无关 与 60fps 本身保留, 旧帧率换新",
        _lines(("tag", "120fps无关"), ("tag", "60fps"), ("tag", "30fpsfps")),
        _tags_cfg(frame_rate=("tag", "{value}fps")),
        {"fps": "24fps"},
        _lines(("tag", "120fps无关"), ("tag", "60fps"), ("tag", "24fpsfps")),
        ["24fpsfps"],
        ["30fpsfps"],
    ),
    (
        "帧率前缀写法只认 数字fps",
        _lines(("tag", "帧率:高"), ("tag", "帧率:30"), ("tag", "帧率:30fps")),
        _tags_cfg(frame_rate=("tag", "帧率:{value}")),
        {"fps": "60fps"},
        _lines(("tag", "帧率:高"), ("tag", "帧率:30"), ("tag", "帧率:60fps")),
        ["帧率:60fps"],
        ["帧率:30fps"],
    ),
    (
        "元素为 none 但写法非空: 按写法清掉旧行, 不写新的",
        _lines(("genre", "分辨率:1080P"), ("tag", "分辨率:480P"), ("tag", "别的")),
        _tags_cfg(definition=("none", "分辨率:{value}")),
        {"definition": "720P"},
        _lines(("tag", "别的")),
        [],
        ["分辨率:1080P", "分辨率:480P"],
    ),
    (
        "元素为 none 的中文字幕: 清掉旧行, 有字幕也不写",
        _lines(("tag", "中文字幕")),
        _tags_cfg(subtitle=("none", "中文字幕")),
        {"subtitle": True},
        BASE,
        [],
        ["中文字幕"],
    ),
    (
        "模板为空: 不碰已有行",
        _lines(("genre", "分辨率:1080P")),
        _tags_cfg(definition=("tag", "  ")),
        {"definition": "720P"},
        _lines(("genre", "分辨率:1080P")),
        [],
        [],
    ),
    (
        "只有前缀 (没有档位) 不算分辨率标签",
        _lines(("genre", "分辨率"), ("tag", "分辨率:")),
        _tags_cfg(definition=("tag", "分辨率:{value}")),
        {},
        _lines(("genre", "分辨率"), ("tag", "分辨率:")),
        [],
        [],
    ),
    (
        "后缀模板",
        _lines(("genre", "1080P版")),
        _tags_cfg(definition=("genre", "{value}版")),
        {"definition": "720P"},
        "<movie>\n  <genre>A</genre>\n  <genre>720P版</genre>\n  <tag>A</tag>\n</movie>\n",
        ["720P版"],
        ["1080P版"],
    ),
    (
        "帧率新增",
        BASE,
        _tags_cfg(frame_rate=("tag", "帧率:{value}")),
        {"fps": "60fps"},
        _lines(("tag", "帧率:60fps")),
        ["帧率:60fps"],
        [],
    ),
    (
        "帧率替换",
        _lines(("tag", "帧率:30fps")),
        _tags_cfg(frame_rate=("tag", "帧率:{value}")),
        {"fps": "60fps"},
        _lines(("tag", "帧率:60fps")),
        ["帧率:60fps"],
        ["帧率:30fps"],
    ),
    (
        "帧率读不出 (None): 不碰已有同类标签",
        _lines(("tag", "帧率:30fps")),
        _tags_cfg(frame_rate=("tag", "帧率:{value}")),
        {},
        _lines(("tag", "帧率:30fps")),
        [],
        [],
    ),
    (
        "元素为 none 且帧率已知: 清掉旧帧率行",
        _lines(("tag", "帧率:30fps")),
        _tags_cfg(frame_rate=("none", "帧率:{value}")),
        {"fps": "60fps"},
        BASE,
        [],
        ["帧率:30fps"],
    ),
    (
        "字幕按全文匹配: 有字幕新增",
        BASE,
        _tags_cfg(subtitle=("tag", "中文字幕")),
        {"subtitle": True},
        _lines(("tag", "中文字幕")),
        ["中文字幕"],
        [],
    ),
    (
        "字幕: 无字幕删除 (含另一种元素里的)",
        _lines(("genre", "中文字幕"), ("tag", "中文字幕"), ("tag", "中文字幕版")),
        _tags_cfg(subtitle=("tag", "中文字幕")),
        {},
        _lines(("tag", "中文字幕版")),
        [],
        ["中文字幕"],
    ),
    (
        "字幕与分辨率同时变化",
        _lines(("genre", "分辨率:480P"), ("genre", "中文字幕")),
        _tags_cfg(subtitle=("tag", "中文字幕"), definition=("tag", "分辨率:{value}")),
        {"definition": "1080P"},
        _lines(("tag", "分辨率:1080P")),
        ["分辨率:1080P"],
        ["中文字幕", "分辨率:480P"],
    ),
    (
        "有字幕: 字幕、分辨率、帧率一起新增",
        BASE,
        _tags_cfg(
            subtitle=("tag", "中文字幕"), definition=("tag", "分辨率:{value}"), frame_rate=("tag", "帧率:{value}")
        ),
        {"subtitle": True, "definition": "720P", "fps": "24fps"},
        _lines(("tag", "中文字幕"), ("tag", "分辨率:720P"), ("tag", "帧率:24fps")),
        ["中文字幕", "分辨率:720P", "帧率:24fps"],
        [],
    ),
    (
        "旧行在 genre 且恰为应有值: 位置不对仍换到 tag",
        "<movie>\n  <genre>分辨率:1080P</genre>\n</movie>\n",
        _tags_cfg(definition=("tag", "分辨率:{value}")),
        {"definition": "1080P"},
        "<movie>\n  <tag>分辨率:1080P</tag>\n</movie>\n",
        ["分辨率:1080P"],
        ["分辨率:1080P"],
    ),
]


@pytest.mark.parametrize(
    ("name", "text", "options", "kwargs", "expected", "added", "removed"), RULE_CASES, ids=[c[0] for c in RULE_CASES]
)
def test_patch_tags_by_category(
    name: str,
    text: str,
    options: NfoConfig,
    kwargs: dict[str, object],
    expected: str,
    added: list[str],
    removed: list[str],
) -> None:
    result = _patch(text, options, **kwargs)  # type: ignore[arg-type]
    assert result.text == expected
    assert (result.added, result.removed) == (added, removed)
    assert result.outcome is (PatchOutcome.CHANGED if text != expected else PatchOutcome.UNCHANGED)


def test_build_rules_only_manages_file_related_categories() -> None:
    """影片类型、片商、发行商不在补丁范围; 默认配置下只有字幕、分辨率、帧率三条规则."""
    assert len(build_rules(NfoConfig(), has_subtitle=True, definition_label="720P", frame_rate_label="60fps")) == 3
    # 分辨率 / 帧率读不出时对应规则不生成, 补丁不碰它们; 中文字幕检测结果确定, 总是有规则.
    unknown = build_rules(NfoConfig(), has_subtitle=False, definition_label=None, frame_rate_label=None)
    assert len(unknown) == 1
    assert unknown[0].owns("中文字幕") and unknown[0].wanted is None
    # 写法为空才视为不管理; 元素为 none 但写法非空仍生成规则 (只清旧行, 不写新的).
    empty = _tags_cfg(subtitle=("tag", ""), definition=("tag", ""), frame_rate=("tag", ""))
    assert build_rules(empty, has_subtitle=True, definition_label="720P", frame_rate_label="60fps") == []
    rules = build_rules(_tags_cfg(), has_subtitle=True, definition_label="720P", frame_rate_label="60fps")
    assert len(rules) == 3
    assert all(rule.wanted is None for rule in rules)


# ---------------------------------------------------------------- 文件层


def _video(tmp_path: Path, name: str = "ABC-123.mp4") -> Path:
    video = tmp_path / name
    video.write_bytes(b"v")
    return video


def _cfg(
    subtitle: tuple[str, str] = ("genre", "中文字幕"),
    definition: tuple[str, str] = ("none", "分辨率:{value}"),
    frame_rate: tuple[str, str] = ("none", "帧率:{value}"),
    **kw: object,
) -> NfoConfig:
    tags = {
        "subtitle": {"element": subtitle[0], "template": subtitle[1]},
        "definition": {"element": definition[0], "template": definition[1]},
        "frame_rate": {"element": frame_rate[0], "template": frame_rate[1]},
    }
    return NfoConfig.model_validate({"backup_existing": False, "tags": tags, **kw})


async def _patch_file(
    video: Path,
    options: NfoConfig,
    *,
    subtitle: bool,
    definition: str | None = None,
    fps: str | None = None,
    format3d: str | None = None,
):
    return await patch_nfo_file_marks(
        video,
        has_subtitle=subtitle,
        definition_label=definition,
        frame_rate_label=fps,
        format3d=format3d,
        options=options,
    )


@pytest.mark.parametrize(
    ("raw", "has_subtitle", "expected_outcome", "expected_bytes"),
    [
        (
            MDCX.encode(),
            True,
            FileMarksNfoOutcome.CHANGED,
            _with(MDCX, "  <genre>片商: X</genre>\r\n", "  <genre>中文字幕</genre>\r\n").encode(),
        ),
        # BOM 保留
        (
            b"\xef\xbb\xbf" + LF.encode(),
            True,
            FileMarksNfoOutcome.CHANGED,
            b"\xef\xbb\xbf" + _with(LF, "  <genre>片商: X</genre>\n", "  <genre>中文字幕</genre>\n").encode(),
        ),
        (
            b"\xef\xbb\xbf" + _with(LF, "  <genre>片商: X</genre>\n", "  <genre>中文字幕</genre>\n").encode(),
            False,
            FileMarksNfoOutcome.CHANGED,
            b"\xef\xbb\xbf" + LF.encode(),
        ),
        # 无变化: 字节不变
        (MDCX.encode(), False, FileMarksNfoOutcome.UNCHANGED, MDCX.encode()),
        # 缺根闭合: failed 且不改
        (b"<movie>\n<title>A</title>\n", True, FileMarksNfoOutcome.FAILED, b"<movie>\n<title>A</title>\n"),
        # 非 UTF-8: failed 且不改
        (
            "<movie>\n</movie>".encode("gbk") + "字".encode("gbk"),
            True,
            FileMarksNfoOutcome.FAILED,
            "<movie>\n</movie>".encode("gbk") + "字".encode("gbk"),
        ),
    ],
)
@pytest.mark.asyncio
async def test_patch_nfo_file_marks_file(
    tmp_path: Path, raw: bytes, has_subtitle: bool, expected_outcome: FileMarksNfoOutcome, expected_bytes: bytes
) -> None:
    video = _video(tmp_path)
    nfo = tmp_path / "ABC-123.nfo"
    nfo.write_bytes(raw)
    os.utime(nfo, (1_000_000, 1_000_000))

    result = await _patch_file(video, _cfg(), subtitle=has_subtitle)

    assert result.outcome is expected_outcome
    assert result.path == nfo
    assert (result.reason is not None) is (expected_outcome is FileMarksNfoOutcome.FAILED)
    assert nfo.read_bytes() == expected_bytes
    if expected_outcome in (FileMarksNfoOutcome.UNCHANGED, FileMarksNfoOutcome.FAILED):
        assert nfo.stat().st_mtime == 1_000_000
    assert not (tmp_path / "ABC-123.nfo.bak").exists()


@pytest.mark.asyncio
async def test_patch_nfo_file_marks_empty_tags_change_nothing(tmp_path: Path) -> None:
    video = _video(tmp_path)
    nfo = tmp_path / "ABC-123.nfo"
    nfo.write_bytes(MDCX.encode())
    options = _cfg(subtitle=("genre", "  "))
    result = await _patch_file(video, options, subtitle=True, definition="1080P")
    assert result.outcome is FileMarksNfoOutcome.UNCHANGED
    assert nfo.read_bytes() == MDCX.encode()


@pytest.mark.asyncio
async def test_patch_nfo_file_marks_reports_added_and_removed(tmp_path: Path) -> None:
    video = _video(tmp_path)
    nfo = tmp_path / "ABC-123.nfo"
    before = "<movie>\n  <genre>A</genre>\n  <genre>分辨率:480P</genre>\n</movie>\n"
    after = "<movie>\n  <genre>A</genre>\n  <genre>中文字幕</genre>\n  <genre>分辨率:1080P</genre>\n</movie>\n"
    nfo.write_bytes(before.replace("\n", "\r\n").encode())
    options = _cfg(definition=("genre", "分辨率:{value}"))

    result = await _patch_file(video, options, subtitle=True, definition="1080P")

    assert result.outcome is FileMarksNfoOutcome.CHANGED
    assert (result.added, result.removed) == (["中文字幕", "分辨率:1080P"], ["分辨率:480P"])
    assert nfo.read_bytes() == after.replace("\n", "\r\n").encode()


@pytest.mark.parametrize(
    ("files", "expected_outcome", "patched"),
    [
        ({}, FileMarksNfoOutcome.NO_NFO, None),
        # 备份不算 NFO
        ({"ABC-123.nfo.bak": LF}, FileMarksNfoOutcome.NO_NFO, None),
        ({"movie.nfo": LF}, FileMarksNfoOutcome.CHANGED, "movie.nfo"),
        ({"a.nfo": LF, "b.nfo": LF}, FileMarksNfoOutcome.AMBIGUOUS, None),
        # 同名优先
        ({"a.nfo": LF, "ABC-123.nfo": LF}, FileMarksNfoOutcome.CHANGED, "ABC-123.nfo"),
    ],
)
@pytest.mark.asyncio
async def test_patch_nfo_file_marks_locates_like_restore(
    tmp_path: Path, files: dict[str, str], expected_outcome: FileMarksNfoOutcome, patched: str | None
) -> None:
    video = _video(tmp_path)
    for name, content in files.items():
        (tmp_path / name).write_text(content, encoding="utf-8", newline="")

    result = await _patch_file(video, _cfg(), subtitle=True)

    assert result.outcome is expected_outcome
    for name, content in files.items():
        changed = (tmp_path / name).read_text(encoding="utf-8") != content
        assert changed is (name == patched)


@pytest.mark.parametrize("backup_existing", [True, False])
@pytest.mark.asyncio
async def test_patch_nfo_file_marks_backup_once(tmp_path: Path, backup_existing: bool) -> None:
    video = _video(tmp_path)
    nfo = tmp_path / "ABC-123.nfo"
    bak = tmp_path / "ABC-123.nfo.bak"
    nfo.write_bytes(MDCX.encode())
    options = _cfg(backup_existing=backup_existing)

    first = await _patch_file(video, options, subtitle=True)
    assert first.outcome is FileMarksNfoOutcome.CHANGED
    assert bak.exists() is backup_existing
    if backup_existing:
        assert bak.read_bytes() == MDCX.encode()

    # 再去掉字幕: 备份已在, 保持原件不被覆盖.
    second = await _patch_file(video, options, subtitle=False)
    assert second.outcome is FileMarksNfoOutcome.CHANGED
    assert nfo.read_bytes() == MDCX.encode()
    if backup_existing:
        assert bak.read_bytes() == MDCX.encode()


@pytest.mark.asyncio
async def test_patch_nfo_file_marks_unchanged_makes_no_backup(tmp_path: Path) -> None:
    video = _video(tmp_path)
    (tmp_path / "ABC-123.nfo").write_bytes(MDCX.encode())
    result = await _patch_file(video, _cfg(backup_existing=True), subtitle=False)
    assert result.outcome is FileMarksNfoOutcome.UNCHANGED
    assert not (tmp_path / "ABC-123.nfo.bak").exists()


# ---------------------------------------------------------------- 定位 (H3)


@pytest.mark.parametrize(
    ("files", "target", "expected_outcome", "patched"),
    [
        # 平铺目录: B 不能借用 A 的 NFO
        (["A.mp4", "A.nfo", "B.mp4"], "B.mp4", FileMarksNfoOutcome.AMBIGUOUS, None),
        # 同名 NFO 无歧义
        (["A.mp4", "A.nfo", "B.mp4"], "A.mp4", FileMarksNfoOutcome.CHANGED, "A.nfo"),
        # 非同名唯一 NFO: 目录里只有一个视频才认
        (["A.mp4", "movie.nfo", "B.mkv"], "A.mp4", FileMarksNfoOutcome.AMBIGUOUS, None),
        (["A.mp4", "movie.nfo", "poster.jpg", "A.srt"], "A.mp4", FileMarksNfoOutcome.CHANGED, "movie.nfo"),
        # 没有 NFO: 仍是 no_nfo, 不因有别的视频改成不唯一
        (["A.mp4", "B.mp4"], "A.mp4", FileMarksNfoOutcome.NO_NFO, None),
    ],
)
@pytest.mark.asyncio
async def test_patch_nfo_file_marks_unbound_needs_sole_video(
    tmp_path: Path, files: list[str], target: str, expected_outcome: FileMarksNfoOutcome, patched: str | None
) -> None:
    for name in files:
        (tmp_path / name).write_text(LF if name.endswith(".nfo") else "x", encoding="utf-8", newline="")

    result = await _patch_file(tmp_path / target, _cfg(), subtitle=True)

    assert result.outcome is expected_outcome
    for name in files:
        if name.endswith(".nfo"):
            assert ((tmp_path / name).read_text(encoding="utf-8") != LF) is (name == patched)


@pytest.mark.parametrize(
    ("files", "target", "template_nfo", "expected_outcome", "patched"),
    [
        # 模板路径存在: 用它, 即使有同名 NFO
        (["A.mp4", "A.nfo", "tpl.nfo"], "A.mp4", "tpl.nfo", FileMarksNfoOutcome.CHANGED, "tpl.nfo"),
        # 模板路径不存在: 退回同名 NFO
        (["A.mp4", "A.nfo"], "A.mp4", "tpl.nfo", FileMarksNfoOutcome.CHANGED, "A.nfo"),
        # 模板路径不存在: 单视频目录里唯一的 movie.nfo
        (["A.mp4", "movie.nfo"], "A.mp4", "tpl.nfo", FileMarksNfoOutcome.CHANGED, "movie.nfo"),
        # 模板路径不存在: 平铺目录 B 不借用 A 的 NFO
        (["A.mp4", "A.nfo", "B.mp4"], "B.mp4", "tpl.nfo", FileMarksNfoOutcome.AMBIGUOUS, None),
        # 模板路径在不存在的子目录里
        (["A.mp4", "A.nfo"], "A.mp4", "sub/A.nfo", FileMarksNfoOutcome.CHANGED, "A.nfo"),
        # 什么都没有
        (["A.mp4"], "A.mp4", "tpl.nfo", FileMarksNfoOutcome.NO_NFO, None),
        (["A.mp4", "B.mp4"], "A.mp4", "tpl.nfo", FileMarksNfoOutcome.NO_NFO, None),
    ],
)
@pytest.mark.asyncio
async def test_patch_nfo_file_marks_bound_prefers_template_path_then_falls_back(
    tmp_path: Path,
    files: list[str],
    target: str,
    template_nfo: str,
    expected_outcome: FileMarksNfoOutcome,
    patched: str | None,
) -> None:
    for name in files:
        (tmp_path / name).write_text(LF if name.endswith(".nfo") else "x", encoding="utf-8", newline="")

    result = await patch_nfo_file_marks(
        tmp_path / target,
        has_subtitle=True,
        definition_label=None,
        frame_rate_label=None,
        format3d=None,
        options=_cfg(),
        nfo_path=tmp_path / template_nfo,
    )

    assert result.outcome is expected_outcome
    for name in files:
        if name.endswith(".nfo"):
            assert ((tmp_path / name).read_text(encoding="utf-8") != LF) is (name == patched)


# ---------------------------------------------------------------- 写失败 (M4)


def _leftovers(folder: Path) -> list[str]:
    return sorted(p.name for p in folder.iterdir() if p.suffix == ".tmp")


@pytest.mark.parametrize("backup_existing", [False, True])
@pytest.mark.asyncio
async def test_patch_nfo_file_marks_write_failure_keeps_original(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, backup_existing: bool
) -> None:
    """写临时文件失败: 原文件字节不变, 不留临时文件, 不做备份."""
    video = _video(tmp_path)
    nfo = tmp_path / "ABC-123.nfo"
    nfo.write_bytes(MDCX.encode())
    real_write = Path.write_bytes

    def failing_write(self: Path, data: bytes) -> int:
        if self.suffix == ".tmp":
            real_write(self, data[:10])  # 先落下半截, 模拟写到一半磁盘满
            raise OSError("disk full")
        return real_write(self, data)

    monkeypatch.setattr(Path, "write_bytes", failing_write)

    result = await _patch_file(video, _cfg(backup_existing=backup_existing), subtitle=True)

    assert result.outcome is FileMarksNfoOutcome.FAILED
    assert result.reason is not None
    assert "disk full" in result.reason
    assert nfo.read_bytes() == MDCX.encode()
    assert _leftovers(tmp_path) == []
    assert not (tmp_path / "ABC-123.nfo.bak").exists()


@pytest.mark.parametrize("backup_existing", [False, True])
@pytest.mark.asyncio
async def test_patch_nfo_file_marks_replace_failure_restores(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, backup_existing: bool
) -> None:
    """改名顶替失败: 原文件内容保持 (已做的备份改回原名), 临时文件被清掉."""
    video = _video(tmp_path)
    nfo = tmp_path / "ABC-123.nfo"
    nfo.write_bytes(MDCX.encode())
    real_replace = Path.replace

    def failing_replace(self: Path, target: Path) -> Path:
        if self.suffix == ".tmp":
            raise OSError("locked")
        return real_replace(self, target)

    monkeypatch.setattr(Path, "replace", failing_replace)

    result = await _patch_file(video, _cfg(backup_existing=backup_existing), subtitle=True)

    assert result.outcome is FileMarksNfoOutcome.FAILED
    assert result.reason is not None
    assert "locked" in result.reason
    assert nfo.read_bytes() == MDCX.encode()
    assert _leftovers(tmp_path) == []
    assert not (tmp_path / "ABC-123.nfo.bak").exists()


@pytest.mark.parametrize("backup_existing", [False, True])
@pytest.mark.asyncio
async def test_patch_nfo_file_marks_readonly_nfo_leaves_no_temp_file(tmp_path: Path, backup_existing: bool) -> None:
    """原 NFO 只读: 无论写入是否成功, 目录里不留临时文件; 失败时原内容不变."""
    video = _video(tmp_path)
    nfo = tmp_path / "ABC-123.nfo"
    nfo.write_bytes(MDCX.encode())
    nfo.chmod(stat.S_IREAD)
    try:
        result = await _patch_file(video, _cfg(backup_existing=backup_existing), subtitle=True)
        assert _leftovers(tmp_path) == []
        # (Q607) 开着备份也一样: 不改名、不顶替
        assert result.outcome is FileMarksNfoOutcome.FAILED
        assert result.reason is not None and "只读" in result.reason
        assert nfo.read_bytes() == MDCX.encode()
        assert [p.name for p in tmp_path.glob("*.bak")] == []
    finally:
        for path in tmp_path.iterdir():
            path.chmod(stat.S_IWRITE | stat.S_IREAD)


@pytest.mark.asyncio
async def test_patch_nfo_file_marks_replace_and_cleanup_failure_still_restores(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """改名顶替失败后连临时文件也删不掉: 备份先还原成原 NFO, 失败原因仍是改名的原始错误."""
    video = _video(tmp_path)
    nfo = tmp_path / "ABC-123.nfo"
    nfo.write_bytes(MDCX.encode())
    real_replace = Path.replace
    real_unlink = Path.unlink

    def failing_replace(self: Path, target: Path) -> Path:
        if self.suffix == ".tmp":
            raise OSError("locked")
        return real_replace(self, target)

    def failing_unlink(self: Path, missing_ok: bool = False) -> None:
        if self.suffix == ".tmp":
            raise PermissionError("cannot delete")
        real_unlink(self, missing_ok=missing_ok)

    monkeypatch.setattr(Path, "replace", failing_replace)
    monkeypatch.setattr(Path, "unlink", failing_unlink)

    result = await _patch_file(video, _cfg(backup_existing=True), subtitle=True)

    assert result.outcome is FileMarksNfoOutcome.FAILED
    assert result.reason is not None
    assert "locked" in result.reason
    assert "cannot delete" not in result.reason
    assert nfo.read_bytes() == MDCX.encode()
    assert not (tmp_path / "ABC-123.nfo.bak").exists()
    monkeypatch.undo()
    for leftover in tmp_path.glob("*.tmp"):
        leftover.unlink()


@pytest.mark.asyncio
async def test_patch_nfo_file_marks_success_leaves_no_temp_file(tmp_path: Path) -> None:
    video = _video(tmp_path)
    (tmp_path / "ABC-123.nfo").write_bytes(MDCX.encode())
    result = await _patch_file(video, _cfg(), subtitle=True)
    assert result.outcome is FileMarksNfoOutcome.CHANGED
    assert _leftovers(tmp_path) == []


# ---------------------------------------------------------------- 3D 与未知值的文件层 (H2)


@pytest.mark.parametrize(
    ("format3d", "definition", "fps", "expect_format3d", "expect_def", "expect_fps"),
    [
        # 全部未知: 别的工具写的值原样保留
        (None, None, None, True, True, True),
        # 3D 明确无: 删 format3d; 分辨率 / 帧率已知时换新
        ("NONE", "1080P", "60fps", False, False, False),
        # 3D 为具体格式: 改写
        ("HSBS", "1080P", None, True, False, True),
    ],
)
@pytest.mark.asyncio
async def test_patch_nfo_file_marks_unknown_values_are_left_alone(
    tmp_path: Path,
    format3d: str | None,
    definition: str | None,
    fps: str | None,
    expect_format3d: bool,
    expect_def: bool,
    expect_fps: bool,
) -> None:
    video = _video(tmp_path)
    nfo = tmp_path / "ABC-123.nfo"
    nfo.write_text(
        "<movie>\n  <tag>分辨率:480P</tag>\n  <tag>帧率:30fps</tag>\n"
        "  <fileinfo>\n    <streamdetails>\n      <video>\n        <format3d>FSBS</format3d>\n      </video>\n"
        "    </streamdetails>\n  </fileinfo>\n</movie>\n",
        encoding="utf-8",
        newline="",
    )
    options = _cfg(
        subtitle=("tag", "中文字幕"), definition=("tag", "分辨率:{value}"), frame_rate=("tag", "帧率:{value}")
    )

    await _patch_file(video, options, subtitle=False, definition=definition, fps=fps, format3d=format3d)

    text = nfo.read_text(encoding="utf-8")
    assert ("<format3d>FSBS</format3d>" in text) is (expect_format3d and format3d is None)
    assert ("分辨率:480P" in text) is expect_def
    assert ("帧率:30fps" in text) is expect_fps


@pytest.mark.parametrize(
    ("files", "expected_outcome", "patched"),
    [
        # 预告片不算「别的视频」
        (["ABC.mp4", "ABC-trailer.mp4", "movie.nfo"], FileMarksNfoOutcome.CHANGED, "movie.nfo"),
        (["ABC.mp4", "Trailer.mkv", "movie.nfo"], FileMarksNfoOutcome.CHANGED, "movie.nfo"),
        # 分盘仍是别的视频
        (["ABC-cd1.mp4", "ABC-cd2.mp4", "movie.nfo"], FileMarksNfoOutcome.AMBIGUOUS, None),
        # 另一个影片的视频
        (["ABC.mp4", "DEF.mp4", "movie.nfo"], FileMarksNfoOutcome.AMBIGUOUS, None),
    ],
)
@pytest.mark.asyncio
async def test_patch_nfo_file_marks_trailer_is_not_another_video(
    tmp_path: Path, files: list[str], expected_outcome: FileMarksNfoOutcome, patched: str | None
) -> None:
    for name in files:
        (tmp_path / name).write_text(LF if name.endswith(".nfo") else "x", encoding="utf-8", newline="")
    target = tmp_path / files[0]

    result = await patch_nfo_file_marks(
        target,
        has_subtitle=True,
        definition_label=None,
        frame_rate_label=None,
        format3d=None,
        options=_cfg(),
        trailer_pattern="(?i)trailer",
    )

    assert result.outcome is expected_outcome
    assert ((tmp_path / "movie.nfo").read_text(encoding="utf-8") != LF) is (patched is not None)


@pytest.mark.asyncio
async def test_patch_nfo_file_marks_empty_trailer_pattern_counts_every_video(tmp_path: Path) -> None:
    """预告片规则为空 (关闭) 时, 名字带 trailer 的视频照常算别的视频."""
    for name in ("ABC.mp4", "ABC-trailer.mp4"):
        (tmp_path / name).write_text("x", encoding="utf-8")
    (tmp_path / "movie.nfo").write_text(LF, encoding="utf-8", newline="")

    result = await patch_nfo_file_marks(
        tmp_path / "ABC.mp4",
        has_subtitle=True,
        definition_label=None,
        frame_rate_label=None,
        format3d=None,
        options=_cfg(),
        trailer_pattern="",
    )

    assert result.outcome is FileMarksNfoOutcome.AMBIGUOUS


DISCARD_LF = LF.replace("  <tag>巨乳</tag>\n", "  <tag>巨乳</tag>\n  <tag>弃置</tag>\n", 1)


@pytest.mark.parametrize(
    ("raw", "discarded", "outcome", "expected"),
    [
        (LF.encode(), True, FileMarksNfoOutcome.CHANGED, DISCARD_LF.encode()),
        (DISCARD_LF.encode(), True, FileMarksNfoOutcome.UNCHANGED, DISCARD_LF.encode()),
        (DISCARD_LF.encode(), False, FileMarksNfoOutcome.CHANGED, LF.encode()),
        (LF.encode(), False, FileMarksNfoOutcome.UNCHANGED, LF.encode()),
        (b"<movie>\n<title>A</title>\n", True, FileMarksNfoOutcome.FAILED, b"<movie>\n<title>A</title>\n"),
    ],
)
@pytest.mark.asyncio
async def test_patch_nfo_discard_mark_without_video_on_disk(
    tmp_path: Path, raw: bytes, discarded: bool, outcome: FileMarksNfoOutcome, expected: bytes
) -> None:
    """弃置后视频已不在盘上, NFO 仍按视频名定位; 其余字节不动."""
    gone = tmp_path / "ABC-123.mp4"
    nfo = tmp_path / "ABC-123.nfo"
    nfo.write_bytes(raw)

    result = await patch_nfo_discard_mark(gone, discarded=discarded, options=_cfg(), library_root=tmp_path)

    assert result.outcome is outcome
    assert nfo.read_bytes() == expected


@pytest.mark.asyncio
async def test_patch_nfo_discard_mark_no_nfo(tmp_path: Path) -> None:
    result = await patch_nfo_discard_mark(tmp_path / "X-1.mp4", discarded=True, options=_cfg(), library_root=tmp_path)

    assert result.outcome is FileMarksNfoOutcome.NO_NFO

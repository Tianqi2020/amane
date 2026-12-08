"""NFO 字幕标签原地补丁: 纯文本变换 (逐字节比对) 与视频旁 NFO 的读写."""

import os
from pathlib import Path

import pytest

from amane.config import NfoConfig
from amane.enums import NfoTagElement
from amane.media.nfo_subtitle import (
    PatchOutcome,
    SubtitleNfoOutcome,
    TagRule,
    build_rules,
    patch_nfo_subtitle,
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
    """只含字幕规则 (definition_tag 留空) 的纯文本补丁."""
    options = NfoConfig(tag_elements=elements, subtitle_tag=tag, definition_tag="")
    return patch_tags(text, build_rules(options, has_subtitle=has_subtitle, definition_label=None), elements)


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


# ---------------------------------------------------------------- 分辨率与字幕同时处理

DEF = "分辨率:{definition}"
BASE = "<movie>\n  <genre>A</genre>\n  <tag>A</tag>\n</movie>\n"


def _g(*values: str) -> str:
    return "".join(f"  <genre>{v}</genre>\n" for v in values)


def _t(*values: str) -> str:
    return "".join(f"  <tag>{v}</tag>\n" for v in values)


def _doc(genres: tuple[str, ...], tags: tuple[str, ...]) -> str:
    return "<movie>\n" + _g("A", *genres) + _t("A", *tags) + "</movie>\n"


# (名称, 原文, 配置, has_subtitle, definition_label, 期望文本, 期望 added, 期望 removed)
RULE_CASES: list[tuple[str, str, NfoConfig, bool, str | None, str, list[str], list[str]]] = [
    (
        "分辨率新增 (both)",
        BASE,
        NfoConfig(),
        False,
        "1080P",
        _doc(("分辨率:1080P",), ("分辨率:1080P",)),
        ["分辨率:1080P"],
        [],
    ),
    (
        "2160P 档",
        BASE,
        NfoConfig(tag_elements=GENRE),
        False,
        "2160P",
        _doc(("分辨率:2160P",), ()),
        ["分辨率:2160P"],
        [],
    ),
    (
        "替换旧档位 (genre 与 tag 都换)",
        _doc(("分辨率:1080P",), ("分辨率:1080P",)),
        NfoConfig(),
        False,
        "2160P",
        _doc(("分辨率:2160P",), ("分辨率:2160P",)),
        ["分辨率:2160P"],
        ["分辨率:1080P"],
    ),
    (
        "同档位不变",
        _doc(("分辨率:720P",), ("分辨率:720P",)),
        NfoConfig(),
        False,
        "720P",
        _doc(("分辨率:720P",), ("分辨率:720P",)),
        [],
        [],
    ),
    (
        "无分辨率只删不写",
        _doc(("分辨率:1080P",), ("分辨率:480P",)),
        NfoConfig(),
        False,
        None,
        BASE,
        [],
        ["分辨率:1080P", "分辨率:480P"],
    ),
    ("无分辨率且没有旧标签", BASE, NfoConfig(), False, None, BASE, [], []),
    (
        "definition_tag 为空不动分辨率行",
        _doc(("分辨率:1080P",), ()),
        NfoConfig(definition_tag=""),
        False,
        "720P",
        _doc(("分辨率:1080P",), ()),
        [],
        [],
    ),
    (
        "只有前缀 (没有档位) 不算分辨率标签",
        _doc(("分辨率",), ("分辨率:",)),
        NfoConfig(),
        False,
        None,
        _doc(("分辨率",), ("分辨率:",)),
        [],
        [],
    ),
    (
        "后缀模板",
        _doc(("1080P版",), ()),
        NfoConfig(definition_tag="{definition}版", tag_elements=GENRE),
        False,
        "720P",
        _doc(("720P版",), ()),
        ["720P版"],
        ["1080P版"],
    ),
    (
        "字幕与分辨率同时变化",
        _doc(("分辨率:480P", "中文字幕"), ("中文字幕",)),
        NfoConfig(),
        False,
        "1080P",
        _doc(("分辨率:1080P",), ("分辨率:1080P",)),
        ["分辨率:1080P"],
        ["中文字幕", "分辨率:480P"],
    ),
    (
        "有字幕: 字幕与分辨率一起新增",
        BASE,
        NfoConfig(),
        True,
        "720P",
        _doc(("中文字幕", "分辨率:720P"), ("中文字幕", "分辨率:720P")),
        ["中文字幕", "分辨率:720P"],
        [],
    ),
]


@pytest.mark.parametrize(
    ("name", "text", "options", "has_subtitle", "definition", "expected", "added", "removed"),
    RULE_CASES,
    ids=[c[0] for c in RULE_CASES],
)
def test_patch_tags_subtitle_and_definition(
    name: str,
    text: str,
    options: NfoConfig,
    has_subtitle: bool,
    definition: str | None,
    expected: str,
    added: list[str],
    removed: list[str],
) -> None:
    rules = build_rules(options, has_subtitle=has_subtitle, definition_label=definition)
    result = patch_tags(text, rules, options.tag_elements)
    assert result.text == expected
    assert (result.added, result.removed) == (added, removed)
    assert result.outcome is (PatchOutcome.CHANGED if text != expected else PatchOutcome.UNCHANGED)


def test_patch_tags_wanted_value_is_never_removed() -> None:
    """规则判定归它管的值恰是应有值时保留, 不先删再加."""
    text = "<movie>\n  <genre>X1</genre>\n</movie>\n"
    rule = TagRule(owns=lambda v: v.startswith("X"), wanted="X1")
    assert patch_tags(text, [rule], GENRE).outcome is PatchOutcome.UNCHANGED


@pytest.mark.parametrize("template", ["{definition}{definition}", "分辨率", "{ definition }", "{definition"])
def test_definition_tag_requires_one_placeholder(template: str) -> None:
    with pytest.raises(ValueError, match=r"\{definition\}"):
        NfoConfig(definition_tag=template)


@pytest.mark.parametrize(
    ("template", "expected"), [("", ""), ("  ", ""), (" 分辨率:{definition} ", "分辨率:{definition}")]
)
def test_definition_tag_is_stripped_and_may_be_empty(template: str, expected: str) -> None:
    assert NfoConfig(definition_tag=template).definition_tag == expected


# ---------------------------------------------------------------- 文件层


def _video(tmp_path: Path, name: str = "ABC-123.mp4") -> Path:
    video = tmp_path / name
    video.write_bytes(b"v")
    return video


def _cfg(**kw: object) -> NfoConfig:
    return NfoConfig.model_validate({"tag_elements": "genre", "backup_existing": False, "definition_tag": "", **kw})


@pytest.mark.parametrize(
    ("raw", "has_subtitle", "expected_outcome", "expected_bytes"),
    [
        (
            MDCX.encode(),
            True,
            SubtitleNfoOutcome.CHANGED,
            _with(MDCX, "  <genre>片商: X</genre>\r\n", "  <genre>中文字幕</genre>\r\n").encode(),
        ),
        # BOM 保留
        (
            b"\xef\xbb\xbf" + LF.encode(),
            True,
            SubtitleNfoOutcome.CHANGED,
            b"\xef\xbb\xbf" + _with(LF, "  <genre>片商: X</genre>\n", "  <genre>中文字幕</genre>\n").encode(),
        ),
        (
            b"\xef\xbb\xbf" + _with(LF, "  <genre>片商: X</genre>\n", "  <genre>中文字幕</genre>\n").encode(),
            False,
            SubtitleNfoOutcome.CHANGED,
            b"\xef\xbb\xbf" + LF.encode(),
        ),
        # 无变化: 字节不变
        (MDCX.encode(), False, SubtitleNfoOutcome.UNCHANGED, MDCX.encode()),
        # 缺根闭合: failed 且不改
        (b"<movie>\n<title>A</title>\n", True, SubtitleNfoOutcome.FAILED, b"<movie>\n<title>A</title>\n"),
        # 非 UTF-8: failed 且不改
        (
            "<movie>\n</movie>".encode("gbk") + "字".encode("gbk"),
            True,
            SubtitleNfoOutcome.FAILED,
            "<movie>\n</movie>".encode("gbk") + "字".encode("gbk"),
        ),
    ],
)
@pytest.mark.asyncio
async def test_patch_nfo_subtitle_file(
    tmp_path: Path, raw: bytes, has_subtitle: bool, expected_outcome: SubtitleNfoOutcome, expected_bytes: bytes
) -> None:
    video = _video(tmp_path)
    nfo = tmp_path / "ABC-123.nfo"
    nfo.write_bytes(raw)
    os.utime(nfo, (1_000_000, 1_000_000))

    result = await patch_nfo_subtitle(
        video, has_subtitle=has_subtitle, definition_label=None, format3d=None, options=_cfg()
    )

    assert result.outcome is expected_outcome
    assert result.path == nfo
    assert (result.reason is not None) is (expected_outcome is SubtitleNfoOutcome.FAILED)
    assert nfo.read_bytes() == expected_bytes
    if expected_outcome in (SubtitleNfoOutcome.UNCHANGED, SubtitleNfoOutcome.FAILED):
        assert nfo.stat().st_mtime == 1_000_000
    assert not (tmp_path / "ABC-123.nfo.bak").exists()


@pytest.mark.asyncio
async def test_patch_nfo_subtitle_empty_tags_change_nothing(tmp_path: Path) -> None:
    video = _video(tmp_path)
    nfo = tmp_path / "ABC-123.nfo"
    nfo.write_bytes(MDCX.encode())
    options = _cfg(subtitle_tag="  ", definition_tag="")
    result = await patch_nfo_subtitle(
        video, has_subtitle=True, definition_label="1080P", format3d=None, options=options
    )
    assert result.outcome is SubtitleNfoOutcome.UNCHANGED
    assert nfo.read_bytes() == MDCX.encode()


@pytest.mark.asyncio
async def test_patch_nfo_subtitle_reports_added_and_removed(tmp_path: Path) -> None:
    video = _video(tmp_path)
    nfo = tmp_path / "ABC-123.nfo"
    nfo.write_bytes(_doc(("分辨率:480P",), ()).replace("\n", "\r\n").encode())
    options = _cfg(definition_tag=DEF)

    result = await patch_nfo_subtitle(
        video, has_subtitle=True, definition_label="1080P", format3d=None, options=options
    )

    assert result.outcome is SubtitleNfoOutcome.CHANGED
    assert (result.added, result.removed) == (["中文字幕", "分辨率:1080P"], ["分辨率:480P"])
    assert nfo.read_bytes() == _doc(("中文字幕", "分辨率:1080P"), ()).replace("\n", "\r\n").encode()


@pytest.mark.parametrize(
    ("files", "expected_outcome", "patched"),
    [
        ({}, SubtitleNfoOutcome.NO_NFO, None),
        # 备份不算 NFO
        ({"ABC-123.nfo.bak": LF}, SubtitleNfoOutcome.NO_NFO, None),
        ({"movie.nfo": LF}, SubtitleNfoOutcome.CHANGED, "movie.nfo"),
        ({"a.nfo": LF, "b.nfo": LF}, SubtitleNfoOutcome.AMBIGUOUS, None),
        # 同名优先
        ({"a.nfo": LF, "ABC-123.nfo": LF}, SubtitleNfoOutcome.CHANGED, "ABC-123.nfo"),
    ],
)
@pytest.mark.asyncio
async def test_patch_nfo_subtitle_locates_like_restore(
    tmp_path: Path, files: dict[str, str], expected_outcome: SubtitleNfoOutcome, patched: str | None
) -> None:
    video = _video(tmp_path)
    for name, content in files.items():
        (tmp_path / name).write_text(content, encoding="utf-8", newline="")

    result = await patch_nfo_subtitle(video, has_subtitle=True, definition_label=None, format3d=None, options=_cfg())

    assert result.outcome is expected_outcome
    for name, content in files.items():
        changed = (tmp_path / name).read_text(encoding="utf-8") != content
        assert changed is (name == patched)


@pytest.mark.parametrize("backup_existing", [True, False])
@pytest.mark.asyncio
async def test_patch_nfo_subtitle_backup_once(tmp_path: Path, backup_existing: bool) -> None:
    video = _video(tmp_path)
    nfo = tmp_path / "ABC-123.nfo"
    bak = tmp_path / "ABC-123.nfo.bak"
    nfo.write_bytes(MDCX.encode())
    options = _cfg(backup_existing=backup_existing)

    first = await patch_nfo_subtitle(video, has_subtitle=True, definition_label=None, format3d=None, options=options)
    assert first.outcome is SubtitleNfoOutcome.CHANGED
    assert bak.exists() is backup_existing
    if backup_existing:
        assert bak.read_bytes() == MDCX.encode()

    # 再去掉字幕: 备份已在, 保持原件不被覆盖.
    second = await patch_nfo_subtitle(video, has_subtitle=False, definition_label=None, format3d=None, options=options)
    assert second.outcome is SubtitleNfoOutcome.CHANGED
    assert nfo.read_bytes() == MDCX.encode()
    if backup_existing:
        assert bak.read_bytes() == MDCX.encode()


@pytest.mark.asyncio
async def test_patch_nfo_subtitle_unchanged_makes_no_backup(tmp_path: Path) -> None:
    video = _video(tmp_path)
    (tmp_path / "ABC-123.nfo").write_bytes(MDCX.encode())
    result = await patch_nfo_subtitle(
        video, has_subtitle=False, definition_label=None, format3d=None, options=_cfg(backup_existing=True)
    )
    assert result.outcome is SubtitleNfoOutcome.UNCHANGED
    assert not (tmp_path / "ABC-123.nfo.bak").exists()

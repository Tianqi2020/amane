"""字幕语言判定: 编码、去标记、汉字 / 假名比例与各个边界."""

from __future__ import annotations

import pytest

from amane.parsing.subtitle_language import (
    HAN_RATIO_CHINESE,
    KANA_RATIO_JAPANESE,
    MIN_LETTER_COUNT,
    SubtitleVerdict,
    judge_subtitle_bytes,
)

SIMPLIFIED = [
    "今天的天气真不错,我们一起去公园散步吧。",
    "好的,我马上就来,请你稍等一下。",
    "这件事情我已经告诉过你很多次了。",
]
TRADITIONAL = [
    "今天的天氣真不錯,我們一起去公園散步吧。",
    "好的,我馬上就來,請你稍等一下。",
    "這件事情我已經告訴過你很多次了。",
]
JAPANESE = [
    "今日は天気がいいから、公園へ散歩に行きましょう。",
    "はい、すぐに行きますので、少し待ってください。",
    "そのことはもう何度も言ったはずですよ。",
]
ENGLISH = [
    "The weather is really nice today, let's go for a walk.",
    "Sure, I will be there in a moment, please wait.",
    "I have told you about this many times already.",
]


def srt(lines: list[str]) -> str:
    return "".join(
        f"{i}\r\n00:00:{i:02d},000 --> 00:00:{i + 1:02d},500\r\n{line}\r\n\r\n" for i, line in enumerate(lines, 1)
    )


def ass(lines: list[str], font: str = "Arial") -> str:
    head = (
        "[Script Info]\nTitle: Test\nScriptType: v4.00+\nPlayResX: 1920\n\n[V4+ Styles]\n"
        f"Format: Name, Fontname, Fontsize\nStyle: Default,{font},48\n\n[Events]\n"
        "Format: Layer, Start, End, Style, Name, MarginL, MarginR, MarginV, Effect, Text\n"
    )
    return head + "".join(
        f"Dialogue: 0,0:00:0{i}.00,0:00:0{i + 1}.50,Default,,0,0,0,,{{\\an8}}{t}\\N\n" for i, t in enumerate(lines, 1)
    )


def vtt(lines: list[str]) -> str:
    return "WEBVTT\n\n" + "".join(f"00:00:0{i}.000 --> 00:00:0{i + 1}.500\n{t}\n\n" for i, t in enumerate(lines, 1))


C, J, OT, U = SubtitleVerdict.CHINESE, SubtitleVerdict.JAPANESE, SubtitleVerdict.OTHER, SubtitleVerdict.UNREADABLE

CASES: list[tuple[str, bytes, SubtitleVerdict, str | None]] = [
    ("简体 srt UTF-8", srt(SIMPLIFIED).encode("utf-8"), C, "utf-8"),
    ("简体 srt UTF-8 BOM", srt(SIMPLIFIED).encode("utf-8-sig"), C, "utf-8-sig"),
    ("繁体 srt Big5", srt(TRADITIONAL).encode("big5"), C, "big5"),
    ("简体 srt GB18030", srt(SIMPLIFIED).encode("gb18030"), C, "gb18030"),
    ("GB18030 ass", ass(SIMPLIFIED).encode("gb18030"), C, "gb18030"),
    ("UTF-16 LE BOM vtt", b"\xff\xfe" + vtt(SIMPLIFIED).encode("utf-16-le"), C, "utf-16-le"),
    ("UTF-16 BE BOM srt", b"\xfe\xff" + srt(TRADITIONAL).encode("utf-16-be"), C, "utf-16-be"),
    ("UTF-16 LE 无 BOM", srt(SIMPLIFIED).encode("utf-16-le"), C, "utf-16-le"),
    ("UTF-16 BE 无 BOM", srt(SIMPLIFIED).encode("utf-16-be"), C, "utf-16-be"),
    ("中英双语 srt", srt([f"{c}\n{e}" for c, e in zip(SIMPLIFIED, ENGLISH, strict=True)]).encode("utf-8"), C, "utf-8"),
    ("日文 srt (假名加汉字)", srt(JAPANESE).encode("utf-8"), J, "utf-8"),
    ("日文 ass Shift-JIS", ass(JAPANESE).encode("cp932"), J, "cp932"),
    ("日文 vtt UTF-16", b"\xff\xfe" + vtt(JAPANESE).encode("utf-16-le"), J, "utf-16-le"),
    ("英文 srt", srt(ENGLISH).encode("utf-8"), OT, "utf-8"),
    ("只有标记没有对白", srt(["", "", ""]).encode("utf-8"), OT, "utf-8"),
    ("样式名里的汉字不算对白", ass(ENGLISH, font="微软雅黑微软雅黑微软雅黑").encode("utf-8"), OT, "utf-8"),
    ("二进制 (含 NUL)", bytes(range(256)) * 8, U, None),
    ("乱码字节", b"\x81\x00\xfe\xfe\xff\xff\x80\x80" * 64, U, None),
    ("空文件", b"", U, None),
]


@pytest.mark.parametrize(("data", "verdict", "encoding"), [c[1:] for c in CASES], ids=[c[0] for c in CASES])
def test_judge_subtitle_bytes(data: bytes, verdict: SubtitleVerdict, encoding: str | None) -> None:
    result = judge_subtitle_bytes(data)
    assert result.verdict is verdict
    assert result.encoding == encoding
    assert result.is_chinese is (verdict is C)
    if verdict is U:
        assert result.reason
    if verdict is C:
        assert result.han_ratio >= HAN_RATIO_CHINESE
        assert result.kana_ratio < KANA_RATIO_JAPANESE


def _body(han: int = 0, kana: int = 0, latin: int = 0) -> bytes:
    """按文字个数拼一份 srt (每个字符一行以外不含其它文字), 用于卡阈值边界."""
    return srt(["汉" * han + "あ" * kana + "a" * latin]).encode("utf-8")


BOUNDARY: list[tuple[str, bytes, SubtitleVerdict]] = [
    ("文字数恰为下限且全是汉字: 中文", _body(han=MIN_LETTER_COUNT), C),
    ("文字数比下限少一个: 无从判定", _body(han=MIN_LETTER_COUNT - 1), OT),
    ("汉字比恰为阈值: 中文", _body(han=20, latin=80), C),
    ("汉字比略低于阈值: 其它", _body(han=19, latin=81), OT),
    ("假名比恰为阈值: 日文 (压过汉字比)", _body(han=50, kana=10, latin=40), J),
    ("假名比略低于阈值: 仍按汉字判中文", _body(han=50, kana=9, latin=41), C),
]


@pytest.mark.parametrize(("data", "verdict"), [c[1:] for c in BOUNDARY], ids=[c[0] for c in BOUNDARY])
def test_judge_subtitle_thresholds(data: bytes, verdict: SubtitleVerdict) -> None:
    assert judge_subtitle_bytes(data).verdict is verdict


def test_truncated_prefix_tolerates_split_character() -> None:
    data = srt(SIMPLIFIED * 20).encode("utf-8")
    cut = data.rstrip()[:-1]  # 末字符只剩半个
    assert judge_subtitle_bytes(cut, truncated=True).verdict is C
    assert judge_subtitle_bytes(cut, truncated=False).verdict is U

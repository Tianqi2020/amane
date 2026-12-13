"""字幕语言判定: 编码、去标记、汉字 / 假名比例与各个边界."""

from __future__ import annotations

import pytest

from amane.parsing.subtitle_language import (
    HAN_RATIO_CHINESE,
    KANA_RATIO_JAPANESE,
    MIN_HAN_FOR_ZH_ONLY,
    MIN_LETTER_COUNT,
    MIN_LETTERS_FOR_ZH_ONLY,
    MIN_ZH_ONLY_DISTINCT,
    UTF8_BAD_RATIO_TOLERATED,
    ZH_ONLY_CHARS,
    ZH_ONLY_RATIO_CHINESE,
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


def ass(lines: list[str], font: str = "Arial", title: str = "Test") -> str:
    head = (
        f"[Script Info]\nTitle: {title}\nScriptType: v4.00+\nPlayResX: 1920\n"
        f"Comment: {title}\n\n[V4+ Styles]\n"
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
    (
        "样式 / 标题 / 注释行里的汉字不算对白",
        ass(ENGLISH, font="微软雅黑们这吗" * 10, title="我们这个节目的字幕们" * 10).encode("utf-8"),
        OT,
        "utf-8",
    ),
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


# --- 中日双语、夹杂与长中英 ---
MIXED_LINES = 12
ZH12 = [SIMPLIFIED[i % 3] for i in range(MIXED_LINES)]
TC12 = [TRADITIONAL[i % 3] for i in range(MIXED_LINES)]
JA12 = [JAPANESE[i % 3] for i in range(MIXED_LINES)]


def _bilingual(zh: list[str], ja: list[str], every: int = 1) -> list[str]:
    """每 ``every`` 条在中文下面加一行日文."""
    return [f"{z}\n{j}" if i % every == 0 else z for i, (z, j) in enumerate(zip(zh, ja, strict=True))]


def _ass_bilingual(zh: list[str], ja: list[str]) -> str:
    return ass([f"{z}\\N{j}" for z, j in zip(zh, ja, strict=True)])


BIG5_JA = [
    "はい、すぐに行きますので、少し待ってください。",
    "そのことはもう何度も言ったはずですよ。",
    "ありがとう、また明日からも頑張りましょうね。",
]
LYRICS = ["夜明けの空に響く歌声が、あなたの心に届きますように。"] * 8
GIGO = "あああ…ええっ?うわあ、ううん。"

MIXED: list[tuple[str, bytes, SubtitleVerdict, str]] = [
    ("中日双语: 同一条两行", srt(_bilingual(ZH12, JA12)).encode("utf-8"), C, "utf-8"),
    ("中日双语: ASS 用 \\N 换行", _ass_bilingual(ZH12, JA12).encode("utf-8"), C, "utf-8"),
    ("中日双语: 每 3 条一条带日文", srt(_bilingual(ZH12, JA12, 3)).encode("utf-8"), C, "utf-8"),
    ("中日双语: 每 6 条一条带日文", srt(_bilingual(ZH12, JA12, 6)).encode("utf-8"), C, "utf-8"),
    ("中文里夹假名拟声词", srt([f"{z}{GIGO}" for z in ZH12]).encode("utf-8"), C, "utf-8"),
    ("片头放日文歌词", srt(LYRICS + ZH12).encode("utf-8"), C, "utf-8"),
    ("繁体中日双语 UTF-8", srt(_bilingual(TC12, JA12)).encode("utf-8"), C, "utf-8"),
    (
        "繁体中日双语 Big5",
        srt(_bilingual(TC12, [BIG5_JA[i % 3] for i in range(MIXED_LINES)])).encode("big5"),
        C,
        "big5",
    ),
    (
        "中英双语: 英文很长, 汉字比低于阈值",
        srt([f"我们走吧。\n{ENGLISH[0]} {ENGLISH[1]} {ENGLISH[2]}" for _ in range(6)]).encode("utf-8"),
        C,
        "utf-8",
    ),
    ("纯日文", srt(JA12).encode("utf-8"), J, "utf-8"),
    (
        "汉字很多的日文 (没有中文特有字)",
        srt(["国際連合安全保障理事会決議採択後経過報告書提出済。" for _ in range(10)]).encode("utf-8"),
        OT,
        "utf-8",
    ),
    ("只有音符", srt(["♪", "♪♪", "♪ ♪ ♪"]).encode("utf-8"), OT, "utf-8"),
    ("很短的字幕", srt(["好的"]).encode("utf-8"), OT, "utf-8"),
]


@pytest.mark.parametrize(("data", "verdict", "encoding"), [c[1:] for c in MIXED], ids=[c[0] for c in MIXED])
def test_judge_mixed_language_subtitles(data: bytes, verdict: SubtitleVerdict, encoding: str) -> None:
    result = judge_subtitle_bytes(data)
    assert (result.verdict, result.encoding) == (verdict, encoding)


def test_chinese_judgement_records_zh_only_ratio() -> None:
    result = judge_subtitle_bytes(srt(SIMPLIFIED).encode("utf-8"))
    assert result.zh_only_ratio >= ZH_ONLY_RATIO_CHINESE
    assert judge_subtitle_bytes(srt(JAPANESE).encode("utf-8")).zh_only_ratio == 0


def _text(han: int = 0, zh_only: int = 0, kana: int = 0, latin: int = 0) -> bytes:
    """按字符个数拼一份 srt, 用于卡阈值边界. ``han`` 是不含特有字的普通汉字, ``zh_only`` 是特有字."""
    return srt(["漢" * han + "".join("们这"[i % 2] for i in range(zh_only)) + "あ" * kana + "a" * latin]).encode(
        "utf-8"
    )


BOUNDARY: list[tuple[str, bytes, SubtitleVerdict]] = [
    ("文字数恰为下限且全是特有字: 中文", _text(zh_only=MIN_LETTER_COUNT), C),
    ("文字数比下限少一个: 无从判定", _text(zh_only=MIN_LETTER_COUNT - 1), OT),
    ("汉字比恰为阈值 (汉字不足 20): 中文", _text(zh_only=10, latin=40), C),
    ("汉字比略低于阈值: 其它", _text(zh_only=9, latin=41), OT),
    ("汉字数恰为下限, 汉字比很低: 中文", _text(zh_only=MIN_HAN_FOR_ZH_ONLY, latin=400), C),
    ("汉字数比下限少一个, 汉字比很低: 其它", _text(zh_only=MIN_HAN_FOR_ZH_ONLY - 1, latin=400), OT),
    ("特有字占比恰为阈值, 假名比很高: 仍判中文", _text(han=98, zh_only=2, kana=100), C),
    ("特有字占比低于阈值, 假名比很高: 日文", _text(han=99, zh_only=1, kana=100), J),
    ("假名比恰为阈值, 汉字没有特有字: 日文", _text(han=50, kana=10, latin=40), J),
    ("假名比略低于阈值, 汉字没有特有字: 其它 (保护)", _text(han=50, kana=9, latin=41), OT),
    ("汉字很多但一个特有字都没有: 其它 (保护)", _text(han=200, latin=20), OT),
]


@pytest.mark.parametrize(("data", "verdict"), [c[1:] for c in BOUNDARY], ids=[c[0] for c in BOUNDARY])
def test_judge_subtitle_thresholds(data: bytes, verdict: SubtitleVerdict) -> None:
    assert judge_subtitle_bytes(data).verdict is verdict


def test_zh_only_ratio_boundary_constants_match_the_cases() -> None:
    """边界用例按 2 / 100 取值: 阈值改了这里要同步."""
    assert ZH_ONLY_RATIO_CHINESE == 0.02
    assert MIN_HAN_FOR_ZH_ONLY == 20
    assert HAN_RATIO_CHINESE == 0.20
    assert KANA_RATIO_JAPANESE == 0.10


def test_truncated_prefix_tolerates_split_character() -> None:
    data = srt(SIMPLIFIED * 20).encode("utf-8")
    cut = data.rstrip()[:-1]  # 末字符只剩半个
    truncated = judge_subtitle_bytes(cut, truncated=True)
    assert (truncated.verdict, truncated.encoding) == (C, "utf-8")
    # 不是截断前缀的文件末尾有半个字符 = 一个坏字节, 比例极小, 仍按 UTF-8.
    assert judge_subtitle_bytes(cut, truncated=False).encoding == "utf-8"


def test_few_bad_utf8_bytes_do_not_fall_back_to_other_encodings() -> None:
    clean = srt(SIMPLIFIED * 40).encode("utf-8")
    assert len(clean) * UTF8_BAD_RATIO_TOLERATED > 1  # 样例够长, 一个坏字节在容忍范围内
    damaged = clean[:200] + b"\xff" + clean[201:]
    result = judge_subtitle_bytes(damaged)
    assert (result.verdict, result.encoding) == (C, "utf-8")

    many = bytearray(clean)
    for index in range(200, len(many), 20):  # 坏字节远多于 0.1%
        many[index] = 0xFF
    assert judge_subtitle_bytes(bytes(many)).encoding != "utf-8"


JA_DIALOGUE = [
    "個室に入ると没落した貴族の個人撮影会が始まった。",
    "お給料の日に還暦祝いの個室を予約した、と彼は言った。",
    "没落貴族の個人撮影会、給料は還元される予定です。",
    "個人の撮影を許可する個室で、没落の理由を語る。",
]
SHORT_JA_BODY = [JA_DIALOGUE[i % 4] for i in range(6)]


@pytest.mark.parametrize("char", list("個給没還"))
def test_common_japanese_kanji_are_not_chinese_only_chars(char: str) -> None:
    assert char not in ZH_ONLY_CHARS


def test_short_kanji_heavy_japanese_dialogue_is_japanese_or_other() -> None:
    """汉字多、含「個室・お給料・没落・個人撮影」的日文对话不能被特有字快捷判成中文."""
    result = judge_subtitle_bytes(srt(SHORT_JA_BODY).encode("utf-8"))
    assert result.verdict in (J, OT)
    assert result.verdict is not C


def test_kanji_heavy_japanese_with_a_single_kind_of_special_char_is_not_chinese() -> None:
    """只命中一种特有字 (少于 MIN_ZH_ONLY_DISTINCT 种) 不够: 同一个字重复多次也不判中文."""
    assert MIN_ZH_ONLY_DISTINCT == 2
    lines = ["国際連合安全保障理事会决議採択後経過報告書提出済这这这。"] * 6
    assert judge_subtitle_bytes(srt(lines).encode("utf-8")).verdict is not C
    two = ["国際連合安全保障理事会决議採択後経過報告书提出済这们这。"] * 6
    assert judge_subtitle_bytes(srt(two).encode("utf-8")).verdict is C


def test_gb18030_is_preferred_when_both_encodings_decode_and_score_the_same() -> None:
    """同一段字节 GB18030 与 Big5 都能严格解出、常用字占比同为 0 (分不出高下) 时选 GB18030."""
    data = ("1\r\n00:00:01,000 --> 00:00:02,500\r\n" + "鼹鼠鳐鳗鲲鳕鳜鲟鲢鳝鳟" * 3 + "\r\n\r\n").encode("gb18030")
    assert data.decode("big5") is not None  # 前提: Big5 也解得出
    assert judge_subtitle_bytes(data).encoding == "gb18030"


def test_zh_only_shortcut_needs_enough_text() -> None:
    """快捷判定要求正文 >= MIN_LETTERS_FOR_ZH_ONLY 个字; 短的中日双语走完整判定 (假名比高判日文)."""
    assert MIN_LETTERS_FOR_ZH_ONLY == 200
    long_text = _text(han=98, zh_only=2, kana=100)  # 恰 200 个字: 快捷判定生效
    assert judge_subtitle_bytes(long_text).verdict is C
    short_text = _text(han=97, zh_only=2, kana=100)  # 199 个字: 走完整判定, 假名比高
    assert judge_subtitle_bytes(short_text).verdict is J


def test_short_bilingual_subtitle_goes_through_the_full_judgement() -> None:
    """3 条的短中日双语: 不走快捷判定, 完整判定里假名比高判日文 (记录在案的取舍)."""
    short = srt(_bilingual(ZH12[:3], JA12[:3]))
    result = judge_subtitle_bytes(short.encode("utf-8"))
    assert result.letters < MIN_LETTERS_FOR_ZH_ONLY
    assert result.kana_ratio >= KANA_RATIO_JAPANESE
    assert result.verdict is J  # 已知取舍: 过短的中日双语判不成中文, 不打中字标签

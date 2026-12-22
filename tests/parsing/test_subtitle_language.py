"""字幕语言判定: 编码、去标记、汉字 / 假名比例与各个边界."""

from __future__ import annotations

import pytest

from amane.parsing.subtitle_language import (
    HAN_RATIO_CHINESE,
    KANA_RATIO_JAPANESE,
    MIN_HAN_FOR_ZH_ONLY,
    MIN_LETTER_COUNT,
    MIN_ZH_ONLY_DISTINCT,
    SUBTITLE_RULE_VERSION,
    UTF8_BAD_RATIO_TOLERATED,
    UTF8_DAMAGED,
    ZH_LINE_SHARE_CHINESE,
    ZH_ONLY_CHARS,
    ZH_ONLY_RATIO_CHINESE,
    SubtitleVerdict,
    judge_subtitle_bytes,
    subtitle_rule_fingerprint,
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
        srt(["国際連合安全保障理事会決議採択後経過報告書提出済です。" for _ in range(10)]).encode("utf-8"),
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
    ("文字数恰为下限且全是特有字: 中文", _text(zh_only=20), C),
    ("文字数比下限少一个: 无从判定", _text(zh_only=19), OT),
    ("汉字比恰为阈值 (汉字不足 20): 中文", _text(zh_only=10, latin=40), C),
    ("汉字比略低于阈值: 其它", _text(zh_only=9, latin=41), OT),
    ("汉字数恰为下限, 汉字比很低: 中文", _text(zh_only=20, latin=400), C),
    ("汉字数比下限少一个, 汉字比很低: 其它", _text(zh_only=19, latin=400), OT),
    ("特有字占比恰为阈值, 假名比很高: 仍判中文", _text(han=98, zh_only=2, kana=100), C),
    ("特有字占比低于阈值, 假名比很高: 日文", _text(han=99, zh_only=1, kana=100), J),
    ("假名比恰为阈值, 汉字没有特有字: 日文", _text(han=50, kana=10, latin=40), J),
    ("假名比略低于阈值, 汉字没有特有字: 其它 (保护)", _text(han=50, kana=9, latin=41), OT),
    ("汉字很多、有少量假名但一个特有字都没有: 其它 (保护)", _text(han=200, kana=5, latin=20), OT),
    ("(O2) 无假名、汉字比恰为 0.9、文字够多: 中文", _text(han=200, latin=22), C),
    ("(O2) 无假名、汉字比略低于 0.9: 其它", _text(han=197, latin=22), OT),
    ("(O2) 无假名、汉字比够高但文字不足 40: 其它", _text(han=37, latin=2), OT),
]


@pytest.mark.parametrize(("data", "verdict"), [c[1:] for c in BOUNDARY], ids=[c[0] for c in BOUNDARY])
def test_judge_subtitle_thresholds(data: bytes, verdict: SubtitleVerdict) -> None:
    assert judge_subtitle_bytes(data).verdict is verdict


def test_zh_only_ratio_boundary_constants_match_the_cases() -> None:
    """边界用例按 2 / 100、30 / 100 取值: 阈值改了这里要同步."""
    assert ZH_ONLY_RATIO_CHINESE == 0.02
    assert ZH_LINE_SHARE_CHINESE == 0.30
    assert MIN_HAN_FOR_ZH_ONLY == 20
    assert HAN_RATIO_CHINESE == 0.20
    assert KANA_RATIO_JAPANESE == 0.10
    # 边界用例写死 20 / 19, 不引用常量: 引用常量时改了常量用例跟着变, 测试抓不住.
    assert MIN_LETTER_COUNT == 20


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


def test_stray_nul_bytes_are_dropped_before_decoding() -> None:
    """末尾补零等零星 NUL 不让整份字幕变成「读不出」(Q200: MEYD-444.chs.srt 末字节是 0x00)."""
    clean = srt(SIMPLIFIED * 40).encode("utf-8")
    result = judge_subtitle_bytes(clean + b"\x00")
    assert (result.verdict, result.encoding) == (C, "utf-8")
    assert judge_subtitle_bytes(clean[:300] + b"\x00" + clean[300:]).verdict is C
    # 成片的 NUL (又不像 UTF-16) 仍是二进制.
    assert judge_subtitle_bytes(clean[:300] + b"\x00" * 64 + clean[300:]).verdict is U


def test_damaged_utf8_is_judged_by_remaining_text() -> None:
    """多字节字尾字节被换成 ``?`` 的转码事故 (Q200: PRED-464.chs.srt 约 4% 坏): 别的编码都解不出时按其余内容判."""
    clean = bytearray(srt(SIMPLIFIED * 40).encode("utf-8"))
    hits = 0
    for index in range(len(clean)):
        if clean[index] >= 0xE0 and index % 50 == 0:  # 每隔一段把一个汉字的末字节换成 ?
            clean[index + 2] = ord("?")
            hits += 1
    data = bytes(clean)
    assert hits > len(data) * UTF8_BAD_RATIO_TOLERATED
    result = judge_subtitle_bytes(data)
    assert (result.verdict, result.encoding) == (C, UTF8_DAMAGED)
    assert "部分损坏" in result.reason

    # 坏得太多 (远超容忍上限) 仍读不出.
    garbled = bytearray(srt(SIMPLIFIED * 40).encode("utf-8"))
    for index in range(0, len(garbled), 3):
        garbled[index] = 0xFF
    assert judge_subtitle_bytes(bytes(garbled)).encoding != UTF8_DAMAGED


def _heavy_ass(lines: list[str]) -> str:
    """特效标签很多的 ASS: ASCII 远多于正文, 按全文算坏字节比例会被稀释."""
    tags = r"{\pos(320,50)\fad(200,200)\t(0,500,\fscx120\fscy120)\c&H00FFFF&\bord2\shad1\blur3}"
    events = "\n".join(
        f"Dialogue: 0,0:00:{i % 60:02d}.00,0:00:{i % 60:02d}.90,Default,,0,0,0,,{tags}{line}"
        for i, line in enumerate(lines)
    )
    return f"[Script Info]\nScriptType: v4.00+\n\n[Events]\nFormat: Layer, Start, End, Style, Name, MarginL, MarginR, MarginV, Effect, Text\n{events}\n"


def _with_bad_byte(data: bytes) -> bytes:
    """在正文中间放一个哪种编码都不认的 0xFF."""
    return data[:400] + b"\xff" + data[401:]


@pytest.mark.parametrize(
    ("label", "data"),
    [
        # GBK / Big5 编码、又带一个坏字节 (三种严格解码都失败) 的重特效 ASS: 应进「读不出」清单给人看.
        ("GBK 重特效 ASS + 坏字节", _with_bad_byte(_heavy_ass(SIMPLIFIED * 6).encode("gbk"))),
        ("Big5 重特效 ASS + 坏字节", _with_bad_byte(_heavy_ass(TRADITIONAL * 6).encode("big5"))),
        # 西欧单字节编码的字幕不是损坏的 UTF-8.
        (
            "cp1252 法语",
            srt(["Où est la bibliothèque, s'il vous plaît ?", "Très bien, à bientôt !"] * 30).encode("cp1252"),
        ),
    ],
)
def test_legacy_encodings_are_not_taken_as_damaged_utf8(label: str, data: bytes) -> None:
    assert judge_subtitle_bytes(data).encoding != UTF8_DAMAGED, label


def test_trailing_nul_run_is_stripped() -> None:
    """末尾成片补零 (下载未完成、预分配空间) 不让前面完好的正文变成「读不出」."""
    clean = srt(SIMPLIFIED * 40).encode("utf-8")
    result = judge_subtitle_bytes(clean + b"\x00" * 4096)
    assert (result.verdict, result.encoding) == (C, "utf-8")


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
    lines = ["国際連合の安全保障理事会决議を採択後経過報告書提出済这这这。"] * 6
    assert judge_subtitle_bytes(srt(lines).encode("utf-8")).verdict is not C
    two = ["国際連合の安全保障理事会决議を採択後経過報告书提出済这们这。"] * 6
    assert judge_subtitle_bytes(srt(two).encode("utf-8")).verdict is C


def test_gb18030_is_preferred_when_both_encodings_decode_and_score_the_same() -> None:
    """同一段字节 GB18030 与 Big5 都能严格解出、常用字占比同为 0 (分不出高下) 时选 GB18030."""
    data = ("1\r\n00:00:01,000 --> 00:00:02,500\r\n" + "鼹鼠鳐鳗鲲鳕鳜鲟鲢鳝鳟" * 3 + "\r\n\r\n").encode("gb18030")
    assert data.decode("big5") is not None  # 前提: Big5 也解得出
    assert judge_subtitle_bytes(data).encoding == "gb18030"


# --- 行层判据: 日文字幕里夹几行中文 (歌词、招牌) 不判中文 ---
ZH_LYRICS = ["我们的爱像流星划过你的天空", "这一夜你说过不会离开我"]


def _japanese_body(lines: int) -> list[str]:
    return [JAPANESE[i % 3] for i in range(lines)]


@pytest.mark.parametrize("body_lines", [12, 23, 34], ids=["约260字", "约490字", "约710字"])
@pytest.mark.parametrize("where", ["片头", "中间"])
def test_japanese_with_two_chinese_lyric_lines_is_japanese(body_lines: int, where: str) -> None:
    """复审实测的误判: 几百字日文夹两行中文歌词, 字符层够数 (特有字 >= 2 种、占比 >= 门槛), 行层远不到门槛."""
    body = _japanese_body(body_lines)
    lines = ZH_LYRICS + body if where == "片头" else body[: body_lines // 2] + ZH_LYRICS + body[body_lines // 2 :]
    result = judge_subtitle_bytes(srt(lines).encode("utf-8"))
    assert result.zh_only_ratio >= ZH_ONLY_RATIO_CHINESE  # 前提: 字符层单独看会判中文
    assert result.zh_line_share < ZH_LINE_SHARE_CHINESE
    assert result.verdict is J


def _share_sample(zh: int, ja: int) -> bytes:
    """``zh`` 行中文 (每行都是特有字) 加 ``ja`` 行纯假名日文: 中文行占比 zh / (zh + ja)."""
    return srt(["我们这样说吧"] * zh + ["ありがとうございます"] * ja).encode("utf-8")


def test_zh_line_share_boundary() -> None:
    at = judge_subtitle_bytes(_share_sample(3, 7))
    assert at.zh_line_share == pytest.approx(ZH_LINE_SHARE_CHINESE)
    assert at.verdict is C
    below = judge_subtitle_bytes(_share_sample(3, 8))
    assert below.zh_line_share < ZH_LINE_SHARE_CHINESE
    assert below.verdict is J


def test_short_bilingual_subtitle_is_chinese() -> None:
    """3 条的短中日双语: 行层中文占一半, 判中文 (不再要求正文够长)."""
    result = judge_subtitle_bytes(srt(_bilingual(ZH12[:3], JA12[:3])).encode("utf-8"))
    assert result.letters < 200
    assert result.kana_ratio >= KANA_RATIO_JAPANESE
    assert result.verdict is C


def test_japanese_line_with_a_chinese_only_char_counts_as_chinese_line_but_one_kind_is_not_enough() -> None:
    """日文里把「个」当简写量词用: 含特有字的行算中文行, 行层与占比都够, 只靠「至少 2 种」拦住."""
    lines = [f"{JAPANESE[i % 3]}3个注文しました。" for i in range(12)]
    result = judge_subtitle_bytes(srt(lines).encode("utf-8"))
    assert result.letters >= 200
    assert result.zh_only_ratio >= ZH_ONLY_RATIO_CHINESE
    assert result.zh_line_share >= ZH_LINE_SHARE_CHINESE
    assert result.verdict is J


def test_japanese_with_two_kinds_but_ratio_below_threshold_is_japanese() -> None:
    """日文里只有汉字的长行很多 (行层够), 两种特有字各一次, 占汉字比低于门槛: 不判中文."""
    kanji_lines = ["国際連合安全保障理事会決議採択後経過報告書提出済"] * 10 + ["国際連合安全保障理事会这个"]
    lines = kanji_lines + [JAPANESE[1]] * 8
    result = judge_subtitle_bytes(srt(lines).encode("utf-8"))
    assert result.letters >= 200
    assert result.zh_line_share >= ZH_LINE_SHARE_CHINESE
    assert 0 < result.zh_only_ratio < ZH_ONLY_RATIO_CHINESE
    assert result.verdict is J


def test_ass_line_break_splits_bilingual_lines() -> None:
    """ASS 同一条里用 \\N 分开的中日两行按两行算: 中文行不含特有字也算中文行 (只按一行算时中文行只剩一条)."""
    plain_zh = ["我们这就走吧你说呢", *(["今天天气真不错", "公园里面人很多啊", "事情我知道了"] * 4)][:MIXED_LINES]
    data = ass([f"{z}\\N{j}" for z, j in zip(plain_zh, JA12, strict=True)]).encode("utf-8")
    result = judge_subtitle_bytes(data)
    assert result.zh_line_share >= ZH_LINE_SHARE_CHINESE
    assert result.verdict is C


# --- Shift-JIS: GB18030 与 Big5 都解不开时按 cp932 再试 ---
def test_shift_jis_with_half_width_katakana_is_decoded_as_cp932() -> None:
    """半角片假名 (单字节 0xA1~0xDF) 后接换行, GB18030 / Big5 都当成不完整的双字节, 严格解码失败."""
    data = srt([f"{line}ｱ" for line in JAPANESE]).encode("cp932")
    for encoding in ("gb18030", "big5"):
        with pytest.raises(UnicodeDecodeError):
            data.decode(encoding)
    result = judge_subtitle_bytes(data)
    assert (result.verdict, result.encoding) == (J, "cp932")


def test_shift_jis_with_only_half_width_katakana_is_readable() -> None:
    """只有半角片假名 (假名比为 0, 走不到假名优先那一路) 也按 cp932 读出, 判其它而不是读不出."""
    data = srt(["ｺﾝﾆﾁﾊ ｹﾞﾝｷﾃﾞｽｶ ｱﾘｶﾞﾄｳ"] * 3).encode("cp932")
    result = judge_subtitle_bytes(data)
    assert (result.verdict, result.encoding) == (OT, "cp932")


# --- 判据与规则版本绑定 ---
#: 每个规则版本对应的判据指纹. 改了阈值 / 字集 / 编码顺序: ``SUBTITLE_RULE_VERSION`` 加一并在这里登记新指纹.
RULE_FINGERPRINTS = {4: "ac101071b123d2ee", 5: "1959d74090aaa238", 6: "e273749a80cecd48"}


def test_rule_fingerprint_is_bound_to_rule_version() -> None:
    assert subtitle_rule_fingerprint() == RULE_FINGERPRINTS[SUBTITLE_RULE_VERSION], (
        "判据变了: SUBTITLE_RULE_VERSION 加一, 并在 RULE_FINGERPRINTS 登记新指纹"
    )


# --- (12-21 审计 O2) 中文特有字表扩充与纯汉字规则 ---
#: 日文也在用的汉字写成的无假名字幕 (虚构): 旧规则要求特有字, 判不出; 日文字幕必有假名, 所以这是中文.
PURE_HAN_BODY = [
    "山川草木皆有情意",
    "人生百年不過一夢",
    "春夏秋冬四季輪回",
    "天地自然無限廣大",
    "古今多少興亡事",
    "江河湖海萬里長流",
    "風雨雷電皆是天象",
]
#: 夹着拟声假名的简体字幕 (虚构): 假名比低, 特有字不在原来的 29 字里.
SIMPLIFIED_WITH_KANA = [
    "东京的夜很静",
    "车站里人少 あっ",
    "远处有钟声",
    "风吹过树林 うん",
    "灯光照亮街道",
    "桥下的水在流",
    "鸟儿飞回了森林",
]


def test_zh_only_table_is_generated_from_codecs_and_keeps_the_legacy_chars() -> None:
    assert len(ZH_ONLY_CHARS) > 5000
    assert set("们們这這吗嗎呢吧么麼沒个你她哪怎咱啥给还让讓说說") <= ZH_ONLY_CHARS
    assert set("东车远风鸟飞") <= ZH_ONLY_CHARS  # 简体专用字形
    assert not set("個給没還山川春夏秋冬東京") & ZH_ONLY_CHARS  # 日文也用的汉字不算


def test_simplified_subtitle_with_chars_outside_the_old_table_is_chinese() -> None:
    result = judge_subtitle_bytes(srt(SIMPLIFIED_WITH_KANA).encode("utf-8"))
    assert result.verdict is C


def test_subtitle_without_kana_and_almost_all_han_is_chinese() -> None:
    result = judge_subtitle_bytes(srt(PURE_HAN_BODY).encode("utf-8"))
    assert result.kana_ratio == 0 and result.verdict is C


def test_pure_han_needs_enough_text_and_enough_han() -> None:
    assert judge_subtitle_bytes(srt(PURE_HAN_BODY[:1]).encode("utf-8")).verdict is OT  # 字数不够
    mixed = [*PURE_HAN_BODY, "hello this is some english text", "another english line goes here for the ratio"]
    assert judge_subtitle_bytes(srt(mixed).encode("utf-8")).verdict is not C  # 汉字比不到 0.9


def test_japanese_dialogue_with_kana_stays_japanese() -> None:
    body = [
        "今日は天気がいいですね",
        "そうですね、散歩に行きましょう",
        "山川草木、春夏秋冬を感じます",
        "ええ、とても綺麗です",
    ]
    assert judge_subtitle_bytes(srt(body).encode("utf-8")).verdict is J

import pytest

from amane.enums import Language
from amane.utils.glyphs import is_target_glyph, to_target_glyphs
from amane.utils.language import has_han, has_kana, has_letter, needs_llm_translation, tag_needs_translation


@pytest.mark.parametrize(
    "s,expected",
    [
        ("", False),
        ("こんにちは", True),
        ("カタカナ", True),
        ("abc123", False),
        ("テスト123", True),
        ("Hello世界", False),
        ("ﾃｽﾄ", True),  # 半角片假名
        ("中文標題", False),  # 纯汉字: 句子级下不视为日文
        ("Rei Lakeside Lovers・神木麗", False),  # 中点 U+30FB 不在假名区间
    ],
)
def test_has_kana(s, expected):
    assert has_kana(s) == expected


@pytest.mark.parametrize(
    "s,expected",
    [
        ("", False),
        ("中文標題", True),
        ("後愛上你", True),
        ("吉高寧々", True),
        ("Hello世界", True),
        ("こんにちは", False),
        ("Hello world", False),
        ("ABC123", False),
    ],
)
def test_has_han(s, expected):
    assert has_han(s) == expected


@pytest.mark.parametrize(
    "s,expected",
    [
        ("", False),
        ("abc", True),
        ("ABC123", True),
        ("Café Müller", True),
        ("Привет", True),
        ("안녕하세요", True),
        ("中文", True),
        ("こんにちは", True),
        ("123", False),
        ("★★★", False),
        ("-_", False),
    ],
)
def test_has_letter(s, expected):
    assert has_letter(s) == expected


@pytest.mark.parametrize(
    "s,target,expected",
    [
        # 日文 → 各目标
        ("こんにちは世界", Language.ZH_CN, True),
        ("こんにちは世界", Language.EN, True),
        ("こんにちは世界", Language.JP, False),  # 已是日文
        # 英文 → 各目标
        ("Hello world", Language.ZH_CN, True),
        ("Hello world", Language.JP, True),
        ("Hello world", Language.EN, False),  # 已是英文
        # 含排版字符或变音字母的英文: 不得落入中文分支
        ("It won’t stop", Language.ZH_CN, True),  # U+2019
        ("Rain — and more…", Language.ZH_CN, True),  # U+2014 / U+2026
        ("Café Müller", Language.ZH_CN, True),
        ("Ready 😈", Language.ZH_CN, True),
        # 中文 (含简繁) → 一律不走 LLM
        ("你好世界", Language.ZH_CN, False),
        ("後愛上你", Language.ZH_CN, False),  # 繁→简由 zhconv 处理
        ("后爱上你", Language.ZH_TW, False),
        ("Rei Lakeside Lovers・神木麗", Language.ZH_CN, False),  # 中点不触发日文判定
        # 其他文字系统: 目标非英文时需要翻译
        ("Привет мир", Language.ZH_CN, True),
        ("안녕하세요", Language.ZH_CN, True),
        # 无字母: 数字与符号无需翻译
        ("", Language.ZH_CN, False),
        ("123-456", Language.ZH_CN, False),
        ("★★★★★", Language.ZH_CN, False),
        # 番号标题
        ("[HD] FC2-PPV-123456 {4K}", Language.ZH_CN, True),
        ("[HD] FC2-PPV-123456 {4K}", Language.EN, False),
    ],
)
def test_needs_llm_translation(s, target, expected):
    assert needs_llm_translation(s, target) == expected


@pytest.mark.parametrize(
    ("s", "target", "expected"),
    [
        ("中出し", Language.ZH_CN, True),
        ("デジモ", Language.ZH_TW, True),
        ("ハーレム", Language.JP, False),
        ("不倫", Language.ZH_CN, False),
        ("単体作品", Language.ZH_TW, False),
        ("中文字幕", Language.ZH_CN, False),
        ("3P", Language.ZH_CN, False),
        ("Blu-ray", Language.ZH_CN, False),
        ("4K", Language.ZH_CN, False),
        ("不倫", Language.EN, True),
        ("不倫", Language.JP, True),
        ("Drama", Language.JP, True),
        ("Drama", Language.EN, False),
        ("123", Language.EN, False),
        ("", Language.ZH_CN, False),
    ],
)
def test_tag_needs_translation(s, target, expected):
    assert tag_needs_translation(s, target) == expected


@pytest.mark.parametrize(
    ("text", "target", "expected"),
    [
        ("不倫", Language.ZH_CN, "不伦"),
        ("単体作品", Language.ZH_CN, "单体作品"),
        ("時間停止", Language.ZH_CN, "时间停止"),
        (
            "検査・権利・歩・図・帯・実・売・険・浜・沢・応・恵・薬・変・乗",
            Language.ZH_CN,
            "检查・权利・步・图・带・实・卖・险・浜・泽・应・惠・药・变・乘",
        ),
        ("単体作品", Language.ZH_TW, "單體作品"),
        ("不倫", Language.ZH_TW, "不倫"),
        ("沙家浜", Language.ZH_CN, "沙家浜"),
        ("芸香", Language.ZH_CN, "芸香"),
        ("薫", Language.ZH_CN, "薰"),
        ("捜査", Language.ZH_CN, "搜查"),
        ("乗馬", Language.ZH_TW, "乘馬"),
        ("受付嬢", Language.ZH_CN, "受付嬢"),
        # OpenCC 新旧字体表反推的字 (手写表之外, Q106); 中文常用字 (慎、芸) 不折.
        ("対象様", Language.ZH_CN, "对象样"),
        ("団体歳", Language.ZH_TW, "團體歲"),
        ("涙・拠点", Language.ZH_CN, "泪・据点"),
        ("慎重", Language.ZH_CN, "慎重"),
        ("内臓", Language.ZH_TW, "內臟"),
        ("内臓", Language.ZH_CN, "内脏"),
        ("発", Language.ZH_TW, "發"),
        ("中文字幕", Language.ZH_CN, "中文字幕"),
        ("数码马赛克", Language.ZH_CN, "数码马赛克"),
        ("3P", Language.ZH_CN, "3P"),
        ("中出し", Language.ZH_CN, "中出し"),
        ("不倫", Language.JP, "不倫"),
        ("不倫", Language.EN, "不倫"),
        ("", Language.ZH_CN, ""),
    ],
)
def test_to_target_glyphs(text, target, expected):
    assert to_target_glyphs(text, target) == expected
    assert to_target_glyphs(expected, target) == expected  # 幂等: 目标字形转换后不变


@pytest.mark.parametrize(
    ("text", "target", "expected"),
    [
        ("不伦", Language.ZH_CN, True),
        ("不倫", Language.ZH_CN, False),
        ("不倫", Language.ZH_TW, True),
        ("单体作品", Language.ZH_TW, False),
        ("中出し", Language.ZH_CN, False),
        ("3P", Language.ZH_CN, True),
        ("不倫", Language.JP, True),
    ],
)
def test_is_target_glyph(text, target, expected):
    assert is_target_glyph(text, target) is expected

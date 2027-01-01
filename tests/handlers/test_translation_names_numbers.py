"""(fork) Q518 演员名、Q519 一般数字、Q528 尖括号词与图标分隔的日文段. 名字与番号都是编的."""

from __future__ import annotations

import hashlib
from pathlib import Path
from unittest.mock import AsyncMock

import pytest

from amane.aggregate import tunables
from amane.config import HotSettings
from amane.enums import Language, MetadataField
from amane.handlers import ScrapeHandler
from amane.handlers.translate_terms import actor_terms, film_terms, given_name_tokens, source_credits
from amane.lineage.translation_link import made_from_voided_text
from amane.llm import LLMTranslator, TranslationCache, translation_check
from amane.llm.kana_words import FUNCTION_WORDS
from amane.llm.term_guard import protect
from amane.llm.translation_check import check_translation, japanese_sentences
from amane.utils.text import normalize_long_text


def _codes(translated: str, source: str, keep: tuple[str, ...] = (), *, bio: bool = False) -> dict[str, bool]:
    return {i.code: i.blocking for i in check_translation(translated, source, Language.ZH_CN, keep, bio=bio)}


@pytest.mark.parametrize(
    ("actor", "aliases", "plot", "name"),
    [
        ("架空ありさ", ["かくうありさ", "サリー"], "捜査官サリー。まさかの事態。", "サリー"),
        ("架空ハート", ["リリーさん"], "今回はロシアンガールのリリー嬢。", "リリー"),
        ("東条架澪", ["架澪さん"], "出張に行く事になった架澪。", "架澪"),
        ("西条実緒", [], "出張に行く事になった実緒。", "実緒"),
        ("架空ひな", ["Hina Kakuu"], "The tall babe Hina Kakuu is finally ready.", "Hina Kakuu"),
        ("架空莉子", ["Riko"], "My adorable sister-in-law Riko came home.", "Riko"),
        ("七瀬架空アリス", [], "押しに弱い妻・アリス。", "アリス"),
    ],
)
def test_cast_name_written_in_the_plot_must_be_kept(actor: str, aliases: list[str], plot: str, name: str) -> None:
    required, optional, _ = film_terms([actor], [], aliases, [], plot)
    assert name in required
    assert protect(plot, required, optional).missing("译文里没有这个名字。") != []


@pytest.mark.parametrize(
    "alias",
    ["ひかり", "なつ", "可愛", "アイドル"],
)
def test_ordinary_words_listed_as_aliases_stay_optional(alias: str) -> None:
    plot = f"{alias}の中で過ごす可愛い毎日。"
    assert alias not in film_terms(["架空花子"], [], [alias], [], plot)[0]


def test_signature_of_the_plot_source_is_kept() -> None:
    raw = {"prestige": {"actors": [{"name": "はるか", "gender": "female"}]}, "other": {"actors": [{"name": "みどり"}]}}
    plot = "愛人『はるか』と過ごすみどりの午後。"
    signed = source_credits(raw, "prestige")
    assert signed == ["はるか"]
    assert "はるか" in film_terms(["架空える"], [], [], [], plot, signed=signed)[0]


def test_actor_bio_keeps_former_name_reading_and_long_nickname() -> None:
    bio = "架空 メイ（かくう めい）は女優。\n以前は「仮田まり映（かりた まりえ）」の名で活動。「ひなぽよん」としても知られる。"
    required, optional, _ = actor_terms("架空 メイ", ["ひなぽよん", "架空堂ミカコさん"], bio, ([], [], []))
    assert {"仮田まり映", "ひなぽよん"} <= set(required)
    assert "かりた まりえ" in optional


@pytest.mark.parametrize(
    ("translated", "source"),
    [
        ("她在“仮田まり映（仮田麻里映）”的名义下活动。", "「仮田まり映（かりた まりえ）」の名で活動。"),
        ("2015年以“架空ことり（架空小鸟）”出道。", "2015年、「架空ことり（かくう ことり）」としてデビュー。"),
    ],
)
def test_reading_replaced_by_other_characters_is_reported(translated: str, source: str) -> None:
    assert "reading_rewritten" in _codes(translated, source, bio=True)


@pytest.mark.parametrize(
    ("translated", "source", "code", "blocking"),
    [
        ("一周自慰七八次。", "週8，9回でオナニーする。", "number_lost", False),
        ("可爱的合法少女。", "可愛い18歳の合法娘。", "number_lost", False),
        ("身高173公分的美女上司。", "長身美脚の女上司。", "number_invented", True),
        ("挤满女生的公交车。", "女子20人が乗る満員バス。", "number_lost", False),
        ("迎来极致高潮！", "大絶頂する3本番！", "number_lost", False),
        ("她身高1 58公分。", "身長は158cm。", "number_invented", True),
        ("2-22年出道。", "2022年デビュー。", "bad_date", True),
        ("1形似98年引退。", "1998年引退。", "bad_date", True),
        ("同年11月出演。", "同年に出演。読者もいる。", "number_invented", True),
        ("她出演过很多作品。", "約300本以上の作品に出演。", "number_lost", False),
    ],
)
def test_general_numbers_must_match_the_source(translated: str, source: str, code: str, blocking: bool) -> None:
    assert _codes(translated, source).get(code) is blocking


@pytest.mark.parametrize(
    ("translated", "source"),
    [
        ("三场正戏，一周八九次，二十人参加。", "3本番、週8，9回、20人参加。"),
        ("全天候服务的六十五岁左右男性。", "24時間対応の60歳半ばの男性。"),
        ("1993年出生，11月出道。", "平成5年生まれ、Novemberにデビュー。"),
        ("一万人关注，百分之百纯爱。", "フォロワー10000人、100%純愛。"),
        ("二十一年的作品，三人行。", "'21年の作品、3P。"),
        ("晚上7点前必须回去。", "門限は19時まで。"),
        ("欠下五千万日元。", "5000万の借金。"),
        ("用69姿势，态度发生了180度转变。", "一転してシックスナイン。"),
        ("限时特价￥12980，②两部。", "今だけ￥12.980、②2本。"),
    ],
)
def test_number_rewordings_are_not_reported(translated: str, source: str) -> None:
    assert not {"number_lost", "number_invented"} & set(_codes(translated, source))


def test_brand_annotation_is_not_a_person_reading() -> None:
    source = "「Kakuu（カクウ）」の一員。"
    assert "reading_rewritten" not in _codes("“Kakuu（架空）”的一员。", source, bio=True)


@pytest.mark.parametrize(
    ("translated", "source"),
    [
        ("100%纯真，24小时待命。", "１００％ピュア、２４時間対応。"),
        ("特价￥12980。", "今だけ￥12.980！"),
        ("初体验对象是35岁左右的男性。", "相手は30代半ばの男性。"),
        ("对象大约35左右。", "相手は30代半ばの男性。"),
        ("整个人来了个180大转弯。", "180度変わる。"),
        ("69的时候也很美。", "シックスナインの時も。"),
        ("“TsunaGu（连接）”出道。", "「TsunaGu（つなぐ）」としてデビュー。"),
    ],
)
def test_full_width_idioms_and_latin_annotations(translated: str, source: str) -> None:
    codes = _codes(translated, source, bio=True)
    assert not {"number_lost", "number_invented", "reading_rewritten"} & set(codes)


def test_angle_bracket_maker_name_is_not_a_tag() -> None:
    text = '<Das>专属 合作作品。<br>第二行<b>粗</b><a href="x">链接</a><ﾀﾞｽｯ！>'
    assert normalize_long_text(text) == "<Das>专属 合作作品。\n第二行粗链接<ﾀﾞｽｯ！>"


def test_japanese_between_pictures_is_found_without_a_full_stop() -> None:
    bio = "仔细一看真可爱！ \U0001fa75 属于事务所 \U0001fa75 本ﾘﾌﾟは気まぐれdmはavatar 来た人とお仕事のみ返信 \U0001fa75 本"
    assert japanese_sentences(bio) == ["本ﾘﾌﾟは気まぐれdmはavatar 来た人とお仕事のみ返信"]
    assert "sentence_untranslated" in _codes(bio, bio)


def test_alias_with_honorific_is_not_required() -> None:
    """「松本いちかちゃん」译成「松本いちか」不算改了名."""
    required = film_terms(["松本いちか"], [], ["いちかちゃん"], [], "彼女の松本いちかちゃん。")[0]
    assert "いちかちゃん" not in required


def test_check_thresholds_follow_settings() -> None:
    """(fork, E-21) 三个阈值改设置后行为随之不同."""
    lost = ("一起出门。", "友達3人と出かける。")
    invented = ("来了25个人。", "友達と出かける。")
    alias = "はるかは駅で待つ。"

    def required() -> list[str]:
        return film_terms(["架空花子"], [], ["はるか"], [], alias)[0]

    assert "number_lost" in _codes(*lost) and "number_invented" in _codes(*invented)
    assert "はるか" not in required()
    hot = HotSettings()
    hot.llm.check_min_lost_number = 4
    hot.llm.check_min_invented_number = 26
    hot.llm.check_min_hiragana_alias = 3
    before = tunables.llm_settings
    tunables.llm_settings = lambda: hot.llm
    try:
        assert "number_lost" not in _codes(*lost) and "number_invented" not in _codes(*invented)
        assert "はるか" in required()
    finally:
        tunables.llm_settings = before


def test_short_alias_tail_is_not_a_given_name() -> None:
    """三个字的别名「奏自由」的末两个字是普通词, 不当名; 展示名照认."""
    plot = "麻縄での拘束が体の自由を奪う。"
    assert "自由" not in film_terms(["架空花子"], [], ["奏自由"], [], plot)[0]
    assert "愛菜" in film_terms(["森愛菜"], [], [], [], "ある日の愛菜。")[0]


@pytest.mark.parametrize(
    "source",
    [
        "2003年に伊沢涼子（いざわりょうこ）として活動。",
        "旧芸名は前田 優希（まえだ ゆうき）。",
        "別名義 - 雷電マオ（らいでんまお）。",
        "アニメティックプラシーボ（あにぷら）のメンバー。",
    ],
)
def test_leading_words_are_not_read_as_a_name(source: str) -> None:
    assert translation_check.named_readings(source) == []


def test_line_start_and_quoted_names_are_still_read() -> None:
    assert translation_check.named_readings("原 波瑠（はら はる、）は元女優。") == [("原 波瑠", "はら はる")]
    assert translation_check.named_readings("「ハラハル（はらはる）」")[0][0] == "ハラハル"


def test_idiom_number_kept_in_translation_is_not_lost() -> None:
    """GDRD-016: 「６９などの」译成「从69体位等」."""
    assert "number_lost" not in _codes("从69体位等过渡。", "６９などの行為。")


def test_truncated_honorific_alias_is_not_required() -> None:
    """ONEZ-182: 别名「るるちゃ」不该匹配进「るるちゃん」."""
    assert "るるちゃ" not in film_terms(["有栖るる"], [], ["るるちゃ"], [], "彼女の有栖るるちゃん。")[0]


def test_costar_named_inside_a_work_title_is_required() -> None:
    """作品名里写着的合演者仍是必需名字 (『… 架空花子 架空月子』)."""
    known = (["架空月子"], [], [])
    assert "架空月子" in actor_terms("架空花子", [], "代表作は『W不倫 架空花子 架空月子』。", known)[0]


@pytest.mark.parametrize(
    "source",
    [
        "臼井 さと美（うすい さとみ）として活動。",
        "二の宮 すずか（にのみや すずか）名義。",
        "きみの雫（きみのしずく）の別名。",
    ],
)
def test_names_containing_no_or_to_are_read(source: str) -> None:
    assert translation_check.named_readings(source)[0][0] == source.split("（")[0]


@pytest.mark.parametrize(
    ("actor", "plot", "name"),
    [
        ("響乃うた", "独自に生成した媚薬をうたに飲ませ、昏睡状態に。", "うた"),
        ("架空ゆう", "妻のゆうは出かけた。", "ゆう"),
        ("架空れむ", "父親とれむの関係。", "れむ"),
        ("架空りん", "娘のりんは笑う。", "りん"),
    ],
)
def test_given_name_glued_to_kanji_by_a_particle(actor: str, plot: str, name: str) -> None:
    assert given_name_tokens([actor], plot) == [name]


@pytest.mark.parametrize(
    ("names", "plot"),
    [
        (["響乃うた"], "憎悪を抱くうただった。"),  # 送假名开头的串
        (["ことこと"], "ご主人様のことが好き。"),  # 形式名词
    ],
)
def test_okurigana_and_plain_words_are_not_given_names(names: list[str], plot: str) -> None:
    assert given_name_tokens(names, plot) == []


@pytest.mark.parametrize("particle", ["は", "を", "が", "で", "も", "の", "と", "に", "や", "へ"])
@pytest.mark.parametrize("name", [*sorted(FUNCTION_WORDS), "架空", "りん", "ありさ"])
def test_names_recognised_after_kanji_are_also_protected(name: str, particle: str) -> None:
    """认作必需的名就要换得掉、查得出: 汉字加助词后的每一处, 认名与换占位符两边一致."""
    plot = f"妻{particle}{name}を呼ぶ。"
    for found in given_name_tokens([f"山田{name}"], plot):
        assert protect(plot, [found]).terms == (found,)


def test_voided_text_recorded_before_the_term_table_grew() -> None:
    """(fork, A-04) 作废还原文本的记录是旧写法 (没换占位符) 时也认得出."""
    voided, now = "架空花子は駅へ。旧。", "架空花子は駅へ。"
    outputs = {hashlib.sha256(voided.encode("utf-8")).hexdigest(): "旧译文"}
    assert made_from_voided_text("旧译文", now, [voided], outputs, ["架空花子"], [])


def test_nickname_inside_a_work_title_is_not_a_rewritten_name() -> None:
    """285: 作品名『セフレちゃん かすみ …』译成「炮友小妹」是对的."""
    assert "name_rewritten" not in _codes(
        "『炮友小妹 香澄』上榜, 佳澄酱。", "『セフレちゃん かすみ ー会えば』がランクイン。", bio=True
    )
    assert "name_rewritten" in _codes("赛芙蕾酱来了。", "セフレちゃんが来た。", bio=True)


@pytest.mark.asyncio
async def test_old_plot_cache_row_keyed_before_the_term_table_grew(tmp_path: Path) -> None:
    """(fork, A-04) 旧原文的缓存行只有旧写法 (没换占位符) 时, 也算这部片译过."""
    cache = TranslationCache(tmp_path / "translations.db")
    try:
        await cache.put("⟦T1⟧と架空月子は駅へ。旧。", Language.ZH_CN, MetadataField.PLOT, "prompt", "旧译文", "m")
        translator = LLMTranslator(AsyncMock(), cache, rate_limit=1000)
        terms = (["架空花子", "架空月子"], [], [])
        assert await ScrapeHandler._old_plot_cached(
            translator, ["架空花子と架空月子は駅へ。旧。"], Language.ZH_CN, terms
        )
    finally:
        await cache.close()


def test_lost_short_name_after_kanji_and_particle_is_reported() -> None:
    """ARBB-047: 「名前はゆり」的名被译成汉字要查得出."""
    assert "name_lost" in _codes("她的名字叫百合。", "名前はゆり。", ("ゆり",))


@pytest.mark.parametrize("suffix", ["ちゃんに", "さんの", "くんと"])
def test_given_name_before_honorific_and_particle(suffix: str) -> None:
    """名的假名写法只在全平假名读音里有时, 「名+称呼+助词」也认得出."""
    assert given_name_tokens(["日向理名", "ひなたりな"], f"3年生のりな{suffix}ドビューっと。") == ["りな"]


@pytest.mark.parametrize(
    ("source", "translated", "name"),
    [
        # 假名名: 汉字加助词后那处以前没换占位符, 写成了汉字
        ("ゆうは帰った。教授の手はゆうの腰へ。", "ゆう回家了。教授的手伸向了优的腰间。", "ゆう"),
        # 句数对不上也按次数认
        ("ゆうは帰った。教授の手はゆうの腰へ。", "ゆう回家了，教授的手伸向了优的腰间。", "ゆう"),
        # 句数相同但拆法不同, 逐句错开一位: 某句译文里这个名比原句多, 按总次数判
        (
            "彼は言った。教授の手はゆうの腰へ。ゆうは黙った。そして夜。",
            "他开口了。她愣住了。教授的手伸向了优的腰间。ゆう沉默了。",
            "ゆう",
        ),
        # 「她们」说的不是她一个人
        ("あいは帰った。北はあいを騙す。", "あい回家了。北欺骗了爱，把她们带走。", "あい"),
        # 带称呼的署名按名本身数 (汉字名)
        ("涼子は来た。俺は涼子を呼ぶ。", "涼子来了。我呼唤凉子。", "涼子さん"),
    ],
)
def test_name_rewritten_in_one_of_several_places(source: str, translated: str, name: str) -> None:
    issues = check_translation(translated, source, Language.ZH_CN, [name], stored=True)
    assert [i.code for i in issues] == ["name_rewritten"]


@pytest.mark.parametrize(
    ("source", "translated"),
    [
        ("ゆうは帰った。教授の手はゆうの腰へ。", "ゆう回家了。教授的手伸向了她的腰间。"),  # 换成代词
        ("ゆうは帰った。教授の手はゆうの腰へ。", "ゆう回家了。教授的手伸向了ゆう的腰间。"),  # 都保住了
        ("ゆうは帰った。そして、ゆうは寝た。", "ゆう回家了。然后睡了。"),  # 那一处当时换了占位符: 只是省略
    ],
)
def test_omitted_or_pronoun_is_not_a_rewritten_name(source: str, translated: str) -> None:
    assert not check_translation(translated, source, Language.ZH_CN, ["ゆう"], stored=True)


def test_fresh_translation_is_not_judged_by_kana_name_count() -> None:
    """刚翻的译文名字是占位符送的, 少掉的只会是省略, 不为它重问."""
    source = "ゆうは帰った。教授の手はゆうの腰へ。"
    assert not check_translation("ゆう回家了。教授的手伸向腰间。", source, Language.ZH_CN, ["ゆう"])

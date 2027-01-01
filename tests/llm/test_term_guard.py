"""人名占位符保护: 替换、词边界、还原、写法偏差容错与译后核对."""

import time

import pytest

from amane.handlers.translate_terms import known_names_in
from amane.llm.term_guard import (
    PLACEHOLDER_NOTE,
    GuardedText,
    fewer_term_guards,
    glossary_note,
    has_placeholders,
    lost_glossary,
    protect,
    unromanized_glossary,
)


def test_protect_replaces_longest_first_without_overlap() -> None:
    text = "水谷あおいは女優。あおいとも呼ばれ、水谷あおいは出演した。"
    guarded = protect(text, ["あおい", "水谷あおい", "未出现"])
    assert guarded.terms == ("水谷あおい", "あおい")
    assert guarded.text == "⟦T1⟧は女優。⟦T2⟧とも呼ばれ、⟦T1⟧は出演した。"
    assert has_placeholders(guarded.text)


def test_protect_without_present_terms_is_identity() -> None:
    guarded = protect("普通の文章", ["水谷あおい", "", "  "])
    assert guarded.text == "普通の文章" and guarded.terms == ()
    assert guarded.restore("原样") == "原样"
    assert guarded.missing("原样") == []
    assert not has_placeholders(guarded.text)


def test_restore_returns_original_names_even_with_spacing_noise() -> None:
    guarded = protect("斎藤まりなは新ありな所属。", ["斎藤まりな", "新ありな"])
    assert guarded.restore("⟦T1⟧是⟦ T2 ⟧的演员。") == "斎藤まりな是新ありな的演员。"


def test_restore_rejects_unknown_canonical_marker_but_required_loss_is_judged_by_missing() -> None:
    guarded = protect("斎藤まりなは新ありな所属。", ["斎藤まりな", "新ありな"])
    assert guarded.restore("⟦T1⟧是⟦T2⟧的演员⟦T9⟧。") is None  # 陌生编号
    restored = guarded.restore("⟦T1⟧是新亚里奈的演员。")
    assert restored == "斎藤まりな是新亚里奈的演员。" and guarded.missing(restored) == ["新ありな"]  # T2 丢了
    assert guarded.missing("斎藤まりな是新ありな的演员。") == []  # 没写占位符但直接写出原名: 通过


def test_restore_accepts_common_placeholder_variants_within_range_only() -> None:
    guarded = protect("斎藤まりなは新ありな所属。", ["斎藤まりな", "新ありな"])
    assert guarded.restore("【T1】是[T2]的演员。") == "斎藤まりな是新ありな的演员。"
    assert guarded.restore("⟦Ｔ１⟧是⟦T２⟧的演员。") == "斎藤まりな是新ありな的演员。"
    assert guarded.restore("[T1]是[T9]。") == "斎藤まりな是[T9]。"  # 范围外的变体不认, 原样留着


def test_optional_terms_may_be_dropped_but_required_may_not() -> None:
    guarded = protect("水谷あおい (みずたに あおい) は女優。", ["水谷あおい"], ["みずたに あおい"])
    assert guarded.text == "⟦T1⟧ (⟦T2⟧) は女優。"
    assert guarded.missing("水谷あおい是女优。") == []  # 读音别名被并掉: 允许
    assert guarded.missing("是女优。") == ["水谷あおい"]
    assert protect("あおいは女優", ["あおい"], ["あおい"]).terms == ("あおい",)  # 同名以必需为准


def test_name_written_with_a_space_is_protected_and_restored_as_written() -> None:
    guarded = protect("水谷 あおい（みずたに あおい）は女優。水谷あおいも。", ["水谷あおい"], ["みずたにあおい"])
    assert guarded.terms == ("水谷 あおい", "みずたに あおい", "水谷あおい")
    assert guarded.text == "⟦T1⟧（⟦T2⟧）は女優。⟦T3⟧も。"
    assert guarded.restore("⟦T1⟧是女优。⟦T3⟧也是。") == "水谷 あおい是女优。水谷あおい也是。"
    # (fork) 名字检查忽略空格差异: 「水谷 あおい」与「水谷あおい」是同一个名字, 只写了一种也不算缺.
    assert guarded.missing("水谷 あおい是女优。") == []
    assert guarded.missing("别人是女优。") == ["水谷 あおい", "水谷あおい"]
    assert guarded.missing("水谷 あおい和水谷あおい") == []


def test_katakana_and_latin_names_need_word_boundaries() -> None:
    text = "テクニックとニックネームとレッドドラゴンとEIGHTMANとMILKYと、ニックはレッドとTMAとMILKに会った。"
    guarded = protect(text, ["ニック", "レッド", "TMA", "MILK"])
    assert guarded.terms == ("ニック", "レッド", "TMA", "MILK")
    assert (
        guarded.text == "テクニックとニックネームとレッドドラゴンとEIGHTMANとMILKYと、⟦T1⟧は⟦T2⟧と⟦T3⟧と⟦T4⟧に会った。"
    )
    # 前后是汉字 / 平假名 / 标点时照常命中, 长音符算片假名
    assert protect("ニックー", ["ニック"]).terms == ()
    assert protect("「ニック」と", ["ニック"]).terms == ("ニック",)


def test_two_letter_hiragana_names_need_a_non_hiragana_left_neighbour() -> None:
    assert (
        protect("うっかりさんは、りさは笑った。「りさ」と", ["りさ"]).text == "うっかりさんは、⟦T1⟧は笑った。「⟦T1⟧」と"
    )
    assert protect("ひまりと話した", ["ひまり"]).terms == ("ひまり",)
    assert protect("つかない", ["かな"]).terms == ()  # 前面紧挨平假名: 当作词的一部分, 不保护


def test_text_with_placeholder_brackets_is_not_substituted_but_still_checked() -> None:
    guarded = protect("原文自带⟦T1⟧标记。水谷あおいは女優。", ["水谷あおい"])
    assert guarded.text == "原文自带⟦T1⟧标记。水谷あおいは女優。" and guarded.terms == ()
    assert guarded.checks == ("水谷あおい",)
    assert guarded.missing("水谷蔚是女优") == ["水谷あおい"]
    assert guarded.missing("水谷あおい是女优") == []


def test_substitute_false_only_checks() -> None:
    guarded = protect("水谷 あおいは女優。", ["水谷あおい"], substitute=False)
    assert guarded.text == "水谷 あおいは女優。" and guarded.checks == ("水谷 あおい",)


def test_required_name_absorbed_by_longer_optional_name_stays_required() -> None:
    guarded = protect("水谷あおい子さん", ["あおい"], ["水谷あおい子"])
    # 「あおい」被更长的别名包住: 那个长名按必需处理, 译文丢了就算改名
    assert guarded.terms == ("水谷あおい子",) and guarded.optional == frozenset()
    assert guarded.missing("这位女士") == ["水谷あおい子"]


def test_notes() -> None:
    assert "⟦T1⟧" in PLACEHOLDER_NOTE
    assert glossary_note([]) == ""
    note = glossary_note(["マドンナ"])
    assert "マドンナ" in note and "不要音译成汉字" in note


def test_short_hiragana_name_after_particle_still_a_name() -> None:
    """前一个字是 の/と/た/る/に/く 时仍认作名字; 动词词干等仍挡住."""
    for lead in "のとたるにく":
        assert protect(f"{lead}ひまり", ["ひまり"]).terms == ("ひまり",)
    for text, name in [("うっかりさん", "りさ"), ("嫌がりな", "りな"), ("揉ませるか", "るか"), ("とりえな", "えな")]:
        assert protect(text, [name]).terms == (), text
    assert protect("は友人のひまりと", ["ひまり"]).terms == ("ひまり",)


@pytest.mark.parametrize(
    ("text", "name", "found"),
    [
        ("田舎で暮らすもなか", "もなか", True),
        ("舌でかんなの", "かんな", True),
        ("優しいひまり先生", "ひまり", True),
        ("そしてあすかは", "あすか", True),
        ("そんなひかると", "ひかる", True),
        ("取返しのつかない", "かな", False),  # 2 个字的不放宽
        ("一部なのではないか", "はな", False),
        ("腕にしがみつき、絡みつき", "みつき", False),  # 落在普通词里
        ("腕を掴むみつき", "みつき", True),
        ("たださやかには", "さやか", True),
        ("ささやかな幸せ", "さやか", False),
        ("妻でありながら", "ありな", False),
        ("今日のありなが", "ありな", True),
        ("ただはるかには敵わない", "はるか", True),  # 两可的按名字
        ("それよりはるかに良い", "はるか", False),
        ("嫌がるみなみに", "みなみ", True),
        ("嫌がるみなみに", "るみな", False),
        ("ともかくんと", "ともか", True),
        ("ともかく行く", "ともか", False),
        ("見たことのない", "ことの", False),  # 与虚词同形的仍要词界
        ("「ことの」と", "ことの", True),
        ("あんなに笑う", "あんな", False),
        ("至れり尽くせり の奉仕", "せりの", False),
        ("たまらないかんなちゃん", "かんな", True),
        ("わかんなくなる", "かんな", False),
        ("太ももに触れる", "もも", False),
        ("小さいつなちゃん", "つな", True),  # 2 个字的后面跟着称呼就认
        ("小さいつなに", "つな", False),
        ("優しいみなさん", "みな", False),
        # 2 个字的名后面要接得上助词、称呼或不是平假名的字
        ("ゆいたちは", "ゆい", True),
        ("ゆいだけが、", "ゆい", True),
        ("「はなだよ」", "はな", True),
        ("昨夜のみおから聞く", "みお", True),
        ("驚いたことはなく", "はな", False),
        ("何もかも捨てたにもかかわらず", "もか", False),
        ("手が離れない", "れな", False),
        ("ついに。さらに激しく", "さら", False),
        ("妹のさらは、", "さら", True),
        ("駄目だと、わかっていて", "わか", False),
        ("妹のわかが", "わか", True),
        ("戻れるのかな～？", "かな", False),
        ("隣にいるかなは", "かな", True),
        ("豊かな胸", "かな", False),
        ("幸せな生活", "せな", False),
        ("至れり尽くせり の奉仕", "せり", False),
        ("病みつきになる", "みつき", False),
        ("ふたりの夜", "りの", False),
        ("訪ねてきたりの。", "りの", True),
    ],
)
def test_three_letter_hiragana_name_is_found_after_any_letter(text: str, name: str, found: bool) -> None:
    assert protect(text, [name]).terms == ((name,) if found else ())


def test_known_names_in_prefilter_matches_regex_and_is_fast() -> None:
    names = [f"人物{i:05d}" for i in range(7000)] + ["水谷あおい", "ニック"]
    text = "水谷あおいは女優。ニックネームもある。人物00007が出た。"
    assert sorted(known_names_in(text, names)) == sorted(
        ["水谷あおい", "人物00007"]
    )  # ニックネーム 里的 ニック 被词边界挡住
    known_names_in(text, names)  # 预热正则缓存
    t0 = time.perf_counter()
    for _ in range(20):
        known_names_in(text, names)
    assert (time.perf_counter() - t0) / 20 < 0.5  # 改前每次约 1 秒; 机器忙时改后的也到过 0.15 秒


def test_unromanized_glossary_warns_only_when_name_vanished_without_latin() -> None:
    assert unromanized_glossary("玛当劳出品。", ["マドンナ"]) == ["マドンナ"]
    assert unromanized_glossary("Madonna 出品。", ["マドンナ"]) == []
    assert unromanized_glossary("マドンナ出品。", ["マドンナ"]) == []
    assert unromanized_glossary("出品。", ["SODクリエイト"]) == []  # 非纯片假名不判
    assert glossary_note(["b", "a", "b"]) == glossary_note(["a", "b"])  # 排序去重, 提示词稳定


def test_lost_glossary_flags_title_like_names_that_were_paraphrased() -> None:
    """(fork) 片名式的系列名被意译 (素人ホイホイえろきゅん -> 素人诱惑美少年) 要查出来; 原样保留、字间多一个空格不算丢;
    全片假名名字 (可写成拉丁字母)、太短的名字、空名字不判."""
    series = "素人ホイホイえろきゅん"
    assert lost_glossary("素人诱惑美少年第2弹", [series]) == [series]
    assert lost_glossary(f"{series}第2弹", [series]) == []
    assert lost_glossary("素人ホイホイ えろきゅん第2弹", [series]) == []
    assert lost_glossary("玛当劳出品", ["マドンナ", "AB", "", "  "]) == []  # 片假名 / 太短 / 空
    assert lost_glossary("Tameike Goro出品", ["溜池ゴロー"]) == []  # 换过写法再送的片商名
    assert lost_glossary("溜池五郎出品", ["溜池ゴロー"]) == ["溜池ゴロー"]
    assert lost_glossary("没有", ["SODクリエイト", "SODクリエイト"]) == ["SODクリエイト"]  # 去重


def test_known_names_in_matches_names_containing_spaces() -> None:
    """名字自带空格 (罗马字别名、姓名间空格) 也要过预筛."""
    from amane.handlers.translate_terms import _in_text

    assert _in_text("水谷 あおい", "水谷 あおいは女優")
    assert _in_text("Asada Himari", "Asada Himari is an actress")


def test_missing_ignores_space_differences_in_names() -> None:
    """(fork) 模型把「涼森 れむ」写成「涼森れむ」(或全角空格): 名字没丢, 不算缺."""
    guarded = protect("涼森 れむが出演", ["涼森 れむ"], substitute=False)
    assert guarded.checks == ("涼森 れむ",)
    assert guarded.missing("涼森れむ出演") == []
    assert guarded.missing("涼森　れむ出演") == []
    assert guarded.missing("别人出演") == ["涼森 れむ"]


@pytest.mark.parametrize(
    ("translated", "lost"),
    [
        ("⟧T2⟧兴奋不已, ⟦T1⟧也是。", []),  # 括号写反也认得出是哪一个
        ("⟦T1⟧和⟦T2⟦走了。", []),
        ("⟦T1⟧和⟦T2⟧, 还有⟦T1形⟧。", ["⟦", "T1", "⟧"]),
        ("⟦T1⟧和⟦T2⟧, T2笑了。", ["T2"]),
        ("⟦T1⟧和⟦T2⟧、⟧、⟧。", ["⟧", "⟧"]),
        ("⟦T1⟧和⟦T2⟧穿着T3恤, 用T10。", []),  # 不是本次的编号
    ],
)
def test_leftover_placeholder_fragments_are_not_accepted(translated: str, lost: list[str]) -> None:
    guarded = protect("水谷あおいと木下ひまり。", ["水谷あおい", "木下ひまり"])
    restored = guarded.restore(translated)
    assert restored is not None and guarded.missing(restored) == lost


def test_marks_written_in_the_original_are_not_fragments() -> None:
    guarded = protect("水谷あおいがT1サイズを着る。", ["水谷あおい"])
    assert guarded.missing("水谷あおい穿T1号。") == []
    assert GuardedText("名前なし").missing("T1⟧") == []  # 没换过占位符


@pytest.mark.parametrize(
    ("text", "required"),
    [
        ("人妻の真紀(水谷あおい)は、夫と暮らす。", False),
        ("人妻の真紀（水谷あおい）は、夫と暮らす。", False),
        ("人妻の真紀(水谷あおい)は、夫と暮らす。水谷あおいの代表作。", True),  # 正文里也写到
        ("(水谷あおい)は、夫と暮らす。", True),  # 前面没有别的名字
        ("主演。(水谷あおい)は、夫と暮らす。", True),
        ("真紀(水谷あおい", True),  # 括号没有配对
    ],
)
@pytest.mark.parametrize("substitute", [True, False])
def test_name_only_annotating_a_role_may_be_dropped(text: str, required: bool, substitute: bool) -> None:
    guarded = protect(text, ["水谷あおい"], substitute=substitute)
    assert bool(guarded.missing("人妻真纪和丈夫一起生活。")) is required


@pytest.mark.parametrize(
    ("text", "found"),
    [
        ("それよりではるかに良い。", []),
        ("共演のはるかと話す。", ["はるか"]),
        ("はるかは女優。", ["はるか"]),
    ],
)
def test_library_wide_three_letter_names_still_need_a_word_start(text: str, found: list[str]) -> None:
    assert known_names_in(text, ["はるか"]) == found


def test_short_hiragana_name_after_kanji_and_particle() -> None:
    """(fork) 「名前はゆり」「媚薬をうたに」: 汉字后的单字助词也算词界, 要换占位符."""
    assert protect("全て知っている。名前はゆり。28歳。", ["ゆり"]).terms == ("ゆり",)
    for particle in "をはがでも":
        assert protect(f"名前{particle}ゆり。", ["ゆり"]).terms == ("ゆり",), particle
    for particle in "へや":  # 「艶やかな」「へようこそ」: 不认
        assert protect(f"名前{particle}ゆり。", ["ゆり"]).terms == (), particle
    assert protect("運命のであいが", ["あい"]).terms == ()  # 前面的助词接在平假名后面: 是词的一部分
    for text, name in [("強がりな性格", "りな"), ("怖がるな", "るな"), ("嫌がるか", "るか")]:
        assert protect(text, [name]).terms == (), text
    assert protect("町田がりんを襲い", ["りん"]).terms == ("りん",)


@pytest.mark.parametrize(
    ("text", "name"),
    [
        ("妻は爽やかな笑顔で", "かな"),
        ("妻は昼下がりの公園で", "りの"),
        ("女をさらって犯す", "さら"),
        ("浅はかな夫", "かな"),
        ("教師である", "ある"),
        ("病気がちな母", "ちな"),
        ("愛液をまき散らし", "まき"),
        ("接客はかなり近い", "かなり"),
        ("夜の世界へようこそ", "よう"),
        ("夫がここにいない", "ここ"),
        ("オアシス空間がここにあります！", "ここ"),
        ("血の繋がりの深い", "りの"),
        ("強がりの彼女", "りの"),
        ("寒がりの妻", "りの"),
        ("留守がちなのを知る", "ちな"),
        ("病気がちなので", "ちな"),
        ("盛り上がるか！", "るか"),
        ("立ち上がるな！", "るな"),
        ("気がつき始めた", "つき"),
    ],
)
def test_common_words_after_kanji_are_not_names(text: str, name: str) -> None:
    assert protect(text, [name]).terms == ()


def test_common_words_do_not_break_the_actor_names_around_them() -> None:
    assert protect("妻のかなは爽やかな笑顔で", ["かな"]).text == "妻の⟦T1⟧は爽やかな笑顔で"
    assert protect("妻のりのは昼下がりの公園で", ["りの"]).text == "妻の⟦T1⟧は昼下がりの公園で"
    guarded = protect("上司がりなを呼び出す。", ["りな"])  # 只按「強がり」等词干排除, 不是任何汉字加「が」
    assert guarded.text == "上司が⟦T1⟧を呼び出す。"
    assert guarded.missing("上司把梨奈叫了出来。") == ["りな"]


@pytest.mark.parametrize(
    ("text", "name"),
    [
        ("夫がここに迫る", "ここ"),
        ("公園でさえちゃんに会う", "さえ"),
        ("子供があるさんを呼ぶ", "ある"),
        ("年上がるかを呼ぶ", "るか"),
    ],
)
def test_ambiguous_writings_after_particle_stay_names(text: str, name: str) -> None:
    assert protect(text, [name]).terms == (name,)


def test_fewer_term_guards_find_names_written_with_a_space() -> None:
    text = "『架空 花子』と架空月子は駅へ。"
    only_first = protect(text, ["架空花子"]).text
    assert only_first == "『⟦T1⟧』と架空月子は駅へ。"
    assert only_first in [g.text for g in fewer_term_guards(text, ["架空花子", "架空月子"], [])]


def test_fewer_term_guards_include_the_earlier_matching() -> None:
    """(fork, A-04) 汉字加助词后的位置以前不换占位符: 按那时写法记的记录、缓存还要认得出."""
    text = "町田がりんを襲い、りんは泣いた。"
    assert protect(text, ["りん"]).text == "町田が⟦T1⟧を襲い、⟦T1⟧は泣いた。"
    assert "町田がりんを襲い、⟦T1⟧は泣いた。" in [g.text for g in fewer_term_guards(text, ["りん"], [])]

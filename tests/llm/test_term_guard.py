"""人名占位符保护: 替换、词边界、还原、写法偏差容错与译后核对."""

from amane.llm.term_guard import PLACEHOLDER_NOTE, glossary_note, has_placeholders, protect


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
    assert guarded.missing("水谷 あおい是女优。") == ["水谷あおい"]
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


def test_short_hiragana_names_need_a_non_hiragana_left_neighbour() -> None:
    assert (
        protect("うっかりさんは、りさは笑った。「りさ」と", ["りさ"]).text == "うっかりさんは、⟦T1⟧は笑った。「⟦T1⟧」と"
    )
    assert protect("ひまりと話した", ["ひまり"]).terms == ("ひまり",)
    assert protect("あおいひまり", ["ひまり"]).terms == ()  # 前面紧挨平假名: 当作词的一部分, 不保护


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

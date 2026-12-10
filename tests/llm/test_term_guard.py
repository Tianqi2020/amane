"""专名占位符保护: 替换、还原、丢失检测与译后核对."""

from amane.llm.term_guard import PLACEHOLDER_NOTE, has_placeholders, missing_terms, protect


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
    assert not has_placeholders(guarded.text)


def test_restore_returns_original_names_even_with_spacing_noise() -> None:
    guarded = protect("斎藤まりなはマドンナ所属。", ["斎藤まりな", "マドンナ"])
    assert guarded.restore("⟦T1⟧是⟦ T2 ⟧的演员。") == "斎藤まりな是マドンナ的演员。"


def test_restore_rejects_lost_or_unknown_placeholders() -> None:
    guarded = protect("斎藤まりなはマドンナ所属。", ["斎藤まりな", "マドンナ"])
    assert guarded.restore("⟦T1⟧是玛当劳的演员。") is None  # T2 丢了
    assert guarded.restore("⟦T1⟧是⟦T2⟧的演员⟦T9⟧。") is None  # 陌生编号
    assert guarded.restore("斋藤麻里奈是玛当劳的演员。") is None  # 全丢


def test_missing_terms_checks_only_terms_present_in_source() -> None:
    assert missing_terms("木下ひまりが出演", "木下阳葵出演了", ["木下ひまり", "春陽モカ"]) == ["木下ひまり"]
    assert missing_terms("木下ひまりが出演", "木下ひまり出演了", ["木下ひまり", "春陽モカ"]) == []


def test_note_mentions_placeholder_format() -> None:
    assert "⟦T1⟧" in PLACEHOLDER_NOTE


def test_optional_terms_may_be_dropped_but_required_may_not() -> None:
    guarded = protect("水谷あおい (みずたに あおい) は女優。", ["水谷あおい"], ["みずたに あおい"])
    assert guarded.text == "⟦T1⟧ (⟦T2⟧) は女優。"
    assert guarded.restore("⟦T1⟧是女优。") == "水谷あおい是女优。"  # 读音别名被并掉: 允许
    assert guarded.restore("⟦T2⟧是女优。") is None  # 本名丢了: 不允许
    assert protect("あおいは女優", ["あおい"], ["あおい"]).terms == ("あおい",)  # 同名以必需为准


def test_name_written_with_a_space_is_protected_and_restored_as_written() -> None:
    guarded = protect("水谷 あおい（みずたに あおい）は女優。水谷あおいも。", ["水谷あおい"], ["みずたにあおい"])
    assert guarded.terms == ("水谷 あおい", "みずたに あおい", "水谷あおい")
    assert guarded.text == "⟦T1⟧（⟦T2⟧）は女優。⟦T3⟧も。"
    assert guarded.restore("⟦T1⟧是女优。⟦T3⟧也是。") == "水谷 あおい是女优。水谷あおい也是。"
    assert guarded.missing("水谷 あおい是女优。") == ["水谷あおい"]  # 必需的另一写法不在译文里
    assert guarded.missing("水谷 あおい和水谷あおい") == []

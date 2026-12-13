import pytest

from amane.performer_flag.categories import (
    dmm_categories,
    merge,
    nhpedia_categories,
    resolve,
    somurie_categories,
    words_in,
)
from amane.performer_flag.kinds import CategoryBasis, PerformerCategory
from amane.performer_flag.numbers import key_of_cid, key_of_number, keys_in_text, label_of

C = PerformerCategory


@pytest.mark.parametrize(
    ("cid", "expected"),
    [
        ("pets073", "pets:73"),
        ("h_1234real00923", "real:923"),
        ("1nhdta969", "nhdta:969"),
        ("stars00416", "stars:416"),
        ("sdde733v", "sdde:733"),
        ("getchu0001", None),
        ("", None),
        ("12345", None),
    ],
)
def test_key_of_cid(cid: str, expected: str | None) -> None:
    assert key_of_cid(cid) == expected


@pytest.mark.parametrize(
    ("number", "expected"),
    [("PETS-073", "pets:73"), (" REAL-923 ", "real:923"), ("sdde-733-V", None), ("FC2-PPV-123", None), ("abc", None)],
)
def test_key_of_number(number: str, expected: str | None) -> None:
    assert key_of_number(number) == expected


def test_keys_in_text_dedups_and_ignores_non_film() -> None:
    assert keys_in_text("【PETS-073】と【pets073】と【FC2-123】") == ["pets:73"]


def test_label_roundtrip() -> None:
    assert label_of("real:923") == "REAL-923"


def test_dmm_categories_maps_the_three_categories_and_ignores_others() -> None:
    bases = dmm_categories(["ニューハーフ", "女装・男の娘", "アナルセックス（男の娘）", "巨乳", " ニューハーフ "])
    assert [(b.text, b.category) for b in bases] == [
        ("ニューハーフ", C.NEWHALF),
        ("女装・男の娘", C.CROSSDRESS_ANY),
        ("アナルセックス（男の娘）", C.CROSSDRESS_ANY),
    ]


@pytest.mark.parametrize(
    ("text", "expected"),
    [
        ("日本のニューハーフのAV女優", [C.NEWHALF]),
        ("男の娘のAV女優", [C.OTOKONOKO]),
        ("女装子のAV女優", [C.CROSSDRESSER]),
        ("女装子", [C.CROSSDRESSER]),
        ("普通の女優", []),
    ],
)
def test_words_in(text: str, expected: list[PerformerCategory]) -> None:
    assert words_in(text) == expected


def test_nhpedia_definition_sentence_is_stored_as_basis_text() -> None:
    bases = nhpedia_categories("那々未（ななみ、8月22日 -）は、日本のニューハーフのAV女優。2020年デビュー。")
    assert bases == [CategoryBasis("nhpedia", "那々未（ななみ、8月22日 -）は、日本のニューハーフのAV女優。", C.NEWHALF)]


@pytest.mark.parametrize(
    ("counts", "expected"),
    [
        ((5, 1, 0, 0), [C.NEWHALF]),
        ((0, 4, 3, 1), [C.OTOKONOKO]),
        ((0, 4, 1, 3), [C.CROSSDRESSER]),
        ((0, 4, 2, 2), [C.CROSSDRESS_ANY]),
        ((0, 0, 0, 0), []),
    ],
)
def test_somurie_majority(counts: tuple[int, int, int, int], expected: list[PerformerCategory]) -> None:
    assert [b.category for b in somurie_categories(*counts)] == expected


def test_somurie_tie_lists_both_top_categories() -> None:
    assert {b.category for b in somurie_categories(2, 2, 0, 0)} == {C.NEWHALF, C.CROSSDRESS_ANY}


def test_resolve_prefers_nhpedia_over_other_sources_and_keeps_all_bases() -> None:
    bases = [
        CategoryBasis("dmm", "女装・男の娘", C.CROSSDRESS_ANY),
        CategoryBasis("nhpedia", "…男の娘…", C.OTOKONOKO),
        CategoryBasis("av_somurie", "…", C.CROSSDRESS_ANY),
    ]
    resolved = resolve(bases)
    assert resolved.categories == (C.OTOKONOKO,)
    assert not resolved.conflict
    assert resolved.bases == tuple(bases)


def test_resolve_marks_conflict_when_sources_disagree() -> None:
    resolved = resolve(
        [CategoryBasis("nhpedia", "ニューハーフ", C.NEWHALF), CategoryBasis("av_somurie", "女装・男の娘", C.OTOKONOKO)]
    )
    assert resolved.conflict
    assert set(resolved.categories) == {C.NEWHALF, C.OTOKONOKO}


def test_resolve_without_basis_is_unknown() -> None:
    resolved = resolve([])
    assert resolved.categories == (C.UNKNOWN,)
    assert not resolved.conflict


def test_merge_drops_vaguer_members() -> None:
    assert merge([C.CROSSDRESS_ANY], [C.OTOKONOKO]) == (C.OTOKONOKO,)
    assert merge([C.UNKNOWN], [C.NEWHALF]) == (C.NEWHALF,)
    assert merge([C.UNKNOWN]) == (C.UNKNOWN,)

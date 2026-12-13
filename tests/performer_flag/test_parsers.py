from typing import Any

import pytest

from amane.performer_flag import av_somurie, nhpedia
from amane.performer_flag.kinds import ListSource, PerformerCategory

C = PerformerCategory


@pytest.mark.parametrize(
    ("raw", "main", "aliases"),
    [
        ("愛川ななみ（白石ななみ）", "愛川ななみ", ["白石ななみ"]),
        ("桃谷りり(アンナ、Riri)", "桃谷りり", ["アンナ", "Riri"]),
        ("那々未", "那々未", []),
        ("A(B)(C/D)", "A", ["B", "C", "D"]),
    ],
)
def test_split_name_extracts_bracket_aliases(raw: str, main: str, aliases: list[str]) -> None:
    assert av_somurie.split_name(raw) == (main, aliases)


def test_parse_description_reads_aliases_and_pole_field() -> None:
    aliases, profile = av_somurie.parse_description("<p>別名：ななみ、ナナ<br />竿／玉：あり／あり</p>")
    assert aliases == ["ななみ", "ナナ"]
    assert profile == {"竿／玉": "あり／あり"}


def test_parse_description_without_fields_is_empty() -> None:
    assert av_somurie.parse_description("<p>紹介文のみ</p>") == ([], {})


def test_parse_categories_from_real_page(som_categories: list[dict[str, Any]]) -> None:
    cats = av_somurie.parse_categories(som_categories)
    assert len(cats.actors) > 50, "演员分类 (あ行…わ行 的子分类) 应被识别"
    assert len(cats.actor_ids) == len(cats.actors)
    assert not cats.top  # 顶层分类不在这一页
    assert all(actor.source is ListSource.AV_SOMURIE and actor.names for actor in cats.actors)


def test_top_categories_are_recognised_by_name() -> None:
    rows = [
        {"id": 51, "parent": 0, "name": "女装・男の娘", "description": "", "link": "u"},
        {"id": 490, "parent": 0, "name": "ニューハーフ", "description": "", "link": "u"},
        {"id": 125, "parent": 0, "name": "外国人女優", "description": "", "link": "u"},
    ]
    assert av_somurie.parse_categories(rows).top == {51: C.CROSSDRESS_ANY, 490: C.NEWHALF}


def test_parse_post_from_real_posts(som_posts: list[dict[str, Any]]) -> None:
    # 实站 4 篇: 853 / 232 是演员分类, 51 是顶层「女装・男の娘」
    works = [w for row in som_posts for w in av_somurie.parse_post(row, {853, 232}, {51: C.CROSSDRESS_ANY})]
    by_ref = {w.ref: w for w in works}
    assert set(by_ref) == {"63346", "63334"}  # 只有顶层分类、没有演员分类的文章不记
    assert {w.number_key for w in works if w.ref == "63346"} == {"pmgg:37"}
    assert {"bokd:321", "tanp:55"} <= {w.number_key for w in works if w.ref == "63334"}
    assert all(w.cast_size == 1 for w in works)


def test_parse_post_without_actor_category_records_nothing() -> None:
    row = {
        "id": 1,
        "categories": [99],
        "title": {"rendered": "x"},
        "content": {"rendered": "【PETS-073】"},
        "link": "u",
    }
    assert av_somurie.parse_post(row, {1}, {}) == []


def test_parse_post_title_words_and_top_category() -> None:
    row = {
        "id": 5,
        "categories": [1, 51],
        "title": {"rendered": "男の娘 デビュー"},
        "content": {"rendered": "【PETS-073】 【REAL-923】"},
        "link": "https://x/5",
    }
    works = av_somurie.parse_post(row, {1}, {51: C.CROSSDRESS_ANY})
    assert [w.number_key for w in works] == ["pets:73", "real:923"]
    assert all(w.words == (C.OTOKONOKO,) and w.cats == (C.CROSSDRESS_ANY,) and w.cast_size == 1 for w in works)


def test_nhpedia_actor_page_definition_sentence(nanami_page: str) -> None:
    page = nhpedia.parse_actor_page(nanami_page, "那々未／松嶋 ナナミ／レイ", nhpedia.page_url("那々未"))
    assert page.actor is not None
    assert page.actor.categories == (C.NEWHALF,)
    assert page.actor.bases[0].text.endswith("日本のニューハーフのAV女優。")
    assert page.actor.bases[0].source == "nhpedia"
    assert {"那々未", "松嶋 ナナミ", "レイ"} <= set(page.actor.names)
    assert page.actor.profile["竿・玉"].startswith("あり")
    assert len(page.works) == 34
    assert all(w.number_key and w.actor_key == page.actor.key for w in page.works)


@pytest.mark.parametrize(
    ("sentence", "expected"),
    [
        ("A（あ）は、日本の男の娘のAV女優。", C.OTOKONOKO),
        ("A（あ）は、日本の女装子のAV女優。", C.CROSSDRESSER),
    ],
)
def test_nhpedia_definition_words_map_to_categories(sentence: str, expected: PerformerCategory) -> None:
    from amane.performer_flag.categories import nhpedia_categories

    assert [b.category for b in nhpedia_categories(sentence)] == [expected]


def test_nhpedia_index_lists_distinct_actor_pages(nhpedia_top: str) -> None:
    entries = nhpedia.parse_index(nhpedia_top)
    assert len(entries) > 500
    assert len({e.page for e in entries}) == len(entries)
    assert "トップページ" not in {e.page for e in entries}


def test_nhpedia_page_without_profile_or_category_word_is_not_an_actor() -> None:
    html = '<html><body><div class="user-area"><p>ただの記事です。</p></div></body></html>'
    assert nhpedia.parse_actor_page(html, "記事", nhpedia.page_url("記事")).actor is None


def test_nhpedia_works_only_come_from_the_works_section() -> None:
    """脚注 / 侧栏 / 广告里的 cid 链接不是她的作品."""
    html = (
        '<div class="user-area"><table class="profile"><tr><th>竿・玉</th><td>あり</td></tr></table>'
        "<p>A（あ）は、日本のニューハーフのAV女優。</p>"
        '<h3 id="content_1">略歴</h3><a href="https://www.dmm.co.jp/digital/videoa/-/detail/=/cid=pets00099/">x</a>'
        '<h3 id="content_4">作品</h3><h4>FANZA動画</h4>'
        '<a href="https://www.dmm.co.jp/digital/videoa/-/detail/=/cid=pets00073/">a</a>'
        '<h3 id="content_5">脚注</h3><a href="https://www.dmm.co.jp/digital/videoa/-/detail/=/cid=bokd00185/">b</a>'
        "</div>"
    )
    page = nhpedia.parse_actor_page(html, "A", nhpedia.page_url("A"))
    assert [w.number_key for w in page.works] == ["pets:73"]


def test_otoko_no_ko_boy_word_is_not_mapped() -> None:
    from amane.performer_flag.categories import words_in

    assert words_in("男の子と先生") == []

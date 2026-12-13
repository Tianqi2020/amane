"""演员重复核对的判定 (台账 Q185): 站点组一票、矛盾、gfriends、生日、合集页、传递闭包."""

from __future__ import annotations

import pytest

from amane.aggregate.actor_dup import (
    ActorDupInput,
    DupGroup,
    Verdict,
    is_group_name,
    judge_actor_duplicates,
    normalize_provider_ids,
)

MINNANO = {"minnano": "https://www.minnano-av.com/actress100.html"}


def _a(i: int, name: str = "", *, films: int = 1, **kw: object) -> ActorDupInput:
    return ActorDupInput(id=i, name=name or f"名{i}", films=frozenset(range(i * 100, i * 100 + films)), **kw)  # type: ignore[arg-type]


def _only(groups: list[DupGroup]) -> DupGroup:
    assert len(groups) == 1, groups
    return groups[0]


def test_two_independent_groups_without_conflict_is_strong() -> None:
    a = _a(1, provider_ids={**MINNANO, "avbase": "9"})
    b = _a(2, provider_ids={**MINNANO, "avbase": "9", "wikidata": "Q1"})
    group = _only(judge_actor_duplicates([a, b]))
    assert group.verdict is Verdict.STRONG
    assert group.agree_groups == ["minnano", "wikipedia"]


def test_minnano_url_and_id_forms_compare_equal() -> None:
    assert normalize_provider_ids({"minnano": "https://www.minnano-av.com/actress768066.html"}) == {"minnano": "768066"}
    assert normalize_provider_ids({"minnano": "768066", "twitter": "@Foo"}) == {"minnano": "768066", "twitter": "foo"}


def test_same_site_group_counts_as_one_vote() -> None:
    """avbase 与 wikidata / fanza / imdb 同属 wikipedia 组: 多个键一致也只算一票."""
    ids = {"avbase": "9", "wikidata": "Q1", "fanza": "5", "imdb": "nm1", "tmdb": "7"}
    group = _only(judge_actor_duplicates([_a(1, provider_ids=ids), _a(2, provider_ids=dict(ids))]))
    assert group.verdict is Verdict.WEAK
    assert "只有 1 个独立站点组一致" in group.weak_reasons[0]


def test_same_site_id_conflict_downgrades_to_weak() -> None:
    """756/760 型: 两个组一致, 但同一个站 (wikidata) 的 id 不同."""
    base = {**MINNANO, "avbase": "859"}
    group = _only(
        judge_actor_duplicates(
            [_a(1, provider_ids={**base, "wikidata": "Q1"}), _a(2, provider_ids={**base, "wikidata": "Q2"})]
        )
    )
    assert group.verdict is Verdict.WEAK
    assert any("wikidata 不同" in r for r in group.weak_reasons)


def test_gfriends_image_match_is_not_evidence() -> None:
    url = {"gfriends": "https://github.com/gfriends/gfriends/blob/master/Content/2-X/%E6%9C%89%E6%9C%AC.jpg"}
    group = _only(judge_actor_duplicates([_a(1, source_urls=url), _a(2, source_urls=dict(url))]))
    assert group.verdict is Verdict.WEAK and "只有头像文件一致" in group.weak_reasons
    # gfriends 键在 provider_ids 里也不进比较
    assert normalize_provider_ids({"gfriends": "名"}) == {}
    # gfriends + 一个独立组一致 仍然不够
    one = _only(
        judge_actor_duplicates(
            [_a(1, provider_ids=MINNANO, source_urls=url), _a(2, provider_ids=MINNANO, source_urls=dict(url))]
        )
    )
    assert one.verdict is Verdict.WEAK


def test_birthday_conflict_downgrades_but_missing_or_prefix_does_not() -> None:
    ids = {**MINNANO, "avbase": "9"}
    differ = _only(
        judge_actor_duplicates(
            [_a(1, provider_ids=ids, birthday="1990-01-01"), _a(2, provider_ids=ids, birthday="1991-01-01")]
        )
    )
    assert differ.verdict is Verdict.WEAK and any("生日不同" in r for r in differ.weak_reasons)
    for other in (None, "1990", "1990-01-01"):
        ok = _only(
            judge_actor_duplicates(
                [_a(1, provider_ids=ids, birthday="1990-01-01"), _a(2, provider_ids=ids, birthday=other)]
            )
        )
        assert ok.verdict is Verdict.STRONG


def test_id_shared_by_three_entities_is_collective_and_not_counted() -> None:
    shared = {"minnano": "https://www.minnano-av.com/actress7.html"}
    groups = judge_actor_duplicates(
        [
            _a(1, provider_ids={**shared, "avbase": "1"}),
            _a(2, provider_ids={**shared, "avbase": "1"}),
            _a(3, provider_ids=dict(shared)),
        ]
    )
    assert all(g.verdict is Verdict.WEAK for g in groups)
    # 1/2 的 avbase 一致但 minnano 是合集 -> 只剩一个组
    pair = next(g for g in groups if set(g.members) == {1, 2})
    assert any("共用" in e for e in pair.evidence) and "共用 id 疑似合集页" in pair.weak_reasons


def test_group_page_name_marks_id_collective() -> None:
    assert is_group_name("A & B") and is_group_name("甲×乙") and is_group_name("甲／乙")
    assert not is_group_name("ティナ・ケイ") and not is_group_name("甲乙")
    ids = {**MINNANO, "avbase": "9"}
    groups = judge_actor_duplicates(
        [
            _a(1, provider_ids=ids, page_names={"minnano": "甲 & 乙"}),
            _a(2, provider_ids=ids, page_names={"minnano": "甲 & 乙"}),
        ]
    )
    assert _only(groups).verdict is Verdict.WEAK


def test_primary_is_most_films_then_smallest_id() -> None:
    ids = {**MINNANO, "avbase": "9"}
    big = _only(judge_actor_duplicates([_a(5, provider_ids=ids, films=1), _a(9, provider_ids=ids, films=3)]))
    assert big.primary == 9 and big.members == [9, 5] and big.sources == [5]
    tie = _only(judge_actor_duplicates([_a(5, provider_ids=ids, films=2), _a(9, provider_ids=ids, films=2)]))
    assert tie.primary == 5


def test_transitive_strong_pairs_form_one_group() -> None:
    """1-2 靠 minnano + avbase, 2-3 靠 javdb + wikidata; 1 与 3 之间没有证据也没有矛盾: 合成一组, 主实体取影片最多的."""
    a = _a(1, provider_ids={**MINNANO, "avbase": "9"}, films=1)
    b = _a(2, provider_ids={**MINNANO, "avbase": "9", "javdb": "j", "wikidata": "Q1"}, films=3)
    c = _a(3, provider_ids={"javdb": "j", "wikidata": "Q1"}, films=2)
    group = _only(judge_actor_duplicates([a, b, c]))
    assert group.verdict is Verdict.STRONG
    assert group.members == [2, 1, 3] and group.primary == 2


def test_cluster_with_inner_conflict_is_not_merged() -> None:
    """1-2 强 (minnano + avbase)、2-3 强 (javdb + wikidata), 但 1 与 3 的 twitter 不同: 整组不合并, 都转待审."""
    a = _a(1, provider_ids={**MINNANO, "avbase": "9", "twitter": "t1"})
    b = _a(2, provider_ids={**MINNANO, "avbase": "9", "javdb": "j", "wikidata": "Q1"})
    c = _a(3, provider_ids={"javdb": "j", "wikidata": "Q1", "twitter": "t3"})
    groups = judge_actor_duplicates([a, b, c])
    assert groups and all(g.verdict is Verdict.WEAK for g in groups)
    assert any("组内另有成员矛盾" in r for g in groups for r in g.weak_reasons)


def test_alias_cross_reference_alone_is_weak() -> None:
    a = _a(1, "角名つむぎ", provider_ids={"avbase": "1"})
    b = _a(2, "乙葉つむぎ", aliases=("角名つむぎ",), provider_ids={"avbase": "2"})
    group = _only(judge_actor_duplicates([a, b]))
    assert group.verdict is Verdict.WEAK
    assert any("avbase 不同" in r for r in group.weak_reasons)


def test_no_candidates_no_groups() -> None:
    assert judge_actor_duplicates([_a(1, provider_ids={"avbase": "1"}), _a(2, provider_ids={"avbase": "2"})]) == []


@pytest.mark.parametrize("films", [0, 2])
def test_shared_films_are_noted_not_blocking(films: int) -> None:
    ids = {**MINNANO, "avbase": "9"}
    a = ActorDupInput(id=1, name="甲", provider_ids=ids, films=frozenset(range(films)))
    b = ActorDupInput(id=2, name="乙", provider_ids=ids, films=frozenset(range(films)))
    group = _only(judge_actor_duplicates([a, b]))
    assert group.verdict is Verdict.STRONG
    assert any("同时挂着两边" in e for e in group.evidence) == bool(films)

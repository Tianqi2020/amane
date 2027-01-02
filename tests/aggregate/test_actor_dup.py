"""演员重复核对的判定 (台账 Q185): 站点组一票、矛盾、gfriends、生日、合集页、传递闭包."""

from __future__ import annotations

from dataclasses import replace
from random import Random
from typing import TYPE_CHECKING

import pytest

from amane.aggregate.actor_dup import (
    NO_CROSS_CREDIT_REASON,
    ActorDupInput,
    DupGroup,
    FilmCredits,
    Verdict,
    WeakKind,
    birthday_conflict,
    is_group_name,
    judge_actor_duplicates,
    nfo_only_cast,
    normalize_id,
    normalize_provider_ids,
    one_char_candidates,
)
from amane.utils.name_key import has_han_or_kana, match_key

if TYPE_CHECKING:
    from amane.db.repository import Repository

MINNANO = {"minnano": "https://www.minnano-av.com/actress100.html"}

_SITE_OF = {
    "minnano": "minnano",
    "javdb": "javdb",
    "theporndb": "theporndb",
    "avbase": "avbase",
    "wikidata": "wikipedia",
    "imdb": "wikipedia",
    "tmdb": "wikipedia",
    "twitter": "wikipedia",
    "instagram": "wikipedia",
    "fanza": "wikipedia",
    "dmm": "dmm",
}


def _a(
    i: int,
    name: str = "",
    *,
    films: int = 1,
    ids: dict[str, str] | None = None,
    site_ids: dict[str, dict[str, str]] | None = None,
    named: bool = True,
    **kw: object,
) -> ActorDupInput:
    """``ids``: 扁平的 provider_ids, 按键归到给出它的站; ``site_ids`` 直接指定站点 -> ids. 默认各站页面主名就是实体展示名 (``named=False`` 则页面上没有)."""
    name = name or f"测试演员{i}"
    sites: dict[str, dict[str, str]] = {}
    for key, value in (ids or {}).items():
        sites.setdefault(_SITE_OF[key], {})[key] = value
    for site, mapping in (site_ids or {}).items():
        sites.setdefault(site, {}).update(mapping)
    page = dict.fromkeys(sites, name) if named else {}
    kw.setdefault("page_names", page)
    return ActorDupInput(
        id=i,
        name=name,
        films=frozenset(range(i * 100, i * 100 + films)),
        site_ids=sites,
        **kw,  # type: ignore[arg-type]
    )


def _only(groups: list[DupGroup]) -> DupGroup:
    assert len(groups) == 1, groups
    return groups[0]


def _edit_distance(a: str, b: str) -> int:
    row = list(range(len(b) + 1))
    for i, x in enumerate(a, 1):
        prev, row[0] = row[0], i
        for j, y in enumerate(b, 1):
            prev, row[j] = row[j], min(row[j] + 1, row[j - 1] + 1, prev + (x != y))
    return row[-1]


def _naive_one_char(actors: list[ActorDupInput]) -> dict[tuple[int, int], str]:
    """对照用的两两比较版本."""
    named = [(a, k) for a in actors if len(k := match_key(a.name)) >= 4 and has_han_or_kana(a.name)]
    out: dict[tuple[int, int], str] = {}
    for n, (x, kx) in enumerate(named):
        for y, ky in named[n + 1 :]:
            if x.id == y.id or abs(len(kx) - len(ky)) > 1 or _edit_distance(kx, ky) != 1:
                continue
            why: list[str] = []
            shared = x.body.keys() & y.body.keys()
            if (
                x.birthday
                and x.birthday == y.birthday
                and len(shared) >= 3
                and all(x.body[k] == y.body[k] for k in shared)
            ):
                why.append(f"生日与身材相同 ({x.birthday})")
            dmm_x, dmm_y = x.site_ids.get("dmm", {}).get("dmm"), y.site_ids.get("dmm", {}).get("dmm")
            if dmm_x and dmm_x == dmm_y:
                why.append("DMM 女优编号相同")
            if x.films & y.films:
                why.append("有作品重合")
            if why:
                out[(min(x.id, y.id), max(x.id, y.id))] = "、".join(why)
    return out


def _random_actors(seed: int, count: int) -> list[ActorDupInput]:
    """小字表里造名字, 有意造出相同、换一个字、增一个字、删一个字的."""
    rng = Random(seed)
    letters = "山田花子美咲あいアリ"
    names: list[str] = []
    for _ in range(count):
        if names and rng.random() < 0.6:
            name = rng.choice(names)
            pos = rng.randrange(len(name))
            op = rng.choice(("same", "swap", "add", "drop"))
            if op == "swap":
                name = name[:pos] + rng.choice(letters) + name[pos + 1 :]
            elif op == "add" and len(name) < 7:
                name = name[:pos] + rng.choice(letters) + name[pos:]
            elif op == "drop" and len(name) > 3:
                name = name[:pos] + name[pos + 1 :]
        else:
            name = "".join(rng.choices(letters, k=rng.randint(3, 7)))
        names.append(name)
    body = {"height": 160, "bust": 88, "waist": 58, "hip": 90}
    ids = rng.sample(range(1, count * 3), count)  # id 次序与列表次序不一致
    return [
        ActorDupInput(
            id=i,
            name=name,
            birthday=rng.choice((None, "1998-01-02", "1999-03-04")),
            body=rng.choice(({}, body, {**body, "bust": 90})),
            site_ids={"dmm": {"dmm": str(rng.randint(1, 4))}} if rng.random() < 0.3 else {},
            films=frozenset(rng.sample(range(40), rng.randint(0, 3))),
        )
        for i, name in zip(ids, names, strict=True)
    ]


def test_one_char_candidates_match_pairwise_comparison() -> None:
    actors = _random_actors(20261226, 500)
    got = one_char_candidates(actors)
    assert got == _naive_one_char(actors)
    assert got
    reasons = "".join(got.values())
    assert all(word in reasons for word in ("生日与身材相同", "DMM 女优编号相同", "有作品重合"))
    by_id = {a.id: match_key(a.name) for a in actors}
    assert {abs(len(by_id[a]) - len(by_id[b])) for a, b in got} == {0, 1}


@pytest.mark.parametrize(
    ("first", "second", "found"),
    [
        ("架空ひまり", "架空ひかり", True),  # 换一个字
        ("架空ひまり", "架空ひまりん", True),  # 增一个字
        ("架空ひまり", "架空ひまり", False),  # 键相同不算
        ("架空花", "架空音", False),  # 短于 4 个字不算
        ("架空花子", "架空花", False),  # 较短的一边不到 4 个字
    ],
)
def test_one_char_candidates_cases(first: str, second: str, found: bool) -> None:
    actors = [
        ActorDupInput(id=2, name=first, films=frozenset({1})),
        ActorDupInput(id=1, name=second, films=frozenset({1})),
    ]
    assert one_char_candidates(actors) == ({(1, 2): "有作品重合"} if found else {})


def test_two_independent_groups_without_conflict_is_strong() -> None:
    a = _a(1, ids={**MINNANO, "avbase": "9"})
    b = _a(2, ids={**MINNANO, "avbase": "9", "wikidata": "Q1"})
    group = _only(judge_actor_duplicates([a, b]))
    assert group.verdict is Verdict.STRONG
    assert group.agree_groups == ["avbase", "minnano"]  # avbase 单独成一组


def test_minnano_url_and_id_forms_compare_equal() -> None:
    assert normalize_provider_ids({"minnano": "https://www.minnano-av.com/actress768066.html"}) == {"minnano": "768066"}
    assert normalize_provider_ids({"minnano": "768066", "twitter": "@Foo"}) == {"minnano": "768066", "twitter": "foo"}


def test_urls_and_bare_ids_are_normalized_before_comparing() -> None:
    assert normalize_id("twitter", "https://twitter.com/Foo?lang=en") == normalize_id("twitter", "foo") == "foo"
    assert normalize_id("twitter", "x.com/@Foo/") == "foo"
    assert normalize_id("instagram", "https://www.instagram.com/foo/") == "foo"
    assert normalize_id("wikidata", "https://www.wikidata.org/wiki/Q123") == normalize_id("wikidata", "q123") == "q123"
    assert normalize_id("imdb", "https://www.imdb.com/name/nm0001/") == normalize_id("imdb", "NM0001") == "nm0001"
    assert normalize_id("tmdb", "https://www.themoviedb.org/person/55-foo") == normalize_id("tmdb", "55") == "55"
    assert normalize_id("javdb", "https://javdb.com/actors/AbC") == "AbC"
    assert normalize_id("minnano", "https://www.minnano-av.com/actress9.html") == "9"
    assert normalize_id("gfriends", "x") is None and normalize_id("javdb", "  ") is None
    # 归一后一致: 一边写网址、一边写裸 id
    a = _a(1, ids={**MINNANO, "twitter": "https://twitter.com/Foo"})
    b = _a(2, ids={**MINNANO, "twitter": "foo"})
    assert _only(judge_actor_duplicates([a, b])).verdict is Verdict.STRONG


def test_javdb_id_is_case_sensitive() -> None:
    """javdb 的 id 区分大小写: AbC 与 abc 是两个人, 算矛盾, 不能 casefold 成一致."""
    differ = _only(
        judge_actor_duplicates([_a(1, ids={**MINNANO, "javdb": "AbC"}), _a(2, ids={**MINNANO, "javdb": "abc"})])
    )
    assert differ.verdict is Verdict.WEAK and any("javdb 不同" in r for r in differ.weak_reasons)
    same = _only(
        judge_actor_duplicates([_a(1, ids={**MINNANO, "javdb": "AbC"}), _a(2, ids={**MINNANO, "javdb": "AbC"})])
    )
    assert same.verdict is Verdict.STRONG


def test_theporndb_alone_cannot_make_strong_evidence() -> None:
    """theporndb 把 iafd / twitter / wikidata / imdb 等链接写进 provider_ids, 这些是它一个站给的, 只算 theporndb 一票."""
    page = {
        "theporndb": "u1",
        "iafd": "https://www.iafd.com/person.rme/perfid=x",
        "freeones": "https://www.freeones.com/x",
        "twitter": "https://twitter.com/foo",
        "instagram": "https://www.instagram.com/foo",
        "imdb": "https://www.imdb.com/name/nm0001",
        "wikidata": "https://www.wikidata.org/wiki/Q1",
        "fanza": "https://x/1",
        "homepage": "https://foo.example",
    }
    group = _only(
        judge_actor_duplicates(
            [
                _a(1, site_ids={"theporndb": page}, page_names={"theporndb": "测试演员1", "wikipedia": "测试演员1"}),
                _a(
                    2,
                    site_ids={"theporndb": dict(page)},
                    page_names={"theporndb": "测试演员2", "wikipedia": "测试演员2"},
                ),
            ]
        )
    )
    assert group.verdict is Verdict.WEAK and group.agree_groups == ["theporndb"]
    assert "只有 1 个独立站点组一致" in group.weak_reasons[0]
    # 站点分组按爬虫站, 不按键名: 同样的键由 wikipedia 站给出才算 wikipedia 的票
    wiki = {"wikidata": "Q1", "twitter": "foo"}
    both = _only(
        judge_actor_duplicates(
            [
                _a(1, site_ids={"theporndb": page, "wikipedia": wiki}),
                _a(2, site_ids={"theporndb": dict(page), "wikipedia": dict(wiki)}),
            ]
        )
    )
    assert both.verdict is Verdict.STRONG and both.agree_groups == ["theporndb", "wikipedia"]


def test_avbase_plus_wikipedia_is_not_enough_without_an_anchor() -> None:
    ids = {"avbase": "9", "wikidata": "Q1"}
    group = _only(judge_actor_duplicates([_a(1, ids=ids), _a(2, ids=dict(ids))]))
    assert group.verdict is Verdict.WEAK and group.agree_groups == ["avbase", "wikipedia"]
    assert any("minnano" in r and "javdb" in r for r in group.weak_reasons)
    # 加上任一锚点 (这里是 javdb) 才够
    anchored = {**ids, "javdb": "j"}
    assert _only(judge_actor_duplicates([_a(1, ids=anchored), _a(2, ids=dict(anchored))])).verdict is Verdict.STRONG


def test_unknown_keys_do_not_vote_and_do_not_conflict() -> None:
    a = _a(1, site_ids={"minnano": {"minnano": "9", "homepage": "a"}, "avbase": {"avbase": "1", "iafd": "x"}})
    b = _a(2, site_ids={"minnano": {"minnano": "9", "homepage": "b"}, "avbase": {"avbase": "1", "iafd": "y"}})
    assert _only(judge_actor_duplicates([a, b])).verdict is Verdict.STRONG


def test_vote_needs_the_entity_own_name_on_the_site_page() -> None:
    """id 是按名字或别名搜出来的: 页面主名和别名里都没有这个实体的展示名, 这一票不算."""
    ids = {**MINNANO, "avbase": "9"}
    a = _a(1, ids=ids)
    b = _a(2, ids=ids, page_names={"minnano": "别人", "avbase": "测试演员2"})
    group = _only(judge_actor_duplicates([a, b]))
    assert group.verdict is Verdict.WEAK and group.agree_groups == ["avbase"]
    assert any("minnano 页面上没有这个展示名" in e for e in group.evidence)
    # 页面别名里有就算 (比对键比较: 全半角、空格不算差异)
    c = _a(
        2, ids=ids, page_names={"minnano": "别人", "avbase": "测试演员2"}, page_aliases={"minnano": ("测试 演员２",)}
    )
    assert _only(judge_actor_duplicates([a, c])).verdict is Verdict.STRONG
    # 完全没有页面信息 (没有快照): 没有一票, 连候选都不出
    d = _a(2, ids=ids, named=False)
    assert judge_actor_duplicates([a, d]) == []


def test_failed_identity_check_site_does_not_vote() -> None:
    ids = {**MINNANO, "avbase": "9"}
    a = _a(1, ids=ids, identity_failed_sites=frozenset({"minnano"}))
    group = _only(judge_actor_duplicates([a, _a(2, ids=ids)]))
    assert group.verdict is Verdict.WEAK and group.agree_groups == ["avbase"]


@pytest.mark.parametrize("name", ["miru", "Nia", "AB", "あい"])
def test_short_or_latin_names_need_common_films(name: str) -> None:
    """展示名比对键少于 3 个字符、或不含汉字假名的: 同名的人多, 必须有共同作品佐证."""
    ids = {**MINNANO, "avbase": "9"}
    a, b = _a(1, name, ids=ids), _a(2, name + "x", ids=ids, page_names={"minnano": name + "x", "avbase": name + "x"})
    # 名字不同的另一个: 也含短名
    alone = _only(judge_actor_duplicates([a, b]))
    assert alone.verdict is Verdict.WEAK and any("同名的人多" in r for r in alone.weak_reasons)
    shared = replace(b, films=a.films | b.films)
    assert _only(judge_actor_duplicates([a, shared])).verdict is Verdict.STRONG


def test_same_site_group_counts_as_one_vote() -> None:
    """wikipedia 站给的 wikidata / fanza / imdb / tmdb: 多个键一致也只算一票 (fanza 一致要锚点站也一致才算 DMM 编号, 单独的 wikipedia 仍是一票)."""
    ids = {"wikidata": "Q1", "fanza": "5", "imdb": "nm1", "tmdb": "7"}
    group = _only(judge_actor_duplicates([_a(1, ids=ids), _a(2, ids=dict(ids))]))
    assert group.verdict is Verdict.WEAK
    assert "只有 1 个独立站点组一致" in group.weak_reasons[0]


def test_same_site_id_conflict_downgrades_to_weak() -> None:
    """756/760 型: 两个组一致, 但同一个站 (wikidata) 的 id 不同."""
    base = {**MINNANO, "avbase": "859"}
    group = _only(
        judge_actor_duplicates([_a(1, ids={**base, "wikidata": "Q1"}), _a(2, ids={**base, "wikidata": "Q2"})])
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
        judge_actor_duplicates([_a(1, ids=MINNANO, source_urls=url), _a(2, ids=MINNANO, source_urls=dict(url))])
    )
    assert one.verdict is Verdict.WEAK


def test_birthday_conflict_downgrades_but_missing_or_prefix_does_not() -> None:
    ids = {**MINNANO, "avbase": "9"}
    differ = _only(
        judge_actor_duplicates([_a(1, ids=ids, birthday="1990-01-01"), _a(2, ids=ids, birthday="1991-01-01")])
    )
    assert differ.verdict is Verdict.WEAK and any("生日不同" in r for r in differ.weak_reasons)
    for other in (None, "1990", "1990-01-01"):
        ok = _only(judge_actor_duplicates([_a(1, ids=ids, birthday="1990-01-01"), _a(2, ids=ids, birthday=other)]))
        assert ok.verdict is Verdict.STRONG


@pytest.mark.parametrize(
    ("a", "b", "conflict"),
    [
        ("1993-00-00", "1993-05-12", False),
        ("1993-11-00", "1993-11-30", False),
        ("1993-11-00", "1993-12-01", True),
        ("1992-00-00", "1993-05-12", True),
        ("1993-00-00", "1993-11-00", False),
        ("1993-05-12", "1993-00-00", False),
    ],
)
def test_birthday_conflict_ignores_zero_segments(a: str, b: str, conflict: bool) -> None:
    assert birthday_conflict(a, b) is conflict


def test_id_shared_by_three_entities_is_collective_and_not_counted() -> None:
    shared = {"minnano": "https://www.minnano-av.com/actress7.html"}
    groups = judge_actor_duplicates(
        [
            _a(1, ids={**shared, "avbase": "1"}),
            _a(2, ids={**shared, "avbase": "1"}),
            _a(3, ids=dict(shared)),
        ]
    )
    assert all(g.verdict is Verdict.WEAK for g in groups)
    # 1/2 的 avbase 一致但 minnano 是合集 -> 只剩一个组
    pair = next(g for g in groups if set(g.members) == {1, 2})
    assert any("共用" in e for e in pair.evidence) and any("共用 id" in r for r in pair.weak_reasons)


def test_group_page_name_marks_id_collective() -> None:
    assert is_group_name("A & B") and is_group_name("甲×乙") and is_group_name("甲／乙")
    assert not is_group_name("ティナ・ケイ") and not is_group_name("甲乙")
    ids = {**MINNANO, "avbase": "9"}
    groups = judge_actor_duplicates(
        [
            _a(
                1,
                ids=ids,
                page_names={"minnano": "甲 & 乙", "avbase": "测试演员1"},
                page_aliases={"minnano": ("测试演员1",)},
            ),
            _a(
                2,
                ids=ids,
                page_names={"minnano": "甲 & 乙", "avbase": "测试演员2"},
                page_aliases={"minnano": ("测试演员2",)},
            ),
        ]
    )
    assert _only(groups).verdict is Verdict.WEAK


def test_primary_is_most_films_then_smallest_id() -> None:
    ids = {**MINNANO, "avbase": "9"}
    big = _only(judge_actor_duplicates([_a(5, ids=ids, films=1), _a(9, ids=ids, films=3)]))
    assert big.primary == 9 and big.members == [9, 5] and big.sources == [5]
    tie = _only(judge_actor_duplicates([_a(5, ids=ids, films=2), _a(9, ids=ids, films=2)]))
    assert tie.primary == 5


def test_transitive_strong_pairs_form_one_group() -> None:
    """1-2 靠 minnano + avbase, 2-3 靠 javdb + wikidata; 1 与 3 之间没有证据也没有矛盾: 合成一组, 主实体取影片最多的."""
    a = _a(1, ids={**MINNANO, "avbase": "9"}, films=1)
    b = _a(2, ids={**MINNANO, "avbase": "9", "javdb": "j", "wikidata": "Q1"}, films=3)
    c = _a(3, ids={"javdb": "j", "wikidata": "Q1"}, films=2)
    group = _only(judge_actor_duplicates([a, b, c]))
    assert group.verdict is Verdict.STRONG
    assert group.members == [2, 1, 3] and group.primary == 2


def test_cluster_with_inner_conflict_is_not_merged() -> None:
    """1-2 强 (minnano + avbase)、2-3 强 (javdb + wikidata), 但 1 与 3 的 twitter 不同: 整组不合并, 都转待审."""
    a = _a(1, ids={**MINNANO, "avbase": "9", "twitter": "t1"})
    b = _a(2, ids={**MINNANO, "avbase": "9", "javdb": "j", "wikidata": "Q1"})
    c = _a(3, ids={"javdb": "j", "wikidata": "Q1", "twitter": "t3"})
    groups = judge_actor_duplicates([a, b, c])
    assert groups and all(g.verdict is Verdict.WEAK for g in groups)
    assert any("组内另有成员矛盾" in r for g in groups for r in g.weak_reasons)


def test_alias_cross_reference_alone_is_weak() -> None:
    a = _a(1, "角名つむぎ", ids={"avbase": "1"})
    b = _a(2, "乙葉つむぎ", aliases=("角名つむぎ",), ids={"avbase": "2"})
    group = _only(judge_actor_duplicates([a, b]))
    assert group.verdict is Verdict.WEAK
    assert any("avbase 不同" in r for r in group.weak_reasons)


def test_no_candidates_no_groups() -> None:
    assert judge_actor_duplicates([_a(1, ids={"avbase": "1"}), _a(2, ids={"avbase": "2"})]) == []


@pytest.mark.parametrize("films", [0, 2])
def test_shared_films_are_noted_not_blocking(films: int) -> None:
    ids = {**MINNANO, "avbase": "9"}
    a = replace(_a(1, ids=ids), films=frozenset(range(films)))
    b = replace(_a(2, ids=ids), films=frozenset(range(films)))
    group = _only(judge_actor_duplicates([a, b]))
    assert group.verdict is Verdict.STRONG
    assert any("同时挂着两边" in e for e in group.evidence) == bool(films)


# ---- 交叉署名佐证 (台账 Q185): 站 id 判强的组, 还要有影片站把一方的片署成另一方的名字 ----

STRONG_IDS = {"minnano": "https://www.minnano-av.com/actress100.html", "avbase": "55"}


def _pair(films: int = 1) -> list[ActorDupInput]:
    """两个站 id 判强的实体 (甲: 影片 100; 乙: 影片 200)."""
    return [_a(1, "测试甲", ids=STRONG_IDS, films=films), _a(2, "测试乙", ids=STRONG_IDS, films=films)]


def _credits_from(by_film: dict[str, dict[str, tuple[str, ...]]], owners: dict[int, str] | None = None) -> FilmCredits:
    """``by_film``: ``{"f100": {"javdb": ("测试乙",)}}`` -> 影片 100 在 javdb 署成测试乙. 每部片另带一份旧 NFO 署着片主自己的名字 (锚: 证明这部片确实挂在这个实体名下)."""
    names = {1: "测试甲", 2: "测试乙", 3: "测试丙", **(owners or {})}
    sites = {int(k[1:]): {"local_nfo": (names[int(k[1:]) // 100],), **v} for k, v in by_film.items()}
    return FilmCredits(numbers={f: f"NUM-{f}" for f in sites}, sites=sites)


def _credits(*, owners: dict[int, str] | None = None, **by_film: dict[str, tuple[str, ...]]) -> FilmCredits:
    return _credits_from(by_film, owners)


def _sole(groups: list[DupGroup]) -> DupGroup:
    [group] = groups
    return group


def test_strong_with_cross_credit_stays_strong_and_lists_it() -> None:
    group = _sole(judge_actor_duplicates(_pair(), _credits(f100={"javdb": ("测试乙",)})))
    assert group.verdict is Verdict.STRONG and not group.weak_reasons
    assert any("交叉署名: NUM-100 javdb=测试乙" in line for line in group.evidence)


def test_cross_credit_works_in_both_directions_and_by_alias() -> None:
    inputs = [_a(1, "测试甲", ids=STRONG_IDS), _a(2, "测试乙", ids=STRONG_IDS, aliases=("乙旧名",))]
    group = _sole(judge_actor_duplicates(inputs, _credits(f200={"javlibrary": ("测试甲",)})))
    assert group.verdict is Verdict.STRONG
    group = _sole(judge_actor_duplicates(inputs, _credits(f100={"dmm": ("乙旧名",)})))
    assert group.verdict is Verdict.STRONG


def test_strong_without_cross_credit_is_demoted_to_weak() -> None:
    group = _sole(judge_actor_duplicates(_pair(), _credits(f100={"javdb": ("测试甲",)})))  # 署的是自己, 不算
    assert group.verdict is Verdict.WEAK
    assert "没有交叉署名佐证" in group.weak_reasons
    assert _sole(judge_actor_duplicates(_pair(), FilmCredits())).verdict is Verdict.WEAK


def test_without_credits_argument_the_rule_is_off() -> None:
    assert _sole(judge_actor_duplicates(_pair())).verdict is Verdict.STRONG


@pytest.mark.parametrize("site", ["local_nfo", "avbase", "minnano_film", "minnano"])
def test_excluded_sites_do_not_count(site: str) -> None:
    group = _sole(judge_actor_duplicates(_pair(), _credits(f100={site: ("测试乙",)})))
    assert group.verdict is Verdict.WEAK and "没有交叉署名佐证" in group.weak_reasons


def test_language_variant_of_an_excluded_site_does_not_count_either() -> None:
    group = _sole(judge_actor_duplicates(_pair(), _credits(f100={"local_nfo:zh": ("测试乙",)})))
    assert group.verdict is Verdict.WEAK


def test_site_listing_both_actors_on_a_film_is_not_a_cross_credit() -> None:
    group = _sole(judge_actor_duplicates(_pair(), _credits(f100={"javdb": ("测试甲", "测试乙")})))
    assert group.verdict is Verdict.WEAK


def test_one_film_in_several_sites_counts_once_per_site() -> None:
    credits = _credits(f100={"javdb": ("测试乙",), "javbus": ("测试乙",)})
    group = _sole(judge_actor_duplicates(_pair(), credits))
    assert group.verdict is Verdict.STRONG
    lines = [line for line in group.evidence if "交叉署名:" in line]
    assert sorted(line.split(": ", 2)[2] for line in lines) == ["NUM-100 javbus=测试乙", "NUM-100 javdb=测试乙"]


def test_evidence_lists_only_the_first_few_and_the_total() -> None:
    inputs = _pair(films=6)
    credits = _credits_from({f"f{100 + n}": {"javdb": ("测试乙",)} for n in range(6)})
    group = _sole(judge_actor_duplicates(inputs, credits))
    assert sum("交叉署名:" in line for line in group.evidence) == 3
    assert any("交叉署名共 6 条" in line for line in group.evidence)


def test_weak_group_keeps_weak_but_lists_cross_credits() -> None:
    inputs = [
        _a(1, "测试甲", ids={"avbase": "55"}),
        _a(2, "测试乙", ids={"avbase": "55"}),
    ]
    group = _sole(judge_actor_duplicates(inputs, _credits(f100={"javdb": ("测试乙",)})))
    assert group.verdict is Verdict.WEAK
    assert "没有交叉署名佐证" not in group.weak_reasons  # 弱本来就不是因为这一条
    assert any("交叉署名: NUM-100 javdb=测试乙" in line for line in group.evidence)


def test_conflicting_pair_stays_weak_even_with_cross_credit() -> None:
    inputs = [
        _a(1, "测试甲", ids={**STRONG_IDS, "wikidata": "Q1"}),
        _a(2, "测试乙", ids={**STRONG_IDS, "wikidata": "Q2"}),
    ]
    group = _sole(judge_actor_duplicates(inputs, _credits(f100={"javdb": ("测试乙",)})))
    assert group.verdict is Verdict.WEAK and any("有矛盾" in r for r in group.weak_reasons)
    assert any("交叉署名:" in line for line in group.evidence)


def test_credits_never_turn_a_weak_pair_strong() -> None:
    inputs = [_a(1, "测试甲", ids=MINNANO), _a(2, "测试乙", ids=MINNANO)]  # 只有一个站点组
    group = _sole(judge_actor_duplicates(inputs, _credits(f100={"javdb": ("测试乙",)}, f200={"javdb": ("测试甲",)})))
    assert group.verdict is Verdict.WEAK


def test_three_member_group_needs_credit_on_the_linking_pairs() -> None:
    """甲乙、乙丙站 id 判强: 乙丙那一对没有佐证就不并进来, 甲乙仍成组."""
    ab = {"minnano": "https://www.minnano-av.com/actress300.html", "avbase": "300"}
    bc = {"javdb": "J300", "theporndb": "T300"}
    inputs = [_a(1, "测试甲", ids=ab), _a(2, "测试乙", ids={**ab, **bc}), _a(3, "测试丙", ids=bc)]
    groups = judge_actor_duplicates(inputs, _credits(f100={"javdb": ("测试乙",)}))
    strong = [g for g in groups if g.verdict is Verdict.STRONG]
    assert [sorted(g.members) for g in strong] == [[1, 2]]
    weak = [g for g in groups if g.verdict is Verdict.WEAK]
    assert [sorted(g.members) for g in weak] == [[2, 3]] and "没有交叉署名佐证" in weak[0].weak_reasons


def test_alias_lists_that_hold_each_others_formal_names_still_allow_a_credit() -> None:
    """合并前两边的别名表互相收着对方的正式名 (资料站互相写成别名): 署成对方的正式名仍算佐证, 署成自己的正式名不算."""
    inputs = [
        _a(1, "测试甲", ids=STRONG_IDS, aliases=("测试乙", "共用别名")),
        _a(2, "测试乙", ids=STRONG_IDS, aliases=("测试甲", "共用别名")),
    ]
    assert _sole(judge_actor_duplicates(inputs, _credits(f100={"javdb": ("测试乙",)}))).verdict is Verdict.STRONG
    assert _sole(judge_actor_duplicates(inputs, _credits(f100={"javdb": ("测试甲",)}))).verdict is Verdict.WEAK
    # 署成两边都有的别名: 分不出是谁, 不算
    assert _sole(judge_actor_duplicates(inputs, _credits(f100={"javdb": ("共用别名",)}))).verdict is Verdict.WEAK


def test_variant_glyph_names_count_as_different_names_for_credits() -> None:
    """北条 / 北條: ``match_key`` 把它们当同一个名字, 但站点把一方的片写成另一个字形, 正是认定同一人的表现."""
    inputs = [_a(1, "北条测试", ids=STRONG_IDS), _a(2, "北條测试", ids=STRONG_IDS)]
    credits = _credits(owners={1: "北条测试", 2: "北條测试"}, f100={"javdb": ("北條测试",)})
    assert _sole(judge_actor_duplicates(inputs, credits)).verdict is Verdict.STRONG


def test_three_member_group_with_javdb_agreeing_pair_uses_a_different_site_for_that_pair() -> None:
    """乙丙靠 javdb / theporndb 的 id 判强: 它们的 javdb 署名与自己的站 id 同源, 乙丙那一对要别的站 (javlibrary) 署名才算; 甲乙靠 minnano / avbase, javdb 仍可用."""
    ab = {"minnano": "https://www.minnano-av.com/actress300.html", "avbase": "300"}
    bc = {"javdb": "J300", "theporndb": "T300"}
    inputs = [_a(1, "测试甲", ids=ab), _a(2, "测试乙", ids={**ab, **bc}), _a(3, "测试丙", ids=bc)]
    only_javdb = judge_actor_duplicates(
        inputs, _credits(f100={"javdb": ("测试乙",)}, f200={"javdb": ("测试丙",)}, f300={"javdb": ("测试乙",)})
    )
    assert [sorted(g.members) for g in only_javdb if g.verdict is Verdict.STRONG] == [[1, 2]]
    both = judge_actor_duplicates(
        inputs,
        _credits(f100={"javdb": ("测试乙",)}, f200={"javlibrary": ("测试丙",)}, f300={"javlibrary": ("测试乙",)}),
    )
    assert [sorted(g.members) for g in both if g.verdict is Verdict.STRONG] == [[1, 2, 3]]


def test_site_whose_id_already_agreed_does_not_count_again() -> None:
    """站 id 一致的站点组里, 同一个站的影片署名是同一个判断, 不另算一票 (javdb)."""
    ids = {"javdb": "J1", "minnano": "https://www.minnano-av.com/actress100.html"}
    inputs = [_a(1, "测试甲", ids=ids), _a(2, "测试乙", ids=ids)]
    group = _sole(judge_actor_duplicates(inputs, _credits(f100={"javdb": ("测试乙",)})))
    assert group.verdict is Verdict.WEAK and NO_CROSS_CREDIT_REASON in group.weak_reasons
    assert _sole(judge_actor_duplicates(inputs, _credits(f100={"javbus": ("测试乙",)}))).verdict is Verdict.STRONG


def test_dmm_credit_does_not_count_when_wikipedia_agreed_on_fanza() -> None:
    """wikipedia 靠 fanza 一致: fanza 女优 id 就是 DMM 自己的记录, dmm / r18dev 的署名同源."""
    ids = {"minnano": "https://www.minnano-av.com/actress100.html"}
    wiki = {"wikipedia": {"fanza": "12345"}}
    inputs = [_a(1, "测试甲", ids=ids, site_ids=wiki), _a(2, "测试乙", ids=ids, site_ids=wiki)]
    for site in ("dmm", "r18dev:jp", "wayback_dmm"):
        group = _sole(judge_actor_duplicates(inputs, _credits(f100={site: ("测试乙",)})))
        # fanza 一致 (另有 minnano 一致) = DMM 编号一致: 强证据, 免交叉署名; dmm 系署名与它同源, 不算交叉署名
        assert group.verdict is Verdict.STRONG and group.waived, site
    assert _sole(judge_actor_duplicates(inputs, _credits(f100={"javbus": ("测试乙",)}))).verdict is Verdict.STRONG
    # 对照: wikipedia 靠 wikidata 一致时 dmm 署名照算
    wd = {"wikipedia": {"wikidata": "Q1"}}
    inputs = [_a(1, "测试甲", ids=ids, site_ids=wd), _a(2, "测试乙", ids=ids, site_ids=wd)]
    assert _sole(judge_actor_duplicates(inputs, _credits(f100={"dmm": ("测试乙",)}))).verdict is Verdict.STRONG


def test_alias_pollution_without_an_own_name_anchor_is_not_a_credit() -> None:
    """Q181 型: 甲 (アンナ) 的别名表里混进了乙的名字 (桃谷りり); 甲名下的片只在 javbus 署着桃谷りり, 没有任何来源署アンナ -> 不是佐证."""
    inputs = [
        _a(1, "アンナ", ids=STRONG_IDS, aliases=("桃谷りり",)),
        _a(2, "桃谷りり", ids=STRONG_IDS),
    ]
    credits = FilmCredits(numbers={100: "NUM-100"}, sites={100: {"javbus": ("桃谷りり",)}})
    group = _sole(judge_actor_duplicates(inputs, credits))
    assert group.verdict is Verdict.WEAK and NO_CROSS_CREDIT_REASON in group.weak_reasons
    # 对照: 有来源署着アンナ (旧 NFO 只证明挂接) 时, 即使别名单向收录, 署成对方的名字 -> 因为单向收录不去掉对方正式名, 仍不算 (署名里有「自己的」别名)
    anchored = FilmCredits(numbers={100: "NUM-100"}, sites={100: {"local_nfo": ("アンナ",), "javbus": ("桃谷りり",)}})
    assert _sole(judge_actor_duplicates(inputs, anchored)).verdict is Verdict.WEAK


def test_anchor_must_be_a_name_unique_to_the_owner() -> None:
    """两边共有的别名不能当锚; 片主独有的名字 (含正式名) 才行."""
    inputs = [
        _a(1, "测试甲", ids=STRONG_IDS, aliases=("共用别名",)),
        _a(2, "测试乙", ids=STRONG_IDS, aliases=("共用别名",)),
    ]
    shared = FilmCredits(numbers={100: "N"}, sites={100: {"local_nfo": ("共用别名",), "javbus": ("测试乙",)}})
    assert _sole(judge_actor_duplicates(inputs, shared)).verdict is Verdict.WEAK
    own = FilmCredits(numbers={100: "N"}, sites={100: {"local_nfo": ("测试甲",), "javbus": ("测试乙",)}})
    assert _sole(judge_actor_duplicates(inputs, own)).verdict is Verdict.STRONG


def test_one_way_alias_listing_keeps_the_other_formal_name_in_own_keys() -> None:
    """只单向收录别名 (甲的别名里有乙的名字, 乙的里没有甲): 署成乙的名字等于署了甲的别名, 不算站点认定是另一个人."""
    inputs = [
        _a(1, "测试甲", ids=STRONG_IDS, aliases=("测试乙",)),
        _a(2, "测试乙", ids=STRONG_IDS),
    ]
    assert _sole(judge_actor_duplicates(inputs, _credits(f100={"javbus": ("测试乙",)}))).verdict is Verdict.WEAK


def test_multi_person_listing_without_co_appearance_is_a_credit() -> None:
    """多人片: 站点名单里有乙、没有甲 (还有别的演员), 且没有任何来源同时列出两人 -> 算佐证."""
    credits = _credits(f100={"javdb": ("测试乙", "别的演员")})
    assert _sole(judge_actor_duplicates(_pair(), credits)).verdict is Verdict.STRONG


def test_film_where_any_source_lists_both_gives_no_credit() -> None:
    """有一个来源同时列了甲和乙 (可能是合演, 站点漏了甲): 整部片不产生交叉署名, 含旧 NFO 与同源排除的站."""
    for source in ("javbus", "local_nfo", "avbase"):
        credits = _credits(f100={"javdb": ("测试乙", "别的演员"), source: ("测试甲", "测试乙")})
        assert _sole(judge_actor_duplicates(_pair(), credits)).verdict is Verdict.WEAK, source


def test_alias_link_still_uses_match_key_for_middle_dots() -> None:
    """``_alias_link`` 比较键仍是 ``match_key`` (去中点等): 「あず・みんテ」对别名「あずみんテ」."""
    inputs = [
        _a(1, "あず・みんテ", ids=MINNANO | {"avbase": "1"}),
        _a(2, "测试乙", aliases=("あずみんテ",)),
    ]
    groups = judge_actor_duplicates(inputs)
    assert [g.verdict for g in groups] == [Verdict.WEAK] and "只有别名互相提到" in groups[0].weak_reasons


def test_same_key_names_do_not_strip_the_own_name() -> None:
    """两边的名字只差空格 / 全半角 (比对键相同) 且互相收录: 去掉对方正式名时不能把自己的名字也去掉."""
    inputs = [
        _a(1, "测试 甲", ids=STRONG_IDS, aliases=("测试甲",)),
        _a(2, "测试　甲", ids=STRONG_IDS, aliases=("测试 甲",)),
    ]
    credits = FilmCredits(numbers={100: "N"}, sites={100: {"local_nfo": ("测试甲",), "javbus": ("测试甲",)}})
    # 署名里仍是自己 (同键): 不算佐证
    assert _sole(judge_actor_duplicates(inputs, credits)).verdict is Verdict.WEAK


def test_other_sides_alias_holding_the_owners_name_is_not_a_co_appearance() -> None:
    """乙的别名表里收着甲的正式名 (旧名): 来源只列甲不算「同时列了两人」, 合演排除只看各自独有的名字."""
    inputs = [_a(1, "测试甲", ids=STRONG_IDS), _a(2, "测试乙", ids=STRONG_IDS, aliases=("测试甲",))]
    assert (
        _sole(judge_actor_duplicates(inputs, _credits(f100={"javdb": ("测试乙", "别的演员")}))).verdict
        is Verdict.STRONG
    )


def _capped(credits: FilmCredits, film: int, site: str = "javlibrary") -> FilmCredits:
    return FilmCredits(numbers=credits.numbers, sites=credits.sites, capped={film: frozenset({site})})


def test_capped_list_gives_no_credit_itself() -> None:
    credits = _credits(f100={"javlibrary": ("测试乙",)})
    assert _sole(judge_actor_duplicates(_pair(), credits)).verdict is Verdict.STRONG
    assert _sole(judge_actor_duplicates(_pair(), _capped(credits, 100))).verdict is Verdict.WEAK


def test_capped_list_still_takes_part_in_co_appearance() -> None:
    """另一个站署成乙算佐证, 但被截断的 javlibrary 名单里同时有甲和乙 -> 合演排除."""
    credits = _credits(f100={"javdb": ("测试乙",), "javlibrary": ("测试甲", "测试乙")})
    assert _sole(judge_actor_duplicates(_pair(), credits)).verdict is Verdict.WEAK
    assert _sole(judge_actor_duplicates(_pair(), _capped(credits, 100))).verdict is Verdict.WEAK


def test_capped_list_can_serve_as_the_anchor() -> None:
    credits = FilmCredits(
        numbers={100: "N"},
        sites={100: {"javlibrary": ("测试甲",), "javdb": ("测试乙",)}},
        capped={100: frozenset({"javlibrary"})},
    )
    assert _sole(judge_actor_duplicates(_pair(), credits)).verdict is Verdict.STRONG


def test_listing_owner_with_a_shared_alias_counts_as_co_appearance() -> None:
    """旧 NFO 署 (甲, 共用别名), javbus 只署乙: 共用别名可能就是乙, 当作合演, 不算佐证."""
    inputs = [
        _a(1, "测试甲", ids=STRONG_IDS, aliases=("共用别名",)),
        _a(2, "测试乙", ids=STRONG_IDS, aliases=("共用别名",)),
    ]
    credits = FilmCredits(numbers={100: "N"}, sites={100: {"local_nfo": ("测试甲", "共用别名"), "javbus": ("测试乙",)}})
    assert _sole(judge_actor_duplicates(inputs, credits)).verdict is Verdict.WEAK
    plain = FilmCredits(numbers={100: "N"}, sites={100: {"local_nfo": ("测试甲",), "javbus": ("测试乙",)}})
    assert _sole(judge_actor_duplicates(inputs, plain)).verdict is Verdict.STRONG


# --- 第六批续五: 免交叉署名 / 明确不是同一人 / 候选类别 ---


def test_no_comparable_films_waives_cross_credit() -> None:
    """一方在库里没有作品: 交叉署名无从佐证, 站 id 判强的照样强 (记 waived, 调用方再核性别与名单分列)."""
    group = _sole(
        judge_actor_duplicates(
            [_a(1, "测试甲", ids=STRONG_IDS), _a(2, "测试乙", ids=STRONG_IDS, films=0)], FilmCredits()
        )
    )
    assert group.verdict is Verdict.STRONG and group.waived
    assert any("免这一条" in line for line in group.evidence)


def test_waiver_does_not_apply_when_both_have_films() -> None:
    group = _sole(judge_actor_duplicates(_pair(), FilmCredits()))
    assert group.verdict is Verdict.WEAK and not group.waived
    assert "没有交叉署名佐证" in group.weak_reasons


def test_waiver_does_not_rescue_weak_id_evidence() -> None:
    """只有 1 个站点组一致 (或有矛盾) 的不因为没作品而变强."""
    one = [_a(1, "测试甲", ids=MINNANO), _a(2, "测试乙", ids=MINNANO, films=0)]
    assert _sole(judge_actor_duplicates(one, FilmCredits())).verdict is Verdict.WEAK
    conflict = [
        _a(1, "测试甲", ids={**STRONG_IDS, "wikidata": "Q1"}),
        _a(2, "测试乙", ids={**STRONG_IDS, "wikidata": "Q2"}, films=0),
    ]
    assert _sole(judge_actor_duplicates(conflict, FilmCredits())).verdict is Verdict.WEAK


_IMG = {"gfriends": "https://github.com/gfriends/gfriends/blob/master/Content/2-X/%E6%9C%89%E6%9C%AC.jpg"}
"""同一个头像文件: 让两个站点 id 全不同的实体成为候选 (没有别名互相提到)."""


def _different(**ids_b: str) -> tuple[ActorDupInput, ActorDupInput]:
    a = _a(1, "测试甲", ids={"minnano": "100", "javdb": "AAAA"}, source_urls=_IMG)
    b = _a(2, "测试乙", ids=ids_b, source_urls=dict(_IMG))
    return a, b


def test_two_site_groups_with_different_ids_and_no_agreement_means_different_people() -> None:
    a, b = _different(minnano="200", javdb="BBBB")
    group = _sole(judge_actor_duplicates([a, b]))
    assert group.verdict is Verdict.WEAK and group.weak_kind is WeakKind.DIFFERENT
    assert any("不是同一个人" in r for r in group.weak_reasons)


def test_one_group_different_or_mixed_agreement_stays_manual() -> None:
    a, b = _different(minnano="200")  # 只有 minnano 一组不同
    assert _sole(judge_actor_duplicates([a, b])).weak_kind is not WeakKind.DIFFERENT
    a, b = _different(minnano="100", javdb="BBBB")  # minnano 一致 + javdb 不同: id 一致与不同并存
    assert _sole(judge_actor_duplicates([a, b])).weak_kind is not WeakKind.DIFFERENT


def test_avbase_and_wikipedia_count_as_one_source_for_different_people() -> None:
    a = _a(1, "测试甲", ids={"avbase": "1", "wikidata": "Q1"}, aliases=("测试乙",))
    b = _a(2, "测试乙", ids={"avbase": "2", "wikidata": "Q2"})
    assert _sole(judge_actor_duplicates([a, b])).weak_kind is not WeakKind.DIFFERENT


def test_image_only_and_alias_only_are_classified() -> None:
    url = {"gfriends": "https://github.com/gfriends/gfriends/blob/master/Content/2-X/%E6%9C%89%E6%9C%AC.jpg"}
    image = _only(judge_actor_duplicates([_a(1, source_urls=url), _a(2, source_urls=dict(url))]))
    assert image.weak_kind is WeakKind.IMAGE_ONLY
    alias = _only(judge_actor_duplicates([_a(1, "角名つむぎ"), _a(2, "乙葉つむぎ", aliases=("角名つむぎ",))]))
    assert alias.weak_kind is WeakKind.ALIAS_ONLY


def test_names_listed_by_either_side_block_different_people_verdict() -> None:
    """一方的库里别名或可信页面列着对方的展示名: 资料站把两个名字放在一起, 不自动判不同人, 留待审."""
    ids_a, ids_b = {"minnano": "100", "javdb": "AAAA"}, {"minnano": "200", "javdb": "BBBB"}
    by_alias = [_a(1, "测试甲", ids=ids_a, aliases=("测试乙",)), _a(2, "测试乙", ids=ids_b)]
    assert _only(judge_actor_duplicates(by_alias)).weak_kind is not WeakKind.DIFFERENT
    by_page = [
        _a(1, "测试甲", ids=ids_a, source_urls=_IMG),
        _a(2, "测试乙", ids=ids_b, source_urls=dict(_IMG), page_aliases={"minnano": ("测试甲",)}),
    ]
    assert _only(judge_actor_duplicates(by_page)).weak_kind is not WeakKind.DIFFERENT
    # 列着名字的站身份核对没通过: 不算
    failed = [
        _a(1, "测试甲", ids=ids_a, source_urls=_IMG),
        _a(
            2,
            "测试乙",
            ids=ids_b,
            source_urls=dict(_IMG),
            page_aliases={"wikipedia": ("测试甲",)},
            identity_failed_sites=frozenset({"wikipedia"}),
        ),
    ]
    assert _only(judge_actor_duplicates(failed)).weak_kind is WeakKind.DIFFERENT


def test_weak_name_side_only_counts_ids_of_sites_with_film_overlap() -> None:
    """弱名 (短假名 / 不含汉字假名 / 多人共用) 的一方: 按名搜到的页面不算数, 只认身份核对有作品重合的站的 id 下「不同人」的结论."""
    ids_a, ids_b = {"minnano": "100", "javdb": "AAAA"}, {"minnano": "200", "javdb": "BBBB"}
    for weak in ("れおな", "Reona"):
        plain = [_a(1, "测试甲", ids=ids_a, source_urls=_IMG), _a(2, weak, ids=ids_b, source_urls=dict(_IMG))]
        assert _only(judge_actor_duplicates(plain)).weak_kind is not WeakKind.DIFFERENT
        one = [
            _a(1, "测试甲", ids=ids_a, source_urls=_IMG, confirmed_sites=frozenset({"minnano", "javdb"})),
            _a(2, weak, ids=ids_b, source_urls=dict(_IMG), confirmed_sites=frozenset({"minnano"})),
        ]
        assert _only(judge_actor_duplicates(one)).weak_kind is not WeakKind.DIFFERENT  # javdb 没有作品重合: 只剩一组
        both = [
            _a(1, "测试甲", ids=ids_a, source_urls=_IMG, confirmed_sites=frozenset({"minnano", "javdb"})),
            _a(2, weak, ids=ids_b, source_urls=dict(_IMG), confirmed_sites=frozenset({"minnano", "javdb"})),
        ]
        assert _only(judge_actor_duplicates(both)).weak_kind is WeakKind.DIFFERENT


def test_alias_shared_by_other_actors_is_a_weak_name_for_different_people() -> None:
    ids_a, ids_b = {"minnano": "100", "javdb": "AAAA"}, {"minnano": "200", "javdb": "BBBB"}
    a = _a(1, "测试甲", ids=ids_a, source_urls=_IMG)
    b = _a(2, "测试乙", ids=ids_b, source_urls=dict(_IMG))
    crowd = [_a(3, "路人丙", aliases=("测试乙",)), _a(4, "路人丁", aliases=("测试乙",))]
    groups = [g for g in judge_actor_duplicates([a, b, *crowd]) if set(g.members) == {1, 2}]
    assert groups and all(g.weak_kind is not WeakKind.DIFFERENT for g in groups)


def test_dmm_actress_id_is_one_more_independent_group_for_different_people() -> None:
    """minnano 与 DMM 女优编号两个站点组都不同、没有一个一致 -> 明确是不同的人 (同名分人)."""
    a = _a(1, "测试甲", ids={"minnano": "100", "dmm": "1006229"}, source_urls=_IMG)
    b = _a(2, "测试乙", ids={"minnano": "200", "dmm": "1060823"}, source_urls=dict(_IMG))
    group = _sole(judge_actor_duplicates([a, b]))
    assert group.verdict is Verdict.WEAK and group.weak_kind is WeakKind.DIFFERENT
    assert any("dmm" in r for r in group.weak_reasons)


def test_dmm_actress_id_alone_is_enough_for_different_people() -> None:
    """DMM 女优编号不同就判不同的人 (DMM 自己的编号体系), 即使 minnano 的 id 相同也不会被 DMM 的差异盖过去: 有一致的站点 id 时不下这个结论."""
    a = _a(1, "测试甲", ids={"dmm": "1"}, source_urls=_IMG)
    b = _a(2, "测试乙", ids={"dmm": "2"}, source_urls=dict(_IMG))
    group = _sole(judge_actor_duplicates([a, b]))
    assert group.weak_kind is WeakKind.DIFFERENT and any("DMM" in r for r in group.weak_reasons)
    c = _a(3, "测试甲", ids={"minnano": "100", "dmm": "1"}, source_urls=_IMG)
    d = _a(4, "测试乙", ids={"minnano": "100", "dmm": "2"}, source_urls=dict(_IMG))
    assert _sole(judge_actor_duplicates([c, d])).weak_kind is not WeakKind.DIFFERENT


def test_entity_with_several_dmm_ids_is_listed_as_same_name_split() -> None:
    """实体下混了两个以上 DMM 编号 (同名分人): 不计票, 也不静默: 与别的实体比对时依据里写明, 不自动合并."""
    a = replace(_a(1, "测试甲", ids={"minnano": "100"}, source_urls=_IMG), mixed_ids={"dmm": ("1", "2")})
    b = _a(2, "测试乙", ids={"minnano": "100"}, source_urls=dict(_IMG))
    group = _sole(judge_actor_duplicates([a, b]))
    assert group.verdict is Verdict.WEAK and any("同名分人" in line for line in group.evidence)


def test_same_dmm_actress_id_alone_is_strong_evidence() -> None:
    a = _a(1, "测试甲", ids={"dmm": "1006229"}, source_urls=_IMG)
    b = _a(2, "测试乙", ids={"dmm": "1006229"}, source_urls=dict(_IMG))
    group = _sole(judge_actor_duplicates([a, b]))
    assert group.verdict is Verdict.STRONG  # DMM 女优编号相同 (用户 12-18: 最硬的依据): 强证据


def test_single_source_with_cross_credit_is_strong() -> None:
    """只有一个站点组 id 一致: 默认 (0) 仍是弱证据; 开了单一信息源且有交叉署名、没有矛盾就算强证据并写明依据; 没有交叉署名 (占位式) 不算."""
    single = {"minnano": "https://www.minnano-av.com/actress100.html"}
    inputs = [_a(1, "测试甲", ids=single), _a(2, "测试乙", ids=single)]
    credits = _credits(f100={"javdb": ("测试乙",)})
    assert _sole(judge_actor_duplicates(inputs, credits)).verdict is Verdict.WEAK
    group = _sole(judge_actor_duplicates(inputs, credits, single_source_min=1))
    assert group.verdict is Verdict.STRONG and "单一信息源 minnano" in group.basis
    # 没有交叉署名 (一方只有名字、没有作品可对照): 不适用
    assert _sole(judge_actor_duplicates(inputs, FilmCredits(), single_source_min=1)).verdict is Verdict.WEAK
    # 有矛盾 (生日不同) 时不能用
    conflicted = [
        _a(1, "测试甲", ids=single, birthday="1990-01-01"),
        _a(2, "测试乙", ids=single, birthday="1991-02-02"),
    ]
    assert _sole(judge_actor_duplicates(conflicted, credits, single_source_min=1)).verdict is Verdict.WEAK


_DMM = {"dmm": {"dmm": "1071049"}}


def test_same_dmm_actress_id_is_strong() -> None:
    a = _a(1, "测试甲", ids=MINNANO, site_ids=_DMM)
    b = _a(2, "れお", ids={}, site_ids=_DMM)  # 短名、没有别的站 id: 照样强证据
    group = _sole(judge_actor_duplicates([a, b], FilmCredits()))
    assert group.verdict is Verdict.STRONG and group.waived


def test_same_dmm_id_beats_a_different_wikipedia_wikidata() -> None:
    """按名字搜出来的 wikipedia 页面 (wikidata Q 号不同) 不算矛盾; minnano 号不同这类锚点站的矛盾仍然算."""
    base = {"fanza": "9"}
    a = _a(1, "测试甲", ids={**MINNANO, **base, "wikidata": "Q1"})
    b = _a(2, "测试乙", ids={**MINNANO, **base, "wikidata": "Q2"})
    assert _sole(judge_actor_duplicates([a, b], FilmCredits())).verdict is Verdict.STRONG
    c = _a(3, "测试丙", ids={"minnano": "https://www.minnano-av.com/actress200.html", **base})
    group = _sole(judge_actor_duplicates([a, c], FilmCredits()))
    assert group.verdict is Verdict.WEAK and any("minnano" in r for r in group.weak_reasons)


def test_different_dmm_ids_are_not_the_same_person() -> None:
    a = _a(1, "测试甲", ids=MINNANO, site_ids={"dmm": {"dmm": "1"}})
    b = _a(2, "测试乙", ids=MINNANO, site_ids={"dmm": {"dmm": "2"}})
    group = _sole(judge_actor_duplicates([a, b], FilmCredits()))
    assert group.verdict is Verdict.WEAK and any("DMM 女优编号不同" in r for r in group.weak_reasons)


def test_dmm_id_shared_by_three_entities_is_not_used() -> None:
    members = [_a(i, f"测试{i}", site_ids=_DMM) for i in (1, 2, 3)]
    assert all(g.verdict is Verdict.WEAK for g in judge_actor_duplicates(members, FilmCredits()))


def test_shared_dmm_id_needs_an_anchor_site_to_agree() -> None:
    """三个实体共用同一个 DMM 编号 (其中一个是按名字搜 wikipedia 搜错的页面): 只有 minnano 也一致的那一对才用它."""
    shared = {"fanza": "7"}
    a = _a(1, "测试甲", ids={**MINNANO, **shared})
    b = _a(2, "测试乙", ids={**MINNANO, **shared})
    stray = _a(3, "测试丙", ids={"minnano": "https://www.minnano-av.com/actress300.html", **shared})
    groups = judge_actor_duplicates([a, b, stray], FilmCredits())
    strong = [g for g in groups if g.verdict is Verdict.STRONG]
    assert [sorted(g.members) for g in strong] == [[1, 2]]


def test_wikipedia_fanza_alone_is_not_strong() -> None:
    """wikipedia 的 fanza 是按名字搜页面得来的: 没有锚点站 (minnano / avbase / javdb / theporndb) 也一致时不升强证据."""
    a = _a(1, "测试甲", ids={"fanza": "5"})
    b = _a(2, "测试乙", ids={"fanza": "5"})
    assert _sole(judge_actor_duplicates([a, b], FilmCredits())).verdict is Verdict.WEAK


def test_different_wikipedia_fanza_is_not_a_conflict() -> None:
    a = _a(1, "测试甲", ids={**MINNANO, "avbase": "9", "fanza": "1"})
    b = _a(2, "测试乙", ids={**MINNANO, "avbase": "9", "fanza": "2"})
    group = _sole(judge_actor_duplicates([a, b], FilmCredits(), single_source_min=0))
    assert group.verdict is Verdict.STRONG or not any("DMM" in r for r in group.weak_reasons)


def test_short_name_with_several_films_needs_cross_credit_or_anchor_for_dmm_id() -> None:
    """短名一边在库里有多部片时, 只凭 DMM 编号一致不算强证据 (影片署名可能把片挂错了人): 要交叉署名或锚点站一致."""
    films = frozenset({10, 11, 12})
    a = replace(_a(1, "测试甲", ids=MINNANO, site_ids=_DMM), films=frozenset({10}))
    short = replace(_a(2, "れお", ids={}, site_ids=_DMM), films=films)
    assert _sole(judge_actor_duplicates([a, short], FilmCredits())).verdict is Verdict.WEAK
    assert _only(judge_actor_duplicates([a, short])).verdict is Verdict.WEAK  # 没有交叉署名可查: 只认锚点站一致
    ok = replace(_a(2, "れお", ids=MINNANO, site_ids=_DMM), films=films)  # 锚点站 (minnano) 也一致
    assert _sole(judge_actor_duplicates([a, ok], FilmCredits())).verdict is Verdict.STRONG
    # 没有影片 (占位式) 的短名: 照旧强证据
    bare = _a(3, "れお", ids={}, site_ids=_DMM)
    assert _sole(judge_actor_duplicates([a, bare], FilmCredits())).verdict is Verdict.STRONG


def test_content_evidence_is_written_into_the_basis_without_changing_the_verdict() -> None:
    """用户 12-20: 查重在名字之外比对内容; 身高三围 / 生日一致写进依据, 差别很大写成同名分人提示, 判定仍按站点 id."""
    ids = {"minnano": "https://www.minnano-av.com/actress100.html", "javdb": "abc"}
    same = [
        replace(_a(1, "同名演員", ids=ids, films=2), body={"height": 160, "bust": 85}, birthday="1990-05-05"),
        replace(_a(2, "同名演員", ids=ids, films=1), body={"height": 161, "bust": 85}, birthday="1990-05-05"),
    ]
    (group,) = judge_actor_duplicates(same)
    assert group.verdict is Verdict.STRONG
    assert any("资料字段一致" in e and "身高 160/161" in e and "生日 1990-05-05" in e for e in group.evidence)
    far = [
        replace(_a(1, "同名演員", ids=ids, films=2), body={"height": 150}),
        replace(_a(2, "同名演員", ids=ids, films=1), body={"height": 168}),
    ]
    (group,) = judge_actor_duplicates(far)
    assert group.verdict is Verdict.STRONG
    assert any("差别很大" in e and "身高 150/168" in e for e in group.evidence)
    (plain,) = judge_actor_duplicates([_a(1, "同名演員", ids=ids), _a(2, "同名演員", ids=ids)])
    assert not any("资料字段" in e for e in plain.evidence)


def test_full_width_and_half_width_spellings_are_compared_by_their_match_key() -> None:
    """用户 12-20 第 19 条 (PGD-619): ASUKA / ＡＳＵＫＡ 只差全角半角, 展示名互认为别名; 站点 id 一致时同样判成同一人."""
    ids = {**MINNANO, "avbase": "9"}
    shared = frozenset({7})  # 纯拉丁短名同名的人多: 要有共同作品佐证才判强
    a = replace(_a(1, "ASUKA", ids=ids, aliases=("ＡＳＵＫＡ",)), films=shared)
    b = replace(_a(2, "ＡＳＵＫＡ", ids=ids), films=shared)
    group = _only(judge_actor_duplicates([a, b]))
    assert group.verdict is Verdict.STRONG and set(group.members) == {1, 2}
    alone = _only(judge_actor_duplicates([_a(1, "ASUKA", ids=ids), _a(2, "ＡＳＵＫＡ", ids=ids)]))
    assert alone.verdict is Verdict.WEAK  # 没有共同作品: 仍待审, 但两个写法认成同一个名字


@pytest.mark.parametrize(
    ("body", "kind"),
    [
        ({"height": 158, "bust": 89, "waist": 58, "hip": 98}, WeakKind.CONTRADICTORY),
        ({}, WeakKind.DIFFERENT),  # 生日一项不算矛盾
    ],
)
def test_ids_apart_but_identical_profile_is_left_to_a_person(body: dict[str, int], kind: WeakKind) -> None:
    """(fork, 用户 12-30) 站点编号不同而完整生日与身高三围都一样: 依据互相矛盾, 不记「不是同一人」."""
    actors = [
        _a(
            i,
            name,
            site_ids={"javdb": {"javdb": ident}, "avbase": {"avbase": ident}},
            source_urls={"gfriends": "https://github.com/gfriends/gfriends/blob/master/Content/a/same.jpg"},
            birthday="1998-07-29",
            body=body,
        )
        for i, name, ident in ((1, "甲野花子", "a1"), (2, "乙川春香", "b2"))
    ]
    assert _only(judge_actor_duplicates(actors)).weak_kind is kind


def test_q332_two_pages_each_with_the_same_profile_are_not_rejected_outright() -> None:
    """(fork, Q332) 各站分别立页、编号不同, 而生日身高三围相同: 进待审, 不直接记「不是同一人」."""
    body = {"height": 158, "bust": 89, "waist": 58, "hip": 98}
    actors = [
        _a(
            i,
            name,
            site_ids={"javdb": {"javdb": ident}, "avbase": {"avbase": ident}},
            source_urls={"gfriends": "https://github.com/gfriends/gfriends/blob/master/Content/a/q332.jpg"},
            birthday="1998-07-29",
            body=body,
        )
        for i, name, ident in ((1, "甲野架空", "a1"), (2, "乙川架空", "b2"))
    ]
    assert _only(judge_actor_duplicates(actors)).weak_kind is WeakKind.CONTRADICTORY


def test_q548_films_attached_only_by_legacy_nfo_are_not_overlap() -> None:
    """(fork, Q548) 只靠旧 NFO 挂上的共同作品不算「有作品重合」."""
    one = ActorDupInput(id=1, name="甲野花子", films=frozenset({7}), nfo_films=frozenset({7}))
    two = ActorDupInput(id=2, name="甲野華子", films=frozenset({7}))
    assert one_char_candidates([one, two]) == {}
    assert nfo_only_cast(
        {"local_nfo": {"actors": [{"name": "甲野花子"}]}, "dmm": {"actors": [{"name": "乙"}]}}, ["甲野花子"]
    )
    assert not nfo_only_cast(
        {"local_nfo": {"actors": [{"name": "甲野花子"}]}, "dmm": {"actors": [{"name": "甲野花子"}]}}, ["甲野花子"]
    )
    assert not nfo_only_cast({"dmm": {"actors": [{"name": "乙"}]}}, ["甲野花子"])


@pytest.mark.asyncio
async def test_q548_loader_marks_films_only_the_legacy_nfo_attached(repo: Repository) -> None:
    """(fork, Q548) 读快照那一层: 只靠旧 NFO 挂上的共同作品记进 ``nfo_films``, 不算「有作品重合」."""
    await repo.upsert_metadata("Q548-0", actors=["春野さくら"])  # 只在旧 NFO 里的名字不建实体, 先让她在别的片上有实体
    await repo.upsert_metadata(
        "Q548-1",
        actors=["春野さくら", "春野さくや"],
        raw={
            "local_nfo": {"number": "Q548-1", "actors": [{"name": "春野さくら"}]},
            "dmm": {"number": "Q548-1", "actors": [{"name": "春野さくや"}]},
        },
    )
    inputs = await repo.list_actor_dup_inputs()
    marked = {a.name: len(a.nfo_films) for a in inputs}
    assert marked == {"春野さくら": 1, "春野さくや": 0}
    assert one_char_candidates(inputs) == {}

"""(fork) 资料页补人的座位核对 (清单 B-23): 取自真实来源快照的三部片 (只留出演名单与资料页列本片的站).

整库重算里只凭资料页补进人的就这三部: NCYF-001 是同一座位 (两边写了不同的人), AP-543 与 MEYD-485 补得对."""

import pytest

from amane.aggregate.actor_merge import ActorEntity
from amane.aggregate.cast_ruling import PagePerson, rule_cast
from amane.crawlers.models import FilmActor


def _page(name: str, *sites: str) -> PagePerson:
    return PagePerson(name, sites, confirmed=sites)


def _same(actor_id: int, *names: str) -> dict[str, ActorEntity]:
    return dict.fromkeys(names, ActorEntity(ids=frozenset({actor_id}), known_names=names))


def _rule(listed: list[str], sources: dict[str, list[str]], pages: list[PagePerson], identity=None):
    lists = [(key, [FilmActor(name=n) for n in names]) for key, names in sources.items()]
    return rule_cast([FilmActor(name=n) for n in listed], [], lists, sources, identity or {}, pages=pages)


def test_ncyf_001_page_only_newcomer_waits_as_same_seat():
    result = _rule(
        ["北川りこ"],
        {"avbase": ["北川りこ"], "local_nfo": ["北川りこ"]},
        [_page("天野美優", "javdb"), _page("北川りこ", "sougouwiki")],
    )
    assert not result.added and not result.removed
    assert [(e["name"], e["status"], e["reason"]) for e in result.entries] == [("天野美優", "pending", "same_seat")]


_AP_543 = (
    ["乙アリス", "美咲まや", "河原かえで", "きみの雫", "高杉麻里", "美谷朱音"],
    {
        "javbus": ["水嶋アリス", "美咲まや", "河原かえで", "風間リナ", "高杉麻里"],
        "sougouwiki_film": ["高杉麻里", "水嶋アリス", "河原かえで", "風間リナ", "美咲まや"],
        "avbase": ["美咲まや", "高杉麻里", "水嶋アリス", "美谷朱里", "河原かえで", "風間リナ"],
        "local_nfo": ["美咲まや", "河原かえで", "風間リナ", "高杉麻里", "乙アリス"],
    },
    [_page(n, "sougouwiki") for n in ("河原かえで", "美咲まや", "きみの雫")] + [_page("川崎亜里沙", "javdb")],
    _same(1, "乙アリス", "水嶋アリス") | _same(2, "きみの雫", "風間リナ") | _same(3, "美谷朱音", "美谷朱里"),
    "川崎亜里沙",
)
_MEYD_485 = (
    ["佐山愛"],
    {key: ["佐山愛"] for key in ("dmm", "r18dev:zh_cn", "r18dev:jp", "javbus", "official", "local_nfo")},
    [_page("佐山愛", "sougouwiki", "xslist"), _page("児玉るみ", "javdb")],
    None,
    "児玉るみ",
)


@pytest.mark.parametrize("sample", [pytest.param(_AP_543, id="AP-543"), pytest.param(_MEYD_485, id="MEYD-485")])
def test_correct_page_additions_stay(sample):
    listed, sources, pages, identity, added = sample
    result = _rule(listed, sources, pages, identity)
    assert [a.name for a, _ in result.added] == [added]

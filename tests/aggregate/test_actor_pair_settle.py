"""(fork) 演员重名待审里程序能直接说明「不构成同一人证据」的情形 (纯函数)."""

from __future__ import annotations

from typing import TYPE_CHECKING

import pytest

from amane.aggregate.actor_pair_settle import PageList, PairSide, settle_pair
from amane.aggregate.actor_second_evidence import Evidence2, SecondEvidence
from amane.utils.name_key import match_key

if TYPE_CHECKING:
    from collections.abc import Sequence


def _side(name: str, *aliases: str, films: Sequence[str] = (), pages: Sequence[PageList] = ()) -> PairSide:
    return PairSide(name, aliases, frozenset(films), tuple(pages))


def _page(site: str, names: Sequence[str], films: Sequence[str]) -> PageList:
    return PageList(site, frozenset(match_key(n) for n in names), frozenset(films))


def _evidence(
    *apart: str,
    items: Sequence[Evidence2] = (),
    main_named: Sequence[str] = (),
    snapshots: int = 0,
) -> SecondEvidence:
    return SecondEvidence(
        tuple(items), snapshot_count=snapshots, apart_groups=frozenset(apart), main_named=tuple(main_named)
    )


_ALIAS = Evidence2("alias", "minnano", "互列")
_SAME_PAGE = Evidence2("site_id", "avbase", "站点 id 一致")
_BOTH = ("甲野花子", "乙川花子")


@pytest.mark.parametrize(
    ("a", "b", "evidence", "shared", "far", "settled"),
    [
        pytest.param(_side("横山夏希", "なつき"), _side("なつき"), _evidence(), (), (), "单独一个名", id="short-kana"),
        pytest.param(_side("本田もも", "MIU"), _side("MIU"), _evidence(), (), (), "单独一个名", id="latin-given-name"),
        pytest.param(
            _side("結夜"), _side("Yui"), _evidence(snapshots=1), (), (), "单独一个名", id="only-the-reading-matches"
        ),
        pytest.param(_side("結夜"), _side("Yui"), _evidence(), (), (), None, id="reading-matches-but-never-scraped"),
        pytest.param(
            _side("佐藤春希"), _side("Sato Haruki"), _evidence(snapshots=2), (), (), None, id="full-name-reading"
        ),
        pytest.param(
            _side("甲野花子", "乙川花子"), _side("乙川花子"), _evidence(), ("乙川花子",), (), "多人共用", id="shared"
        ),
        pytest.param(
            _side("横山夏希", "なつき", "乙川花子"),
            _side("なつき", "乙川花子"),
            _evidence(),
            (),
            (),
            None,
            id="full-name-too",
        ),
        pytest.param(_side("小森あんな", "杏奈"), _side("杏奈"), _evidence(), (), (), None, id="two-kanji-alone"),
        pytest.param(
            _side("小森あんな", "杏奈"), _side("杏奈"), _evidence("javdb"), (), (), "杏奈", id="two-kanji-apart"
        ),
        pytest.param(
            _side("小森あんな", "杏奈"),
            _side("杏奈"),
            _evidence(),
            (),
            ("臀围 82/98",),
            "杏奈",
            id="two-kanji-far-body",
        ),
        pytest.param(
            _side("横山夏希", "なつき"),
            _side("なつき"),
            _evidence(items=[_SAME_PAGE]),
            (),
            (),
            None,
            id="same-page-wins",
        ),
        pytest.param(
            _side("横山夏希", "なつき"),
            _side("なつき"),
            _evidence(main_named=["minnano"]),
            (),
            (),
            None,
            id="main-name-wins",
        ),
        pytest.param(
            _side("甲野花子", "乙川花子"),
            _side("乙川花子"),
            _evidence("minnano"),
            (),
            ("臀围 82/98",),
            None,
            id="one-site-apart",
        ),
        pytest.param(
            _side("甲野花子", "乙川花子"),
            _side("乙川花子"),
            _evidence("minnano", "javdb"),
            (),
            (),
            None,
            id="two-sites-apart-only",
        ),
        pytest.param(
            _side("甲野花子", "乙川花子"),
            _side("乙川花子"),
            _evidence("minnano", "javdb", items=[_ALIAS]),
            (),
            ("臀围 82/98",),
            "身材相差很大",
            id="two-sites-and-body",
        ),
        pytest.param(
            _side("甲野花子", "乙川花子"),
            _side("乙川花子"),
            _evidence("minnano", "javdb", "wikipedia", items=[_ALIAS]),
            (),
            (),
            "各有两人各自的页面",
            id="three-sites",
        ),
        pytest.param(
            _side("甲野花子", films=["A1"], pages=[_page("sougouwiki", _BOTH, ["A1", "C1"])]),
            _side("乙川花子", films=["B1"]),
            _evidence("minnano", "javdb"),
            (),
            (),
            "没有 乙川花子 的片",
            id="page-lists-only-her-own-films",
        ),
        pytest.param(
            _side("甲野花子", films=["A1"], pages=[_page("sougouwiki", _BOTH, ["C1"])]),
            _side("乙川花子", films=["B1"]),
            _evidence("minnano", "javdb"),
            (),
            (),
            None,
            id="page-has-nobodys-films",
        ),
        pytest.param(
            _side("甲野花子", films=["A1"], pages=[_page("sougouwiki", _BOTH, ["A1", "B1"])]),
            _side("乙川花子", films=["B1"]),
            _evidence("minnano", "javdb"),
            (),
            (),
            None,
            id="page-has-both",
        ),
    ],
)
def test_settle_pair(
    a: PairSide,
    b: PairSide,
    evidence: SecondEvidence,
    shared: Sequence[str],
    far: Sequence[str],
    settled: str | None,
) -> None:
    for first, second in ((a, b), (b, a)):
        reason = settle_pair(first, second, evidence, shared=shared, far=far)
        assert reason is None if settled is None else reason is not None and settled in reason

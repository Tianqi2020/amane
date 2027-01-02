"""(用户 12-21) ``Repository.page_official_conflicts``: 页面作品里库里有完整官方名单的影片, 官方署的是另一位确认不是同一人的演员 -> 冲突片."""

from __future__ import annotations

from typing import TYPE_CHECKING

import pytest

if TYPE_CHECKING:
    from amane.db.repository import Repository

pytestmark = pytest.mark.asyncio(loop_scope="function")


def _official(*names: str, title: str = "テスト 2人収録", tags: tuple[str, ...] = ()) -> dict[str, dict[str, object]]:
    return {
        "dmm": {
            "title": title,
            "tags": list(tags),
            "actors": [{"name": n, "gender": "female"} for n in names],
        }
    }


async def _film(repo: Repository, number: str, actors: list[str], raw: dict[str, dict[str, object]]) -> None:
    await repo.upsert_metadata(number=number, actors=actors, release="2021-01-01", raw=raw)


async def test_conflict_needs_complete_official_list_and_a_different_library_actor(repo: Repository) -> None:
    await _film(
        repo, "AAA-001", ["乙野桃子", "丁野竹子"], _official("乙野桃子", "丁野竹子")
    )  # 官方署了乙和丁, 页面却是甲的作品
    await _film(
        repo, "AAA-002", ["乙野桃子"], _official("乙野桃子", title="テスト")
    )  # 没写人数: 官方名单不算完整, 不可核对
    await _film(
        repo, "AAA-003", ["乙野桃子", "甲野花子"], _official("乙野桃子", "甲野花子")
    )  # 官方署了甲: 一致, 不冲突
    await _film(
        repo, "AAA-004", ["乙野桃子"], _official("乙野桃子", title="単体", tags=("単体作品",))
    )  # 单体且官方只列 1 人: 可核对
    await _film(
        repo, "AAA-005", ["丙野梅子"], _official("无人认识的署名", "另一个署名")
    )  # 官方署的人库里没有: 可核对但不是冲突
    [jia] = await repo.get_actors_by_names(["甲野花子"])
    assert jia.id is not None
    checkable, conflicts = await repo.page_official_conflicts(
        jia.id, ["AAA-001", "AAA-002", "AAA-003", "AAA-004", "AAA-005", "ZZZ-999"], ["甲野花子"]
    )
    assert checkable == 4  # 001 / 003 / 004 / 005
    assert conflicts == ("AAA-001", "AAA-004")


async def test_actor_named_in_the_page_or_alias_is_the_same_person(repo: Repository) -> None:
    await _film(repo, "BBB-001", ["乙野桃子"], _official("乙野桃子", "改名前"))
    await _film(repo, "BBB-002", ["丙野梅子"], _official("丙野梅子", "改名前"))
    await _film(repo, "BBB-009", ["甲野花子"], _official("甲野花子", title="x"))
    [jia] = await repo.get_actors_by_names(["甲野花子"])
    assert jia.id is not None
    # 页面上的名字里有「改名前」: 官方署着它的片就是她的, 不冲突
    checkable, conflicts = await repo.page_official_conflicts(jia.id, ["BBB-001", "BBB-002"], ["甲野花子", "改名前"])
    assert (checkable, conflicts) == (2, ())


async def _two_solo_films(repo: Repository, credit: str, linked: str) -> int:
    for number in ("CCC-001", "CCC-002"):
        await _film(repo, number, [linked], _official(credit, title="単体", tags=("単体作品",)))
    await _film(repo, "CCC-009", ["甲野花子"], _official("甲野花子", title="x"))
    [me] = await repo.get_actors_by_names(["甲野花子"])
    assert me.id is not None
    return me.id


async def test_library_aliases_of_the_other_actor_do_not_decide(repo: Repository) -> None:
    """(审查第 3 轮) 对方的旧名在库里别名里有没有, 结果一样: 只认展示名与她自己快照里的名字."""
    me = await _two_solo_films(repo, "乙野旧名", "乙野桃子")
    [other] = await repo.get_actors_by_names(["乙野桃子"])
    assert other.id is not None
    films = ["CCC-001", "CCC-002"]
    before = await repo.page_official_conflicts(me, films, library_aliases=False)
    await repo.save_actor(other, aliases=["乙野旧名"])
    assert await repo.page_official_conflicts(me, films, library_aliases=False) == before == (2, ())
    other.raw = {"minnano": {"name": "乙野桃子", "aliases": ["乙野旧名"]}}
    await repo.save_actor(other)
    with_alias = await repo.page_official_conflicts(me, films, library_aliases=False)
    await repo.save_actor(other, aliases=[])
    assert await repo.page_official_conflicts(me, films, library_aliases=False) == with_alias == (2, tuple(films))


@pytest.mark.parametrize("credit", ["もも", "Momo", "桃"])
async def test_shared_names_are_no_evidence(repo: Repository, credit: str) -> None:
    """官方只署一个短假名 / 罗马字 / 单字名: 说明不了官方列的是谁, 不算冲突."""
    me = await _two_solo_films(repo, credit, credit)
    assert await repo.page_official_conflicts(me, ["CCC-001", "CCC-002"], library_aliases=False) == (2, ())


async def test_any_pending_group_holding_both_is_no_conflict(repo: Repository) -> None:
    from amane.db.models import FacetKind
    from amane.db.repo_types import FacetDedupSource, FacetGroupDraft

    me = await _two_solo_films(repo, "乙野桃子", "乙野桃子")
    await _film(repo, "DDD-001", ["丙野梅子"], {})
    films = ["CCC-001", "CCC-002"]
    assert await repo.page_official_conflicts(me, films) == (2, tuple(films))
    names = ["甲野花子", "乙野桃子", "丙野梅子"]
    row = await repo.add_pending_facet_dedup(
        FacetGroupDraft(
            kind=FacetKind.ACTOR, names=names, suggested_canonical=names[0], source=FacetDedupSource.SOUGOUWIKI
        )
    )
    assert row is not None
    assert await repo.page_official_conflicts(me, films) == (2, ())


async def test_q319_page_numbers_written_with_the_series_digits_still_match(repo: Repository) -> None:
    """(fork, Q319, 清单 B-12) 页面把番号写成带系列数字的 ``071EEE-001`` (2044 結衣): 库里那部 ``EEE-001`` 照样拿来核官方名单;
    两侧都写了数字段却不同的不是同一部."""
    for number in ("EEE-001", "EEE-002"):
        await _film(repo, number, ["乙野桃子"], _official("乙野桃子", title="単体", tags=("単体作品",)))
    await _film(repo, "200EEE-003", ["乙野桃子"], _official("乙野桃子", title="単体", tags=("単体作品",)))
    await _film(repo, "EEE-009", ["甲野花子"], _official("甲野花子", title="x"))
    [me] = await repo.get_actors_by_names(["甲野花子"])
    assert me.id is not None
    found = await repo.page_official_conflicts(me.id, ["071EEE-001", "263EEE-002", "300EEE-003"], ["甲野花子"])
    assert found == (2, ("EEE-001", "EEE-002"))


async def test_q319_library_numbers_written_with_the_series_digits_still_match(repo: Repository) -> None:
    """(fork, Q319) 反方向: 库里番号带系列数字段 (``390FFF-001``)、页面写 ``FFF-001``, 照样认; 两侧数字段不同的不是同一部."""
    for number in ("390FFF-001", "390FFF-002", "200FFF-003"):
        await _film(repo, number, ["乙野桃子"], _official("乙野桃子", title="単体", tags=("単体作品",)))
    await _film(repo, "FFF-009", ["甲野花子"], _official("甲野花子", title="x"))
    [me] = await repo.get_actors_by_names(["甲野花子"])
    assert me.id is not None
    found = await repo.page_official_conflicts(me.id, ["FFF-001", "FFF-002", "300FFF-003"], ["甲野花子"])
    assert found == (2, ("390FFF-001", "390FFF-002"))

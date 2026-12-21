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
    await _film(repo, "AAA-001", ["乙", "丁"], _official("乙", "丁"))  # 官方署了乙和丁, 页面却是甲的作品
    await _film(repo, "AAA-002", ["乙"], _official("乙", title="テスト"))  # 没写人数: 官方名单不算完整, 不可核对
    await _film(repo, "AAA-003", ["乙", "甲"], _official("乙", "甲"))  # 官方署了甲: 一致, 不冲突
    await _film(
        repo, "AAA-004", ["乙"], _official("乙", title="単体", tags=("単体作品",))
    )  # 单体且官方只列 1 人: 可核对
    await _film(
        repo, "AAA-005", ["丙"], _official("无人认识的署名", "另一个署名")
    )  # 官方署的人库里没有: 可核对但不是冲突
    [jia] = await repo.get_actors_by_names(["甲"])
    assert jia.id is not None
    checkable, conflicts = await repo.page_official_conflicts(
        jia.id, ["AAA-001", "AAA-002", "AAA-003", "AAA-004", "AAA-005", "ZZZ-999"], ["甲"]
    )
    assert checkable == 4  # 001 / 003 / 004 / 005
    assert conflicts == ("AAA-001", "AAA-004")


async def test_actor_named_in_the_page_or_alias_is_the_same_person(repo: Repository) -> None:
    await _film(repo, "BBB-001", ["乙"], _official("乙", "改名前"))
    await _film(repo, "BBB-002", ["丙"], _official("丙", "改名前"))
    await _film(repo, "BBB-009", ["甲"], _official("甲", title="x"))
    [jia] = await repo.get_actors_by_names(["甲"])
    assert jia.id is not None
    # 页面上的名字里有「改名前」: 官方署着它的片就是她的, 不冲突
    checkable, conflicts = await repo.page_official_conflicts(jia.id, ["BBB-001", "BBB-002"], ["甲", "改名前"])
    assert (checkable, conflicts) == (2, ())

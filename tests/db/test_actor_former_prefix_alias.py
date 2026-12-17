"""括号里的「元」前缀别名 (``森沢かな(元飯岡かなこ)``): 剥完正好是这个演员的名字 / 别名 (或别站名单里出现过) 才剥成旧名."""

from __future__ import annotations

from typing import TYPE_CHECKING

import pytest

if TYPE_CHECKING:
    from amane.db.repository import Repository

pytestmark = pytest.mark.asyncio


async def _aliases(repo: Repository, name: str) -> list[str]:
    [actor] = await repo.get_actors_by_names([name])
    assert actor.id is not None
    return await repo.get_actor_aliases(actor.id)


async def test_former_prefix_is_stripped_when_the_rest_is_a_known_alias_of_the_same_actor(repo: Repository) -> None:
    await repo.upsert_metadata("F-1", actors=["森沢かな（飯岡かなこ）"])
    assert await _aliases(repo, "森沢かな") == ["飯岡かなこ"]
    await repo.upsert_metadata("F-2", actors=["森沢かな(元飯岡かなこ)"])
    assert await _aliases(repo, "森沢かな") == ["飯岡かなこ"]  # 没有多出「元飯岡かなこ」


async def test_former_prefix_is_stripped_when_the_rest_appears_in_another_site_list(repo: Repository) -> None:
    raw: dict[str, dict[str, object]] = {
        "dmm": {"actors": [{"name": "新人かな（飯岡かなこ）"}]},
        "waap": {"actors": [{"name": "新人かな(元飯岡かなこ)"}]},
    }
    await repo.upsert_metadata("F-3", actors=["新人かな(元飯岡かなこ)"], raw=raw)
    assert await _aliases(repo, "新人かな") == ["飯岡かなこ"]


async def test_former_prefix_is_kept_when_nothing_confirms_it_or_it_is_a_real_name(repo: Repository) -> None:
    await repo.upsert_metadata("F-4", actors=["甲子(元乙子)"])  # 没有任何地方出现过「乙子」
    assert await _aliases(repo, "甲子") == ["元乙子"]
    await repo.upsert_metadata("F-5", actors=["元木小夜"])  # 库里的名字本身以元开头
    await repo.upsert_metadata("F-6", actors=["丙子(元木小夜)"])  # 整串是库里的名字: 不剥
    assert await _aliases(repo, "丙子") == ["元木小夜"]


async def test_former_prefix_is_kept_when_the_rest_belongs_to_another_actor(repo: Repository) -> None:
    await repo.upsert_metadata("F-7", actors=["丁子"])
    await repo.upsert_metadata("F-8", actors=["戊子(元丁子)"])
    assert await _aliases(repo, "戊子") == ["元丁子"]

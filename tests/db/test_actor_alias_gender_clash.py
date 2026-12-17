"""别名不得与异性演员同键: 女演员的别名「井上亮太」是男演员的名字时不写入; 同性 / 性别未知不受影响."""

from __future__ import annotations

from typing import TYPE_CHECKING

import pytest

from amane.enums import ActorGender

if TYPE_CHECKING:
    from amane.db.repository import Repository

pytestmark = pytest.mark.asyncio


async def _actor(repo: Repository, number: str, name: str, gender: ActorGender):
    await repo.upsert_metadata(number, actors=[name])
    [actor] = await repo.get_actors_by_names([name])
    actor.gender = gender
    saved = await repo.save_actor(actor)
    assert saved is not None and saved.id is not None
    return saved


async def test_alias_equal_to_an_opposite_gender_actor_is_skipped(repo: Repository) -> None:
    await _actor(repo, "G-1", "井上亮太", ActorGender.MALE)
    woman = await _actor(repo, "G-2", "小鳥遊ももえ", ActorGender.FEMALE)
    assert woman.id is not None
    assert not await repo.add_actor_alias(woman.id, "井上亮太")
    assert not await repo.add_actor_alias(woman.id, "井上　亮太")  # 同键 (全角空格)
    assert await repo.add_actor_alias(woman.id, "ももえ")


async def test_same_or_unknown_gender_does_not_block(repo: Repository) -> None:
    await _actor(repo, "G-3", "乙", ActorGender.FEMALE)
    other = await _actor(repo, "G-4", "丙", ActorGender.FEMALE)
    unknown = await _actor(repo, "G-5", "丁", ActorGender.UNKNOWN)
    assert other.id is not None and unknown.id is not None
    assert await repo.add_actor_alias(other.id, "乙")
    await _actor(repo, "G-6", "男甲", ActorGender.MALE)
    assert await repo.add_actor_alias(unknown.id, "男甲")  # 自己性别未知: 没有依据, 不拦

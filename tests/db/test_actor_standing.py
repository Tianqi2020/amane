"""``established_actor_ids`` / ``placeholder_actor_ids``: 出演部数不含正在判断的这一部、不数已弃置的影片 (与共演判定同一口径)."""

from __future__ import annotations

from datetime import UTC, datetime
from typing import TYPE_CHECKING

import pytest
from sqlmodel import select

from amane.db.models import Metadata

if TYPE_CHECKING:
    from amane.db.repository import Repository

pytestmark = pytest.mark.asyncio


async def _profiled_actor(repo: Repository, films: int) -> tuple[int, list[int]]:
    ids: list[int] = []
    for n in range(films):
        meta = await repo.upsert_metadata(f"T-{n}", actors=["测试甲"])
        assert meta.id is not None
        ids.append(meta.id)
    [actor] = await repo.get_actors_by_names(["测试甲"])
    assert actor.id is not None
    await repo.update_actor(actor.id, overview="有资料")
    return actor.id, ids


async def test_current_film_and_discarded_films_do_not_count(repo: Repository) -> None:
    actor_id, films = await _profiled_actor(repo, 5)
    assert await repo.established_actor_ids([actor_id]) == {actor_id}
    assert await repo.established_actor_ids([actor_id], films[0]) == frozenset()  # 不含当前这部: 只剩 4 部
    async with repo._write_session() as session:
        meta = (await session.exec(select(Metadata).where(Metadata.id == films[1]))).one()
        meta.discarded_at = datetime.now(UTC)
        session.add(meta)
        await session.commit()
    assert await repo.established_actor_ids([actor_id]) == frozenset()  # 已弃置的不数


async def test_placeholder_is_an_actor_without_profile_and_without_other_films(repo: Repository) -> None:
    meta = await repo.upsert_metadata("T-1", actors=["占位乙"])
    assert meta.id is not None
    [bare] = await repo.get_actors_by_names(["占位乙"])
    assert bare.id is not None
    assert await repo.placeholder_actor_ids([bare.id], meta.id) == {bare.id}
    assert await repo.placeholder_actor_ids([bare.id]) == frozenset()  # 不排除这部时, 他出演了一部: 不算占位
    actor_id, _ = await _profiled_actor(repo, 1)
    assert await repo.placeholder_actor_ids([actor_id]) == frozenset()  # 有资料的不是占位


async def test_lone_actor_has_no_other_film_even_with_a_profile(repo: Repository) -> None:
    # 资料齐全的实体也可能只因本片存在 (系统按本片的名字建档刮了资料): 除本片外没有别的影片就是 lone
    actor_id, films = await _profiled_actor(repo, 1)
    assert await repo.lone_actor_ids([actor_id], films[0]) == {actor_id}
    assert await repo.lone_actor_ids([actor_id]) == frozenset()  # 不排除这部时她出演了一部
    other = await repo.upsert_metadata("T-9", actors=["测试甲"])
    assert other.id is not None
    assert await repo.lone_actor_ids([actor_id], films[0]) == frozenset()  # 本片以外还有一部

"""(fork) 资料页作品表里写着的发行日期: 只取身份核对已采用的页."""

from typing import TYPE_CHECKING

import pytest

from amane.db.models import Actor, ActorIdentityRecord

if TYPE_CHECKING:
    from amane.db.repository import Repository


@pytest.mark.asyncio(loop_scope="function")
async def test_film_entries_of_accepted_pages_only(repo: Repository) -> None:
    raw = {
        "sougouwiki": {"film_entries": {"ZZB-019": "2012-01-01 片名"}},
        "avwiki_perfect": {"film_entries": {"ZZC-001": "2013-01-01 片名"}},
    }
    async with repo._write_session() as session:
        actor = Actor(name="测试甲", raw=raw)
        session.add(actor)
        await session.flush()
        assert actor.id is not None
        session.add(ActorIdentityRecord(actor_id=actor.id, site="sougouwiki", evidence="confirmed", status="accepted"))
        session.add(ActorIdentityRecord(actor_id=actor.id, site="avwiki_perfect", evidence="foreign", status="foreign"))
        await session.commit()
    assert await repo.get_film_entry_releases() == [("ZZB-019", "2012-01-01", "片名")]

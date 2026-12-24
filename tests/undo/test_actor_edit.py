"""(fork) 手改演员资料: 字段与整表替换的别名都留记录, 能放回."""

import pytest

from amane.db.models import Actor, FacetKind
from amane.db.repo_types import WriteMode
from amane.db.repository import Repository

pytestmark = pytest.mark.asyncio(loop_scope="function")


async def _state(repo: Repository, actor_id: int) -> tuple:
    async with repo._session() as session:
        actor = await session.get(Actor, actor_id)
    assert actor is not None
    return (actor.birthday, actor.locked_fields, await repo.get_actor_aliases(actor_id))


async def test_manual_edit_with_aliases_can_be_restored(repo: Repository) -> None:
    await repo.upsert_metadata("AAA-001", actors=["甲"])
    items, _ = await repo.list_facets(FacetKind.ACTOR)
    actor_id = items[0].id
    await repo.update_actor(actor_id, mode=WriteMode.MANUAL, aliases=["旧一", "旧二"], birthday="1990-01-01")
    before = await _state(repo, actor_id)

    await repo.update_actor(actor_id, mode=WriteMode.MANUAL, aliases=["旧二", "新三"], birthday="1991-02-02")
    assert await _state(repo, actor_id) != before
    records, _ = await repo.list_undo_records(entity="actors", entity_id=actor_id)
    assert [r.kind for r in records] == ["actor_edit", "actor_edit"]
    assert records[0].id is not None
    result = await repo.restore_undo(records[0].id)

    assert result is not None and not result.missing and not result.skipped
    assert await _state(repo, actor_id) == before

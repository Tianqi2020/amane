"""(fork) 删分类实体 (演员 / 片商 / 用户标签): 记进修改记录, 放回连影片真值与剔除规则一起."""

import pytest
from sqlmodel import SQLModel, select

from amane.db.models import Actor, FacetKind, FacetRule, Metadata, MetadataActor, Studio, UserTag
from amane.db.repository import Repository

pytestmark = pytest.mark.asyncio


async def _all(repo: Repository, model: type[SQLModel]) -> list:
    async with repo._session() as session:
        return list((await session.exec(select(model))).all())


async def _restore_last(repo: Repository):
    records, _ = await repo.list_undo_records(kind="facet_delete")
    result = await repo.restore_undo(records[0].id or 0)
    assert result is not None
    return result


async def test_deleted_actor_comes_back_with_films_and_rules(repo: Repository) -> None:
    await repo.upsert_metadata("AAA-001", actors=["示例甲", "示例乙"])
    actor = next(a for a in await _all(repo, Actor) if a.name == "示例甲")

    assert await repo.batch_delete_facets(FacetKind.ACTOR, [actor.id or 0], add_rule=True) == (1, 0)
    [film] = await _all(repo, Metadata)
    assert film.actors == ["示例乙"]
    assert [r.source_name for r in await _all(repo, FacetRule)] == ["示例甲"]

    result = await _restore_last(repo)

    assert not result.missing and not result.skipped
    [film] = await _all(repo, Metadata)
    assert film.actors == ["示例甲", "示例乙"]
    names = {a.id: a.name for a in await _all(repo, Actor)}
    links = sorted(await _all(repo, MetadataActor), key=lambda link: link.position)
    assert [names[link.actor_id] for link in links] == ["示例甲", "示例乙"]
    assert await _all(repo, FacetRule) == []


async def test_deleted_studio_and_user_tag_come_back(repo: Repository) -> None:
    meta = await repo.upsert_metadata("AAA-002", studio="示例片商")
    [studio] = await _all(repo, Studio)
    await repo.batch_delete_facets(FacetKind.STUDIO, [studio.id or 0])
    assert (await _all(repo, Metadata))[0].studio is None
    await _restore_last(repo)
    assert (await _all(repo, Metadata))[0].studio == "示例片商"
    assert [s.name for s in await _all(repo, Studio)] == ["示例片商"]

    tags, _ = await repo.ensure_user_tags(["想看"])
    assert meta.id and tags[0].id
    await repo.batch_delete_facets(FacetKind.USER_TAG, [tags[0].id])
    assert await _all(repo, UserTag) == []
    await _restore_last(repo)
    assert [t.name for t in await _all(repo, UserTag)] == ["想看"]

"""影片写入后清掉这部片刚换掉、已经没有影片在用的分类实体 (重刮把打码写法换成完整写法等)."""

import pytest
from sqlmodel import col, select

from amane.db.actor_trust_models import ActorTrustedSite
from amane.db.models import (
    Actor,
    ActorAlias,
    ActorUserTag,
    Director,
    Publisher,
    Series,
    SeriesCatalog,
    SeriesCatalogLink,
    Studio,
    Tag,
    UserTag,
)
from amane.db.repo_types import WriteMode
from amane.db.repository import Repository
from amane.enums import ActorGender

MASKED = "業務中にレ●プされても当然"
FULL = "業務中にレイプされても当然"


async def _names(repo: Repository, model: type[Series | Tag | Director | Studio | Publisher | Actor]) -> set[str]:
    async with repo._session() as session:
        return set((await session.exec(select(col(model.name)))).all())


async def _add(repo: Repository, *rows: object) -> None:
    async with repo._write_session() as session:
        session.add_all(rows)
        await session.commit()


@pytest.mark.asyncio(loop_scope="function")
async def test_rescrape_drops_the_replaced_series_entity(repo: Repository) -> None:
    await repo.upsert_metadata("DASS-681", series=MASKED)
    await _add(repo, Series(name="别的空壳"))  # 与这部片无关的孤儿: 只归维护接口清
    await repo.upsert_metadata("DASS-681", series=FULL)
    assert await _names(repo, Series) == {FULL, "别的空壳"}


@pytest.mark.asyncio(loop_scope="function")
async def test_tag_studio_publisher_director_actor_are_pruned(repo: Repository) -> None:
    await repo.upsert_metadata(
        "AAA-001", tags=["旧标签", "留"], directors=["旧导演"], studio="旧商", publisher="旧发", actors=["甲"]
    )
    await repo.upsert_metadata(
        "AAA-001", tags=["留", "新标签"], directors=["新导演"], studio="新商", publisher="新发", actors=["乙"]
    )
    assert await _names(repo, Tag) == {"留", "新标签"}
    assert await _names(repo, Director) == {"新导演"}  # 导演 (fork Q210) 与标签等同样顺手清
    assert await _names(repo, Studio) == {"新商"}
    assert await _names(repo, Publisher) == {"新发"}
    assert await _names(repo, Actor) == {"乙"}  # 演员 (fork): 名单改掉的名字没有资料、别名、用户动过就不留空条目


@pytest.mark.asyncio(loop_scope="function")
async def test_name_still_used_elsewhere_or_touched_by_user_is_kept(repo: Repository) -> None:
    await repo.upsert_metadata("AAA-001", series="共用", tags=["收藏的"])
    await repo.upsert_metadata("AAA-002", series="共用")
    async with repo._write_session() as session:
        tag = (await session.exec(select(Tag).where(col(Tag.name) == "收藏的"))).one()
        tag.is_favorite = True
        session.add(tag)
        await session.commit()
    await repo.upsert_metadata("AAA-001", series="新系列", tags=[])
    assert await _names(repo, Series) == {"共用", "新系列"}
    assert await _names(repo, Tag) == {"收藏的"}


@pytest.mark.asyncio(loop_scope="function")
async def test_series_catalog_link_protects_and_failed_link_goes_with_it(repo: Repository) -> None:
    await repo.upsert_metadata("AAA-001", series="已关联")
    await repo.upsert_metadata("AAA-002", series="解析失败")
    catalog = SeriesCatalog(dmm_series_id="1", name="清单")
    await _add(repo, catalog)
    async with repo._session() as session:
        ids = {s.name: s.id for s in (await session.exec(select(Series))).all() if s.id is not None}
    assert catalog.id is not None
    await _add(
        repo,
        SeriesCatalogLink(series_id=ids["已关联"], catalog_id=catalog.id),
        SeriesCatalogLink(series_id=ids["解析失败"], catalog_id=None, error="x"),
    )
    await repo.upsert_metadata("AAA-001", series="换一")
    await repo.upsert_metadata("AAA-002", series="换二")
    assert await _names(repo, Series) == {"已关联", "换一", "换二"}
    async with repo._session() as session:
        links = (await session.exec(select(col(SeriesCatalogLink.series_id)))).all()
    assert links == [ids["已关联"]]


@pytest.mark.asyncio(loop_scope="function")
async def test_manual_edit_path_prunes_too(repo: Repository) -> None:
    meta = await repo.upsert_metadata("AAA-001", series=MASKED)
    assert meta.id is not None
    await repo.update_metadata(meta.id, mode=WriteMode.MANUAL, series=FULL)
    assert await _names(repo, Series) == {FULL}


@pytest.mark.asyncio(loop_scope="function")
async def test_director_used_elsewhere_or_favorited_is_kept(repo: Repository) -> None:
    await repo.upsert_metadata("AAA-001", directors=["共用", "收藏的", "孤的"])
    await repo.upsert_metadata("AAA-002", directors=["共用"])
    async with repo._write_session() as session:
        director = (await session.exec(select(Director).where(col(Director.name) == "收藏的"))).one()
        director.is_favorite = True
        session.add(director)
        await session.commit()
    await repo.upsert_metadata("AAA-001", directors=["新导演"])
    assert await _names(repo, Director) == {"共用", "收藏的", "新导演"}


# 演员 (fork): 写入后被换掉的演员名, 判定同孤儿清理 (scan_orphans). 每行: 演员的附加状态 -> 换掉后还在不在.
_ACTOR_CASES = [
    pytest.param({}, False, id="只有名字的空条目删掉"),
    pytest.param({"raw": {"javdb": {"name": "x"}}}, True, id="刮到过资料的女演员保留"),
    pytest.param({"image_urls": ["http://x/a.jpg"]}, True, id="有头像保留"),
    pytest.param({"alias": "另一个艺名"}, True, id="有别名保留"),
    pytest.param({"locked_fields": ["birthday"]}, True, id="手动改过保留"),
    pytest.param({"user_tag": True}, True, id="挂了用户标签保留"),
    pytest.param({"trusted": True}, True, id="认定过可信站保留"),
    pytest.param(
        {"gender": ActorGender.MALE, "raw": {"javdb": {"name": "x"}}, "alias": "男别名"},
        False,
        id="男优有资料有别名也删",
    ),
    pytest.param({"gender": ActorGender.MALE, "locked_fields": ["birthday"]}, True, id="男优手动改过保留"),
    pytest.param({"elsewhere": True}, True, id="别的片还在用保留"),
    pytest.param({"alias": "别处写法", "alias_elsewhere": True}, True, id="别名还在别的片名单里保留"),
]


@pytest.mark.parametrize(("state", "kept"), _ACTOR_CASES)
@pytest.mark.asyncio(loop_scope="function")
async def test_dropped_actor_follows_orphan_rules(repo: Repository, state: dict[str, object], kept: bool) -> None:
    await repo.upsert_metadata("AAA-001", actors=["换掉的人", "留下的人"])
    if state.get("elsewhere"):
        await repo.upsert_metadata("AAA-002", actors=["换掉的人"])
    if state.get("alias_elsewhere"):
        await repo.upsert_metadata("AAA-003", actors=[str(state["alias"])])
    async with repo._write_session() as session:
        actor = (await session.exec(select(Actor).where(col(Actor.name) == "换掉的人"))).one()
        assert actor.id is not None
        for column in ("raw", "image_urls", "locked_fields", "gender"):
            if column in state:
                setattr(actor, column, state[column])
        session.add(actor)
        if "alias" in state:
            session.add(ActorAlias(actor_id=actor.id, name=str(state["alias"])))
        if state.get("trusted"):
            session.add(ActorTrustedSite(actor_id=actor.id, site="javdb"))
        if state.get("user_tag"):
            tag = UserTag(name="我的")
            session.add(tag)
            await session.flush()
            assert tag.id is not None
            session.add(ActorUserTag(actor_id=actor.id, user_tag_id=tag.id))
        await session.commit()
    await repo.upsert_metadata("AAA-001", actors=["留下的人"])
    assert ("换掉的人" in await _names(repo, Actor)) is kept
    assert "留下的人" in await _names(repo, Actor)

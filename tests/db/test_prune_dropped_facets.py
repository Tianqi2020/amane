"""影片写入后清掉这部片刚换掉、已经没有影片在用的分类实体 (重刮把打码写法换成完整写法等)."""

import pytest
from sqlmodel import col, select

from amane.db.models import Actor, Director, Publisher, Series, SeriesCatalog, SeriesCatalogLink, Studio, Tag
from amane.db.repo_types import WriteMode
from amane.db.repository import Repository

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
async def test_tag_studio_publisher_director_are_pruned_but_not_actor(repo: Repository) -> None:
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
    assert "甲" in await _names(repo, Actor)  # 演员不在顺手清理范围内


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

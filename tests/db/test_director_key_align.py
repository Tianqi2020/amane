"""写库期导演按比对键归一 (台账 Q210): 全半角、大小写、中点、空格不同的写法沿用库里已有的同键实体."""

from __future__ import annotations

from typing import TYPE_CHECKING, cast

import pytest
from sqlmodel import select

from amane.db.models import Director, Metadata, MetadataDirector

if TYPE_CHECKING:
    from amane.db.repository import Repository

pytestmark = pytest.mark.asyncio


async def _seed(repo: Repository, names_with_films: dict[str, int]) -> None:
    """直接写实体与影片关联 (绕过写库期归一), 造出同键多实体的存量."""
    async with repo._write_session() as session:
        serial = 0
        for name, films in names_with_films.items():
            director = Director(name=name)
            session.add(director)
            await session.flush()
            for _ in range(films):
                serial += 1
                meta = Metadata.model_validate({"number": f"SEED-{serial}", "directors": [name]})
                session.add(meta)
                await session.flush()
                session.add(
                    MetadataDirector(metadata_id=cast(int, meta.id), director_id=cast(int, director.id), position=0)
                )
        await session.commit()


async def _names(repo: Repository) -> set[str]:
    async with repo._session() as session:
        return set((await session.exec(select(Director.name))).all())


@pytest.mark.parametrize(
    ("existing", "incoming", "stored"),
    [
        pytest.param({"［Jo］Style": 1}, "[JO]STYLE", "［Jo］Style", id="全角括号与大小写"),
        pytest.param({"タナカ・ベーコン": 1}, "タナカ·ベーコン", "タナカ・ベーコン", id="中点"),
        pytest.param({"雅 MIYABY": 1}, "雅MIYABY", "雅 MIYABY", id="空格"),
        pytest.param({"K.C.武田": 1}, "KC武田", "K.C.武田", id="句点"),
        pytest.param({"ｱｷﾅｶﾞ": 1}, "ｱｷﾅｶﾞ", "ｱｷﾅｶﾞ", id="同名原样"),
        pytest.param({}, "Brand New", "Brand New", id="没有同键实体"),
        pytest.param({"Foo Bar": 1, "FooBar": 3}, "foo-bar", "FooBar", id="多个同键取影片最多"),
        pytest.param({"Foo Bar": 2, "FooBar": 2}, "foo-bar", "Foo Bar", id="打平取 id 最小"),
        pytest.param({"FOO": 1, "foo": 0}, "foo", "foo", id="已有同名优先于同键"),
    ],
)
async def test_director_aligns_to_existing_entity(
    repo: Repository, existing: dict[str, int], incoming: str, stored: str
) -> None:
    await _seed(repo, existing)
    meta = await repo.upsert_metadata("KEY-1", directors=[incoming])
    assert meta.directors == [stored]
    # 归一后不会新建只差写法的实体.
    assert await _names(repo) == set(existing) | {stored}


async def test_several_spellings_of_one_director_collapse(repo: Repository) -> None:
    await _seed(repo, {"[Jo]Style": 2})
    meta = await repo.upsert_metadata("KEY-2", directors=["［Jo］Style", "[JO]STYLE", "Other"])
    assert meta.directors == ["[Jo]Style", "Other"]
    assert await _names(repo) == {"[Jo]Style", "Other"}

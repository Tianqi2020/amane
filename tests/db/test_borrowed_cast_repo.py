"""(fork) Q340: 总集编收录原片的出演者查询. 名字、番号全是编的."""

from __future__ import annotations

from typing import TYPE_CHECKING

import pytest

from amane.compilation.numbers import number_key
from amane.db.compilation_models import CompilationLink
from amane.enums import ActorGender

if TYPE_CHECKING:
    from amane.db.repository import Repository


@pytest.mark.asyncio
async def test_q340_source_cast_needs_a_stated_link(repo: Repository) -> None:
    films = {
        "ABC-001": ["青空一花"],
        "ABC-002": ["海野二葉", "山川三奈"],  # 两位: 一并给出, 由引擎记待审
        "ABC-003": ["森野四葉"],  # 只是推断的收录关系
        "ABC-004": ["緑川五月"],  # 用户去掉的
    }
    ids = {}
    for number, actors in films.items():
        meta = await repo.upsert_metadata(number=number, actors=actors, actor_genders={"x": ActorGender.MALE})
        ids[number] = meta.id
    async with repo._write_session() as session:
        for number in films:
            session.add(
                CompilationLink(
                    compilation_key=number_key("SOU-001"),
                    compilation_number="SOU-001",
                    source_key=number,
                    source_number=number,
                    source_id=ids[number],
                    level="inferred" if number == "ABC-003" else "stated",
                    removed=number == "ABC-004",
                )
            )
        await session.commit()
    query = getattr(repo, "get_compilation_source_cast", None)
    assert query is not None
    assert await query("SOU-001") == [("ABC-001", ["青空一花"]), ("ABC-002", ["海野二葉", "山川三奈"])]

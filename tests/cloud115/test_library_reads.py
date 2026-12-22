"""片库对照表的读法: 115 页在盘点时每几秒取一次, 不能读整行 (``raw`` 很大)."""

from __future__ import annotations

from datetime import UTC, datetime
from typing import TYPE_CHECKING, Any

import pytest
from sqlalchemy import event, text

from amane.db.models import Metadata
from amane.db.repos.cloud115 import LibraryFilm
from amane.parsing.file_info import ContentType

if TYPE_CHECKING:
    from amane.db.repository import Repository


@pytest.mark.asyncio
async def test_library_films_uses_indexes_only(repo: Repository) -> None:
    async with repo._session() as session:
        session.add_all(
            [
                Metadata(
                    number="ABC-001",
                    content_type=ContentType.CENSORED,
                    series=" 某系列 ",
                    studio="某片商",
                    raw={"site": {"text": "x" * 5000}},
                ),
                Metadata(
                    number="ABC-001", variant="2", content_type=ContentType.CENSORED, discarded_at=datetime.now(UTC)
                ),
                Metadata(number="FC2-1234567", content_type=ContentType.FC2, studio="卖家"),
            ]
        )
        await session.commit()

    statements: list[str] = []

    def record(_conn: Any, _cursor: Any, statement: str, *_rest: Any) -> None:
        if statement.startswith("SELECT"):
            statements.append(statement)

    engine = repo._engine.sync_engine
    event.listen(engine, "before_cursor_execute", record)
    try:
        films = await repo.cloud115_library_films()
    finally:
        event.remove(engine, "before_cursor_execute", record)

    found = {film.metadata_id: film for group in films.values() for film in group}
    assert sorted(len(group) for group in films.values()) == [1, 2]
    assert found == {
        1: LibraryFilm(1, "ABC-001", False, ContentType.CENSORED, "某系列", "某片商"),
        2: LibraryFilm(2, "ABC-001", True, ContentType.CENSORED, ""),
        3: LibraryFilm(3, "FC2-1234567", False, ContentType.FC2, "", "卖家"),
    }
    assert statements
    async with repo._session() as session:
        connection = await session.connection()
        for statement in statements:
            rows = (await connection.execute(text("EXPLAIN QUERY PLAN " + statement))).all()
            assert all("USING COVERING INDEX" in row[3] for row in rows), (statement, rows)

"""(fork) 落盘前推演查库的次数不随影片数涨 (逐部查时几万部要好几秒)."""

from pathlib import Path
from typing import TYPE_CHECKING

import pytest
from sqlalchemy import event
from sqlalchemy.engine import Engine

from amane.config import HotSettings, NfoConfig
from amane.handlers.organize_preflight import OrganizeGate, organize_preflight

if TYPE_CHECKING:
    from amane.db.repository import Repository

pytestmark = pytest.mark.asyncio(loop_scope="function")


async def test_queries_do_not_grow_with_films(repo: Repository, tmp_path: Path) -> None:
    root = tmp_path / "lib"
    library = await repo.create_library(
        name="lib", path=str(root), video_template="{actor}/{number}{ext}", write_nfo=False, copy_resources=[]
    )
    lib_id = library.id
    assert lib_id is not None
    hot = HotSettings(nfo=NfoConfig(duplicate_check=True))
    added = 0

    async def queries(films: int) -> int:
        nonlocal added
        for i in range(added, films):
            # 两个文件 (查重要看) 且没有演员 (缺资料要看整行)
            meta = await repo.upsert_metadata(f"AAA-{i:03}", title="t")
            for part in ("a", "b"):
                await repo.create_media_file(
                    library_id=lib_id, path=str(root / part / f"AAA-{i:03}.mp4"), metadata_id=meta.id
                )
        added = films
        seen: list[str] = []

        def count(conn: object, cursor: object, statement: str, *args: object) -> None:
            seen.append(statement)

        event.listen(Engine, "before_cursor_execute", count)
        try:
            hits = await organize_preflight(repo, hot)
        finally:
            event.remove(Engine, "before_cursor_execute", count)
        assert {h.gate for h in hits} == {OrganizeGate.DUPLICATE, OrganizeGate.MISSING_FIELDS}
        assert len({h.metadata_id for h in hits}) == films
        return len(seen)

    few = await queries(3)
    assert await queries(12) == few

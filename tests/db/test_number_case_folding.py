"""(fork, Q416) 番号比较不经 SQLite 只折 ASCII 的 ``lower()`` / ``upper()``: 全角字母番号要对得上."""

from __future__ import annotations

import re
from pathlib import Path
from typing import TYPE_CHECKING

import pytest

from amane.db.models import DiscardPack, Metadata

if TYPE_CHECKING:
    from amane.db.repository import Repository

_REPOS = Path(__file__).parents[2] / "src" / "amane" / "db" / "repos"
_LEFT = {"series_unlisted.py"}
"""番号列对番号列的联表, 逐行回调 Python 太慢, 两边都是采集来的半角番号."""


async def _discarded(repo: Repository, number: str) -> int:
    meta = await repo.upsert_metadata(number=number)
    assert meta.id is not None
    async with repo._write_session() as session:
        row = await session.get(Metadata, meta.id)
        assert row is not None
        row.discarded_at = row.created_at
        session.add(row)
        session.add(DiscardPack(number=number, kind="video", path=f"/u/{number}.rar", size=7))
        await session.commit()
    return meta.id


@pytest.mark.asyncio
@pytest.mark.parametrize("asked", ["ＡＢＣ-123", "ａｂｃ-123"])
async def test_discard_packs_match_fullwidth_numbers(repo: Repository, asked: str) -> None:
    metadata_id = await _discarded(repo, "ＡＢＣ-123")

    assert [pack.number for pack in await repo.discard_packs_of(asked, "")] == ["ＡＢＣ-123"]
    assert [(film.metadata_id, film.size) for film in await repo.unsent_discards()] == [(metadata_id, 7)]


@pytest.mark.asyncio
async def test_runtimes_match_fullwidth_numbers(repo: Repository) -> None:
    await repo.upsert_metadata(number="ＡＢＣ-123", runtime=90)

    assert await repo.cloud115_runtimes("ａｂｃ123") == [("ＡＢＣ-123", 90)]


def test_number_columns_are_not_folded_by_sqlite_ascii_functions() -> None:
    pattern = re.compile(r"func\.(lower|upper)\([^\n]*\.number\b")
    found = [
        f"{path.name}:{index}"
        for path in sorted(_REPOS.glob("*.py"))
        if path.name not in _LEFT
        for index, line in enumerate(path.read_text(encoding="utf-8").splitlines(), 1)
        if pattern.search(line)
    ]
    assert found == []

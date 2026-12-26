"""(fork) 原版核实表同步: 只对会变的行取对象以后, 全表结果与逐行取对象的原写法相同."""

from __future__ import annotations

from datetime import UTC, datetime
from typing import TYPE_CHECKING, Any

import pytest
from sqlalchemy import event
from sqlmodel import select

from amane.db.cloud115_models import (
    Cloud115Original,
    Cloud115OriginalProblem,
    Cloud115OriginalStatus,
    Cloud115OriginalStep,
)
from amane.db.repos import cloud115_originals as module
from amane.db.repos.cloud115_originals import OriginalSeed

if TYPE_CHECKING:
    from collections.abc import Sequence

    from amane.db.repository import Repository

pytestmark = pytest.mark.asyncio(loop_scope="function")

_P = Cloud115OriginalProblem
_S = Cloud115OriginalStatus
_T = Cloud115OriginalStep


def _seed(source_id: str, **changes: Any) -> OriginalSeed:
    values: dict[str, Any] = {
        "source_id": source_id,
        "number": "ZZT-001",
        "match_key": "zzt001",
        "cd": None,
        "version": "DMM",
        "version_folder": "DMM-原版",
        "origin": f"/a/{source_id}",
        "path": f"/b/{source_id}",
        "size": 10,
        "packing": "bare",
        "sources": [{"id": source_id, "size": 10, "sha1": "A", "name": "x.mp4"}],
    }
    return OriginalSeed(**{**values, **changes})


def _sources(source_id: str, **changes: Any) -> list[dict[str, object]]:
    return [{"id": source_id, "size": 10, "sha1": "A", "name": "x.mp4", **changes}]


# (名字, 现有行的改动 (None = 没有这行), 挑选结果的改动 (None = 不再挑中))
CASES: list[tuple[str, dict[str, Any] | None, dict[str, Any] | None]] = [
    ("same", {}, {}),
    ("same-working-kept", {"status": _S.WORKING, "step": _T.DOWNLOADED}, {"size": 11}),
    ("new", None, {}),
    ("new-flagged", None, {"problem": _P.NO_NUMBER, "detail": "d"}),
    ("verified-back", {"status": _S.VERIFIED, "step": _T.SWAPPED}, {}),
    ("packed-back", {"status": _S.PACKED, "step": _T.SWAPPED, "pack_name": "p"}, {"size": 11}),
    ("verified-gone", {"status": _S.VERIFIED, "step": _T.SWAPPED}, None),
    ("ignored-same", {"status": _S.IGNORED}, {}),
    ("ignored-changed", {"status": _S.IGNORED}, {"path": "/c"}),
    ("working-gone", {"status": _S.WORKING}, None),
    ("placed-gone", {"status": _S.PENDING, "step": _T.PLACED}, None),
    ("placed-changed", {"status": _S.PROBLEM, "step": _T.PLACED}, {"size": 11}),
    ("pending-gone", {}, None),
    ("problem-gone", {"status": _S.PROBLEM, "problem": _P.BAD_ARCHIVE}, None),
    ("number-changed", {"status": _S.PROBLEM, "problem": _P.BAD_ARCHIVE, "duration_s": 5}, {"match_key": "zzt002"}),
    ("content-changed", {"duration_s": 5, "codec": "h264"}, {"sources": _sources("content-changed", sha1="B")}),
    ("moved-only", {"duration_s": 5}, {"sources": _sources("moved-only", name="y.mp4"), "path": "/c"}),
    ("renamed-source-only", {"duration_s": 5}, {"sources": _sources("renamed-source-only", name="y.mp4")}),
    ("cd-changed", {}, {"cd": 2}),
    ("picked-changed", {}, {"number_picked": True}),
    ("flag", {}, {"problem": _P.MISSING_VOLUME, "detail": "d"}),
    ("flag-accepted", {"accepted": [_P.MISSING_VOLUME.value]}, {"problem": _P.MISSING_VOLUME}),
    ("flag-on-problem", {"status": _S.PROBLEM, "problem": _P.BAD_ARCHIVE}, {"problem": _P.MISSING_VOLUME}),
    ("reset-then-flag", {"status": _S.PROBLEM, "problem": _P.BAD_ARCHIVE}, {"match_key": "q", "problem": _P.NO_VIDEO}),
]


async def _fill(repo: Repository) -> list[OriginalSeed]:
    stamp = datetime(2020, 1, 1, tzinfo=UTC)
    async with repo._session() as session:
        for name, row, _ in CASES:
            if row is not None:
                base = module._values(_seed(name))
                session.add(Cloud115Original.model_validate({"source_id": name, **base, **row, "updated_at": stamp}))
                await session.flush()
        await session.commit()
    return [_seed(name, **seed) for name, _, seed in CASES if seed is not None]


async def _original_sync(repo: Repository, seeds: Sequence[OriginalSeed]) -> None:
    """改动前的实现 (逐行取 ORM 对象), 作对照."""
    by_id = {seed.source_id: seed for seed in seeds}
    now = datetime.now(UTC)
    async with repo._write_session() as session:
        rows = (await session.exec(select(Cloud115Original))).all()
        for row in rows:
            seed = by_id.pop(row.source_id, None)
            if seed is not None and row.status in module._FINISHED:
                row.status, row.step, row.detail = _S.IGNORED, _T.UPLOADED, "换包撤销过"
                row.sqlmodel_update({**module._values(seed), "updated_at": now})
                session.add(row)
                continue
            if row.status not in module._REPLACEABLE or row.step == _T.PLACED:
                continue
            if seed is None:
                await session.delete(row)
                continue
            if row.match_key != seed.match_key or module._contents(row.sources) != module._contents(seed.sources):
                row.sqlmodel_update({**module._BLANK})
            values = module._values(seed)
            if row.model_dump(include=set(values)) != values:
                row.sqlmodel_update({**values, "updated_at": now})
            module._flag(row, seed)
            session.add(row)
        for seed in by_id.values():
            row = Cloud115Original.model_validate({"source_id": seed.source_id, **module._values(seed)})
            module._flag(row, seed)
            session.add(row)
        await session.commit()


async def _table(repo: Repository) -> list[dict[str, object]]:
    """全表; 时间戳每次跑都不同, 只留「动没动过」."""
    async with repo._session() as session:
        rows = (await session.exec(select(Cloud115Original).order_by(Cloud115Original.source_id))).all()
    out = []
    for row in rows:
        data = row.model_dump(exclude={"id", "created_at", "updated_at"})
        data["touched"] = row.updated_at.year != 2020
        out.append(data)
    return out


async def _clear(repo: Repository) -> None:
    async with repo._session() as session:
        for row in (await session.exec(select(Cloud115Original))).all():
            await session.delete(row)
        await session.commit()


def _record(repo: Repository) -> tuple[list[str], Any]:
    statements: list[str] = []

    def record(_conn: Any, _cursor: Any, statement: str, *_rest: Any) -> None:
        statements.append(statement.split()[0].upper())

    event.listen(repo._engine.sync_engine, "before_cursor_execute", record)
    return statements, record


async def test_whole_table_matches_the_original_implementation(repo: Repository) -> None:
    await _original_sync(repo, await _fill(repo))
    expected = await _table(repo)
    await _clear(repo)

    await repo.cloud115_sync_originals(await _fill(repo))

    assert await _table(repo) == expected
    assert {row["source_id"] for row in expected} >= {"new", "working-gone", "placed-gone", "verified-gone"}
    assert "pending-gone" not in {row["source_id"] for row in expected}


async def test_nothing_changed_means_no_writes(repo: Repository) -> None:
    seeds = await _fill(repo)
    await repo.cloud115_sync_originals(seeds)
    # 换包撤销过的第一次标成「不再管」, 之后就不变了.
    before = await _table(repo)
    statements, listener = _record(repo)
    try:
        await repo.cloud115_sync_originals(seeds)
    finally:
        event.remove(repo._engine.sync_engine, "before_cursor_execute", listener)

    assert await _table(repo) == before
    assert not {"UPDATE", "INSERT", "DELETE"} & set(statements)


async def test_a_part_keeps_its_number_after_the_others_are_done(repo: Repository) -> None:
    await repo.cloud115_sync_originals([_seed("2", cd=2)])
    await repo.cloud115_sync_originals([_seed("2", cd=None)])
    [row] = await repo.cloud115_film_originals("zzt001")
    assert row.cd == 2
    await repo.cloud115_sync_originals([_seed("2", cd=None, sources=_sources("2", sha1="B"))])
    [row] = await repo.cloud115_film_originals("zzt001")
    assert row.cd is None

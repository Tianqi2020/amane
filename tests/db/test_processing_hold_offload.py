"""(fork) 暂停名单的整库比对: 放到线程以后结果与原来逐条相同、读不出照旧抛异常、比对期间事件循环不停."""

from __future__ import annotations

import asyncio
import threading
from pathlib import Path
from typing import TYPE_CHECKING, Any

import pytest
import pytest_asyncio
from sqlalchemy.exc import OperationalError
from sqlmodel import col, select

from amane.db.holds import (
    ProcessingHoldUnavailable,
    match_keys,
    path_numbers,
    paths_touch_holds,
    touches,
)
from amane.db.models import Library, MediaFile, Metadata
from amane.db.processing_hold_models import ProcessingHold
from amane.db.repos import HoldEntry, processing_holds
from amane.parsing.file_info import ContentType

if TYPE_CHECKING:
    from amane.db.repository import Repository

pytestmark = pytest.mark.asyncio(loop_scope="function")

FILMS = [
    "ZZT-901",
    "zzt-902",
    "ＺＺＴ－９０３",
    "259ZZT-904",
    "FC2-PPV-1234567",
    "Zzstudio.24.01.05",
    "ZZT-905-C",
    "ZZT-906",
    "ZZQ-001",
    "ZZQ-002",
]
FILES: list[tuple[str | None, str, str | None]] = [
    ("ZZT-901", "D:/a/ZZT-901.mp4", "ZZT-901"),
    (None, "D:/a/zzt902/cd1.mp4", None),
    (None, "D:/a/zzt-906/other/plain.mp4", None),
    (None, "D:/a/ＺＺＴ９０３_4K.mp4", None),
    (None, "D:/欧美/zzstudio.24.01.05.name.mp4", None),
    (None, "D:/a/FC2PPV-1234567-cd2.mp4", None),
    (None, "D:/a/folder/ZZQ-001.mp4", "ZZQ-001"),
    (None, "D:/a/folder/unrelated.mp4", None),
    ("ZZQ-002", "D:/b/x.mp4", "ZZT-904"),
    (None, "D:/c/hhd800.com@ZZT-905ch.mp4", "ZZQ-002"),
    (None, "D:/d/clean.mp4", "ZZQ-002"),
]
MARKS = ["zzt901", "ZZT 902", "ZZT-00903", "ZZT-904", "FC2-1234567", "zzstudio.24.01.05", "ZZT-905", "ZZT-906"]
PATHS = [path for _, path, _ in FILES] + ["D:/a/folder/poster.jpg", "D:/a/ZZT-901/thumb.jpg", "D:/d/x.nfo", "E:/n.jpg"]
QUERIES = ["ZZT-901", "zzq001", "NOPE-1", "ZZQ-777", "FC2-7654321", "  ", "ZZT-906"]


@pytest_asyncio.fixture
async def seeded(repo: Repository) -> Repository:
    async with repo._session() as session:
        films = [Metadata(number=n, content_type=ContentType.CENSORED, title=f"title {n}") for n in FILMS]
        session.add_all(films)
        session.add(Library(id=1, name="t", path="D:/"))
        await session.commit()
        by_number = {n: (await session.exec(select(Metadata.id).where(Metadata.number == n))).one() for n in FILMS}
        session.add_all(
            MediaFile(library_id=1, path=path, path_key=path, number=number, metadata_id=by_number.get(film or ""))
            for number, path, film in FILES
        )
        await session.commit()
    await repo.initialize_processing_holds()
    await repo.add_processing_holds([HoldEntry(n) for n in MARKS])
    return repo


async def _rows(repo: Repository) -> tuple[list[Any], list[Any]]:
    async with repo._session() as session:
        films = (await session.exec(select(Metadata.id, Metadata.number))).all()
        files = (
            await session.exec(
                select(MediaFile.id, MediaFile.number, MediaFile.path, Metadata.number).join(
                    Metadata, col(Metadata.id) == col(MediaFile.metadata_id), isouter=True
                )
            )
        ).all()
    return list(films), list(files)


def _file_touches(path: str, keys: frozenset[str]) -> bool:
    file = Path(path)
    return paths_touch_holds([f"{file.parent.name}/{file.name}"], keys)


async def test_same_results_as_row_by_row_matching(seeded: Repository) -> None:
    """对照: 逐行比对的原写法."""
    films, files = await _rows(seeded)
    keys = await seeded.processing_hold_keys()
    film_ids = [i for i, number in films if touches(number, keys)]
    media_ids = {
        i
        for i, number, path, film in files
        if touches(number, keys) or touches(film, keys) or _file_touches(path, keys)
    }
    held_dirs = {
        str(Path(path).parent).casefold()
        for _, number, path, film in files
        if touches(number, keys) or touches(film, keys) or _file_touches(path, keys)
    }
    known: set[str] = set()
    for _, number in films:
        known |= match_keys(number)
    for _, number, path, _ in files:
        for candidate in (number, *path_numbers(Path(path).name)):
            if candidate:
                known |= match_keys(candidate)

    assert film_ids and media_ids
    assert sorted(f.id or 0 for f in await seeded.held_films()) == sorted(film_ids)
    assert await seeded.held_media_ids([f[0] for f in files]) == media_ids
    assert await seeded.held_paths(PATHS) == {
        raw for raw in PATHS if str(Path(raw).parent).casefold() in held_dirs or paths_touch_holds([raw], keys)
    }
    assert await seeded.marked_metadata_ids() == film_ids
    assert await seeded.unmatched_numbers(QUERIES) == [n for n in QUERIES if match_keys(n).isdisjoint(known)]
    for mark in [*MARKS, "NOPE-1"]:
        released = match_keys(mark)
        assert await seeded.released_metadata_ids(mark) == [
            i for i, n in films if touches(n, released) and not touches(n, keys)
        ]
    async with seeded._session() as session:
        row = (await session.exec(select(ProcessingHold).where(ProcessingHold.number == "zzt901"))).one()
    assert row.id is not None
    await seeded.release_processing_hold(row.id, "核对过")
    assert await seeded.released_metadata_ids("ZZT-901") == [i for i, n in films if n == "ZZT-901"]


CALLS = {
    "_touching_ids": lambda repo: repo.held_films(),
    "_held_media": lambda repo: repo.held_media_ids(range(1, 20)),
    "_held_paths": lambda repo: repo.held_paths(PATHS),
    "_unmatched": lambda repo: repo.unmatched_numbers(QUERIES),
    "_released_ids": lambda repo: repo.released_metadata_ids("ZZT-901"),
}


@pytest.mark.parametrize("helper", [*CALLS, "marked"])
async def test_event_loop_keeps_running_while_matching(
    seeded: Repository, monkeypatch: pytest.MonkeyPatch, helper: str
) -> None:
    name = "_touching_ids" if helper == "marked" else helper
    real = getattr(processing_holds, name)
    started, release = threading.Event(), threading.Event()
    released: list[bool] = []

    def slow(*args: Any) -> Any:
        started.set()
        released.append(release.wait(5))
        return real(*args)

    monkeypatch.setattr(processing_holds, name, slow)
    call = seeded.marked_metadata_ids() if helper == "marked" else CALLS[helper](seeded)
    task = asyncio.create_task(call)
    while not started.is_set() and not task.done():
        await asyncio.sleep(0.01)
    release.set()
    await task
    assert released == [True], "比对跑在事件循环上: 放行信号送不进去"


@pytest.mark.parametrize("helper", CALLS)
@pytest.mark.parametrize(
    ("error", "raised"),
    [
        (OSError("boom"), ProcessingHoldUnavailable),
        (OperationalError("s", {}, Exception()), ProcessingHoldUnavailable),
        (ValueError("boom"), ValueError),
    ],
)
async def test_a_failing_match_never_answers(
    seeded: Repository, monkeypatch: pytest.MonkeyPatch, helper: str, error: Exception, raised: type[Exception]
) -> None:
    def broken(*args: Any) -> Any:
        raise error

    monkeypatch.setattr(processing_holds, helper, broken)
    with pytest.raises(raised):
        await CALLS[helper](seeded)

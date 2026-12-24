"""标称片长从哪里来, 以及换好以后补核."""

from __future__ import annotations

from contextlib import asynccontextmanager
from dataclasses import dataclass, field
from typing import TYPE_CHECKING

import pytest
import pytest_asyncio

from amane.cloud115.repack.inspect import DurationRule, Nominal
from amane.cloud115.repack.runtimes import FilmRuntimes, recheck_durations
from amane.crawlers.r18dev import R18Database
from amane.db.cloud115_models import Cloud115OriginalProblem, Cloud115OriginalStatus
from amane.db.models import Metadata

from .bench import CONFIG, VIDEO, Bench, archive

if TYPE_CHECKING:
    from collections.abc import AsyncGenerator, Mapping
    from pathlib import Path

    from amane.db.repository import Repository

RULE = DurationRule(10, 5)


@dataclass
class _Rows:
    rows: list[dict[str, object]]

    def mappings(self) -> _Rows:
        return self

    def all(self) -> list[dict[str, object]]:
        return self.rows


@dataclass
class _Session:
    films: Mapping[str, list[int | None]]

    async def execute(self, _stmt: object, params: Mapping[str, str]) -> _Rows:
        return _Rows([{"runtime_mins": minutes} for minutes in self.films.get(params["number"], [])])


@dataclass
class Mirror(R18Database):
    """只答片长的 r18.dev 数据库."""

    films: Mapping[str, list[int | None]] = field(default_factory=dict)
    down: bool = False

    @asynccontextmanager
    async def session(self) -> AsyncGenerator[_Session]:  # type: ignore[override]
        if self.down:
            raise ConnectionError("没开")
        yield _Session(self.films)


async def _library(repo: Repository, films: Mapping[str, int | None]) -> None:
    async with repo._session() as session:
        session.add_all([Metadata(number=number, runtime=runtime) for number, runtime in films.items()])
        await session.commit()


@pytest.mark.parametrize(
    ("number", "expected"),
    [
        pytest.param("ABC-001", Nominal((120,)), id="番号相同"),
        pytest.param("24ABC-001", Nominal((120,)), id="片库里没写系列代码"),
        pytest.param("MIUM-123", Nominal((60, 70)), id="片库里写了, 有两部"),
        pytest.param("300MIUM-123", Nominal((60,)), id="写了系列代码的只认那一部"),
        pytest.param("ZABC-001", Nominal((), "r18.dev "), id="只有末尾相同的是另一部"),
        pytest.param("DEF-001", Nominal((90, 95), "r18.dev "), id="片库里有这部但没片长"),
        pytest.param("GHI-001", Nominal((80,), "r18.dev "), id="片库里没有"),
        pytest.param("24GHI-001", Nominal((), "r18.dev "), id="r18.dev 不猜系列代码"),
        pytest.param("A_C-001", Nominal((), "r18.dev "), id="番号里的下划线不是通配符"),
    ],
)
@pytest.mark.asyncio
async def test_where_the_length_comes_from(repo: Repository, number: str, expected: Nominal) -> None:
    await _library(repo, {"ABC-001": 120, "300MIUM-123": 60, "200MIUM-123": 70, "DEF-001": None})
    mirror = Mirror({"ABC-001": [1], "DEF-001": [95, None, 0, 90, 95], "GHI-001": [80]})
    found = await FilmRuntimes(repo, lambda: mirror)(number)
    assert (sorted(found.minutes), found.source) == (sorted(expected.minutes), expected.source)


@pytest.mark.parametrize("mirror", [None, Mirror(down=True)], ids=["没设置", "连不上"])
@pytest.mark.asyncio
async def test_without_the_mirror_there_is_nothing_to_compare(repo: Repository, mirror: Mirror | None) -> None:
    assert (await FilmRuntimes(repo, lambda: mirror)("GHI-001")).minutes == ()


@pytest_asyncio.fixture
async def bench(repo: Repository, fake_rar: str, tmp_path: Path, holds_ready: None) -> Bench:
    return Bench(repo, fake_rar, tmp_path / "work")


@pytest.mark.asyncio
async def test_length_from_the_mirror_stops_a_wrong_film(bench: Bench) -> None:
    bench.mirror = Mirror({"ABC-001": [120]})
    bench.courier.put("/片/ABC-001.rar", archive({"ABC-001.mp4": VIDEO}))
    await bench.scan()
    row = await bench.process(await bench.only())
    assert row.problem == Cloud115OriginalProblem.DURATION_MISMATCH and "r18.dev 是 120 分钟" in (row.detail or "")


@pytest.mark.parametrize(
    ("runtime", "checked", "said"), [(1, True, None), (120, False, "片库是 120 分钟")], ids=["相符", "不符"]
)
@pytest.mark.asyncio
async def test_finished_packs_are_compared_once_the_library_knows_the_film(
    bench: Bench, runtime: int, checked: bool, said: str | None
) -> None:
    bench.courier.put("/片/ABC-001.rar", archive({"ABC-001.mp4": VIDEO}))
    await bench.scan()
    row = await bench.process(await bench.only())
    assert (row.status, row.duration_checked, row.detail) == (Cloud115OriginalStatus.VERIFIED, False, None)
    runtimes = FilmRuntimes(bench.repo, lambda: None)
    assert await recheck_durations(bench.repo, runtimes, RULE, CONFIG.video_extensions) == 0

    await _library(bench.repo, {"ABC-001": runtime})
    assert await recheck_durations(bench.repo, runtimes, RULE, CONFIG.video_extensions) == int(checked)
    assert row.id is not None
    after = await bench.repo.cloud115_original(row.id)
    assert after is not None and (after.status, after.duration_checked) == (Cloud115OriginalStatus.VERIFIED, checked)
    assert said in (after.detail or "") if said else after.detail is None


@pytest.mark.asyncio
async def test_finished_pack_is_compared_under_the_number_the_user_gave_it(bench: Bench) -> None:
    bench.courier.put("/片/104ABC-001.rar", archive({"104ABC-001.mp4": VIDEO}))
    await bench.scan()
    row = await bench.process(await bench.only())
    assert row.id is not None and row.remote_id is not None and row.duration_checked is False
    runtimes = FilmRuntimes(bench.repo, lambda: Mirror({"ABC-001": [1]}))
    assert await recheck_durations(bench.repo, runtimes, RULE, CONFIG.video_extensions) == 0

    await bench.repo.cloud115_annotate(row.remote_id, manual_number="ABC-001")
    assert await recheck_durations(bench.repo, runtimes, RULE, CONFIG.video_extensions) == 1

"""同一片商的同名系列 (DMM 开了两个系列 ID) 并进一张清单; 配信行没挂系列时用通販行的. 镜像用内存 SQLite 代替."""

from collections.abc import AsyncIterator
from contextlib import asynccontextmanager
from typing import Any
from unittest.mock import AsyncMock, MagicMock

import pytest
import pytest_asyncio
from sqlalchemy import text
from sqlalchemy.ext.asyncio import AsyncEngine, AsyncSession, create_async_engine

from amane.crawlers.models import SeriesWork
from amane.crawlers.r18dev import R18Database, R18Repository
from amane.crawlers.r18dev.models import R18Named
from amane.crawlers.series import SeriesCatalogSource, SeriesLookupError
from amane.crawlers.series_twins import named_same, twin_works
from amane.crawlers.sites.dmm import DmmCrawler

_WORK_COLUMNS = (
    "content_id, service_code, dvd_id, title_ja, title_en, release_date, jacket_thumb_url, jacket_full_url, "
    "gallery_full_first, gallery_full_last, gallery_thumb_first, gallery_thumb_last, maker_id, series_id"
)
# 系列 1 与 2 同名, 都是片商 10 的; 3 同名但是片商 20 的, 其中混有片商 10 的一部; 4 是另一个系列; 5 没有哪家片商过半;
# 6 是 7 的打码写法; 8 没有日文名.
_SERIES = {1: "甲シリーズ", 2: "甲シリーズ", 3: "甲シリーズ", 4: "乙シリーズ", 5: "丙シリーズ", 6: "丁●ズ", 7: "丁ーズ"}
_VIDEOS = [
    ("ABC-001", 10, 1),
    ("ABC-002", 10, 1),
    ("ABC-003", 10, 2),
    ("XYZ-001", 20, 3),
    ("XYZ-002", 20, 3),
    ("ABC-004", 10, 3),
    ("ABC-005", 10, 4),
    ("ABC-006", 10, 5),
    ("XYZ-003", 20, 5),
    ("ABC-007", 10, 6),
    ("ABC-008", 10, 7),
    ("ABC-009", 10, 8),
]


@pytest_asyncio.fixture
async def mirror() -> AsyncIterator[AsyncEngine]:
    engine = create_async_engine("sqlite+aiosqlite://")
    async with engine.begin() as connection:
        await connection.execute(text(f"CREATE TABLE derived_video ({_WORK_COLUMNS})"))
        await connection.execute(text("CREATE TABLE derived_series (id, name_en, name_ja)"))
        for series_id, name in _SERIES.items():
            await connection.execute(
                text("INSERT INTO derived_series VALUES (:id, NULL, :name)"), {"id": series_id, "name": name}
            )
        await connection.execute(text("INSERT INTO derived_series VALUES (8, 'EN', NULL)"))
        for number, maker, series_id in _VIDEOS:
            await connection.execute(
                text(
                    "INSERT INTO derived_video (content_id, dvd_id, service_code, maker_id, series_id) "
                    "VALUES (:cid, :number, 'digital', :maker, :series)"
                ),
                {"cid": number.lower().replace("-", "00"), "number": number, "maker": maker, "series": series_id},
            )
    yield engine
    await engine.dispose()


@pytest.fixture(autouse=True)
def _no_cast(monkeypatch: pytest.MonkeyPatch) -> None:
    """演员查询用 PostgreSQL 的数组语法, 与这里要测的无关."""
    monkeypatch.setattr(R18Repository, "_series_actresses", AsyncMock(return_value={}))


@pytest.mark.parametrize(
    ("listed", "series", "expected"),
    [
        ("甲シリーズ", "甲シリーズ", True),
        ("ＡＢ シリーズ", "ab シリーズ", True),
        ("甲●リーズ", "甲シリーズ", True),
        ("甲シリーズ", "甲●リーズ", False),
        ("●●●リーズ", "甲シリズズ", False),
        ("○シリーズ", "甲シリーズ", False),
        ("●●●ーズ", "甲シリーズ", False),
        ("甲シリーズ", "乙シリーズ", False),
        ("", "", False),
        ("", "甲シリーズ", False),
    ],
)
def test_named_same(listed: str, series: str, expected: bool) -> None:
    assert named_same(listed, series) is expected


@pytest.mark.asyncio
@pytest.mark.parametrize(
    ("series_id", "expected"),
    [
        pytest.param(1, ["ABC-003", "ABC-004"], id="same-maker-twins-only-that-maker"),
        pytest.param(3, [], id="other-maker-has-no-twin"),
        pytest.param(4, [], id="no-same-name"),
        pytest.param(5, [], id="no-main-maker"),
        pytest.param(6, ["ABC-008"], id="masked-side"),
        pytest.param(7, ["ABC-007"], id="unmasked-side"),
        pytest.param(8, [], id="no-japanese-name"),
        pytest.param(99, [], id="unknown-series"),
    ],
)
async def test_twin_works(mirror: AsyncEngine, series_id: int, expected: list[str]) -> None:
    async with AsyncSession(mirror) as session:
        works = await twin_works(R18Repository(session), series_id)
    assert sorted(work.dvd_id or "" for work in works) == expected


@pytest.mark.asyncio
@pytest.mark.parametrize("twin_fails", [False, True])
async def test_list_works_includes_the_twin_and_dmm_wins(
    mirror: AsyncEngine, monkeypatch: pytest.MonkeyPatch, twin_fails: bool
) -> None:
    if twin_fails:
        monkeypatch.setattr(R18Repository, "main_maker", AsyncMock(side_effect=TimeoutError))

    @asynccontextmanager
    async def _session() -> AsyncIterator[AsyncSession]:
        async with AsyncSession(mirror) as session:
            yield session

    database = MagicMock(spec=R18Database)
    database.session.side_effect = _session
    dmm = AsyncMock(spec=DmmCrawler)
    dmm.series_works.return_value = [SeriesWork(number="ABC-003", title="DMM"), SeriesWork(number="ABC-010")]

    source = SeriesCatalogSource(dmm, database)
    if twin_fails:  # (fork) 同名系列没查成要报给调用方, 已取到的作品随错误带出
        with pytest.raises(SeriesLookupError) as failed:
            await source.list_works("1")
        listed = failed.value.works
    else:
        listed = await source.list_works("1")
    works = {work.number: work for work in listed}

    twin = [] if twin_fails else ["ABC-004"]
    assert sorted(works) == ["ABC-001", "ABC-002", "ABC-003", *twin, "ABC-010"]
    assert works["ABC-003"].title == "DMM"
    dmm.series_works.assert_awaited_once_with("1")


@pytest.mark.asyncio
@pytest.mark.parametrize(
    ("digital", "mono", "expected"),
    [(5, 6, 5), (None, 6, 6), (5, None, 5), (None, None, None), (None, "no-mono-row", None)],
)
async def test_series_falls_back_to_the_retail_row(
    monkeypatch: pytest.MonkeyPatch, digital: int | None, mono: int | str | None, expected: int | None
) -> None:
    async def _named(_self: R18Repository, table: str, entity_id: int | None) -> R18Named | None:
        return R18Named(id=entity_id) if table == "derived_series" and entity_id is not None else None

    monkeypatch.setattr(R18Repository, "_get_named", _named)
    for name in ("_actresses", "_actors", "_directors", "_categories"):
        monkeypatch.setattr(R18Repository, name, AsyncMock(return_value=[]))
    monkeypatch.setattr(R18Repository, "_trailer", AsyncMock(return_value=None))
    row: dict[str, Any] = {"content_id": "abc00001", "service_code": "digital", "series_id": digital}
    mono_row = None if mono == "no-mono-row" else {"content_id": "abc001", "service_code": "mono", "series_id": mono}

    detail = await R18Repository(MagicMock(spec=AsyncSession))._build_detail(row, mono_row, None, [])

    assert (detail.series.id if detail.series else None) == expected

"""(fork) r18 镜像连不上 = 没取到: 错误判断、重试与暂停、各读库处的处理. 假会话与可注入的时钟, 不连真实库."""

import asyncio
from collections.abc import Iterator
from contextlib import asynccontextmanager
from typing import Any
from unittest.mock import AsyncMock, MagicMock

import asyncpg
import pytest
from sqlalchemy import exc as sa_exc

from amane import failures
from amane.crawlers.http import HttpClient
from amane.crawlers.models import SearchQuery
from amane.crawlers.r18dev.database import (
    R18Database,
    R18Unavailable,
    is_connection_error,
    read_failure,
    report_read_failure,
)
from amane.crawlers.r18dev.readings import R18ReadingSource
from amane.crawlers.sites.dmm import DmmCrawler
from amane.crawlers.sites.dmm_editions import _mirror_products
from amane.crawlers.sites.r18dev import R18DevCrawler
from amane.crawlers.sites.wayback_dmm import WaybackDmmCrawler
from amane.handlers.mirror_fill import fill_from_mirror
from amane.net.errors import FailureReason, SourceError

pytestmark = pytest.mark.asyncio(loop_scope="function")


@pytest.fixture(autouse=True)
def _clean_alerts() -> Iterator[None]:
    failures.bind(None)
    yield
    failures.bind(None)


def _dbapi(orig: BaseException, *, invalidated: bool = False) -> sa_exc.DBAPIError:
    return sa_exc.DBAPIError("SELECT 1", {}, orig, connection_invalidated=invalidated)


class _PgError(Exception):
    def __init__(self, sqlstate: str) -> None:
        super().__init__(sqlstate)
        self.sqlstate = sqlstate


@pytest.mark.parametrize(
    ("error", "expected"),
    [
        (ConnectionRefusedError(), True),
        (OSError("no route"), True),
        (TimeoutError(), True),
        (sa_exc.TimeoutError("pool"), True),
        (asyncpg.InterfaceError("connection is closed"), True),
        (asyncpg.InvalidCatalogNameError("no such database"), True),
        (asyncpg.InvalidPasswordError("bad password"), True),
        (_dbapi(_PgError("57P01")), True),
        (_dbapi(_PgError("08006")), True),
        (_dbapi(_PgError("28000")), True),
        (_dbapi(Exception("x"), invalidated=True), True),
        (R18Unavailable("X"), True),
        (_dbapi(_PgError("42P01")), False),
        (_dbapi(_PgError("57014")), False),
        (RuntimeError("boom"), False),
        (ValueError("boom"), False),
    ],
)
async def test_is_connection_error(error: BaseException, expected: bool) -> None:
    assert is_connection_error(error) is expected


async def test_wrapped_cause_is_unwrapped_and_detail_has_no_connection_string() -> None:
    orig = RuntimeError("postgresql://user:secret@host/db")
    orig.__cause__ = ConnectionRefusedError()
    wrapped = _dbapi(orig)
    assert is_connection_error(wrapped)
    error = read_failure(wrapped)
    assert isinstance(error, R18Unavailable) and error.reason is FailureReason.NETWORK
    assert error.detail == "r18 镜像库连不上 (ConnectionRefusedError)"
    other = read_failure(_dbapi(_PgError("42P01")))
    assert not isinstance(other, R18Unavailable) and other.reason is FailureReason.UNEXPECTED


class _Session:
    def __init__(self, errors: list[BaseException], log: list[str]) -> None:
        self._errors = errors
        self._log = log

    async def connection(self) -> None:
        self._log.append("connect")
        if self._errors:
            raise self._errors.pop(0)

    async def rollback(self) -> None:
        self._log.append("rollback")


class _Clock:
    def __init__(self) -> None:
        self.now = 1000.0
        self.slept: list[float] = []

    def __call__(self) -> float:
        return self.now

    async def sleep(self, seconds: float) -> None:
        self.slept.append(seconds)


def _database(errors: list[BaseException], clock: _Clock, **kwargs: Any) -> tuple[R18Database, list[str]]:
    db = R18Database("postgresql+asyncpg://u:p@127.0.0.1:1/x", clock=clock, sleep=clock.sleep, **kwargs)
    log: list[str] = []

    @asynccontextmanager
    async def factory():  # type: ignore[no-untyped-def]
        log.append("open")
        yield _Session(errors, log)

    db._session_factory = factory  # type: ignore[assignment]
    return db, log


async def _use(db: R18Database) -> None:
    async with db.session():
        pass


async def test_connect_retries_with_growing_wait() -> None:
    clock = _Clock()
    db, log = _database([ConnectionRefusedError(), ConnectionResetError()], clock, swap_retries=2)
    await _use(db)
    assert log.count("connect") == 3 and clock.slept == [1, 2]


async def test_other_errors_are_not_retried() -> None:
    clock = _Clock()
    db, log = _database([RuntimeError("boom")], clock)
    with pytest.raises(RuntimeError):
        await _use(db)
    assert log.count("connect") == 1 and clock.slept == []


async def test_pause_after_consecutive_failures_and_resume() -> None:
    clock = _Clock()
    errors: list[BaseException] = [ConnectionRefusedError() for _ in range(3)]
    db, log = _database(errors, clock, swap_retries=0, breaker_failures=2, breaker_pause_minutes=10)
    for _ in range(2):
        with pytest.raises(R18Unavailable):
            await _use(db)
    opened = log.count("open")
    with pytest.raises(R18Unavailable, match="暂停读库中"):
        await _use(db)
    assert log.count("open") == opened  # 暂停期间不建连
    clock.now += 601
    with pytest.raises(R18Unavailable):  # 到点放行; 仍连不上就立刻再暂停
        await _use(db)
    with pytest.raises(R18Unavailable, match="暂停读库中"):
        await _use(db)
    clock.now += 601
    await _use(db)
    errors.append(ConnectionRefusedError())
    with pytest.raises(R18Unavailable):  # 成功一次清零: 一次失败不暂停
        await _use(db)
    await _use(db)


async def test_disconnect_during_query_becomes_unavailable() -> None:
    db, log = _database([], _Clock())
    with pytest.raises(R18Unavailable):
        async with db.session():
            raise _dbapi(_PgError("57P01"))
    assert "rollback" in log
    with pytest.raises(sa_exc.DBAPIError):
        async with db.session():
            raise _dbapi(_PgError("42P01"))


class _Db:
    """``session()`` 直接抛给定异常的假库."""

    lookup_timeout_s = 5.0

    def __init__(self, error: BaseException) -> None:
        self.error = error

    @asynccontextmanager
    async def session(self):  # type: ignore[no-untyped-def]
        raise self.error
        yield


async def test_r18dev_source_not_configured_is_none() -> None:
    assert await R18DevCrawler(HttpClient(web=AsyncMock())).fetch(SearchQuery("SSIS-001")) is None


@pytest.mark.parametrize(
    ("error", "reason"),
    [
        (R18Unavailable("X"), FailureReason.NETWORK),
        (ConnectionRefusedError(), FailureReason.NETWORK),
        (RuntimeError("relation does not exist"), FailureReason.UNEXPECTED),
    ],
)
async def test_r18dev_source_failure_is_not_a_miss(error: BaseException, reason: FailureReason) -> None:
    crawler = R18DevCrawler(HttpClient(web=AsyncMock()), db=_Db(error))  # type: ignore[arg-type]
    with pytest.raises(SourceError) as raised:
        await crawler.fetch(SearchQuery("SSIS-001"))
    assert raised.value.reason is reason


async def test_dmm_search_miss_with_unreachable_mirror_is_not_a_miss(monkeypatch: pytest.MonkeyPatch) -> None:
    crawler = DmmCrawler(AsyncMock(spec=HttpClient), r18_db=_Db(ConnectionRefusedError()))  # type: ignore[arg-type]
    monkeypatch.setattr(crawler, "_search_urls", AsyncMock(return_value=[]))
    with pytest.raises(R18Unavailable):
        await crawler.fetch(SearchQuery("MOON-003"))


async def test_dmm_search_miss_without_mirror_stays_a_miss(monkeypatch: pytest.MonkeyPatch) -> None:
    crawler = DmmCrawler(AsyncMock(spec=HttpClient))
    monkeypatch.setattr(crawler, "_search_urls", AsyncMock(return_value=[]))
    assert await crawler.fetch(SearchQuery("MOON-003")) is None


async def test_edition_lookup_handles_unavailable_mirror() -> None:
    assert await _mirror_products(_Db(R18Unavailable("X")), "SSIS-001", None, MagicMock()) is None  # type: ignore[arg-type]


async def test_wayback_without_snapshots_and_unreachable_mirror_is_not_a_miss(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    crawler = WaybackDmmCrawler(client=HttpClient(web=AsyncMock()), r18_db=_Db(ConnectionRefusedError()))  # type: ignore[arg-type]
    monkeypatch.setattr(crawler, "_snapshots", AsyncMock(return_value=[]))
    with pytest.raises(R18Unavailable):
        await crawler._search(SearchQuery("TST-123"))


async def test_readings_raise_instead_of_returning_empty() -> None:
    with pytest.raises(R18Unavailable):
        await R18ReadingSource(_Db(ConnectionRefusedError())).readings(["愛"])  # type: ignore[arg-type]


async def test_mirror_fill_fails_when_mirror_is_unreachable() -> None:
    repo, sources = AsyncMock(), AsyncMock()
    repo.get_metadata.return_value = MagicMock(number="XYZ-101", raw={})
    repo.list_metadata_by_number.return_value = [object()]
    sources.current_movie_raw.return_value = {}
    with pytest.raises(R18Unavailable):
        await fill_from_mirror(repo, sources, _Db(ConnectionRefusedError()), [1])  # type: ignore[arg-type]


async def test_report_returns_the_normalised_error() -> None:
    assert isinstance(report_read_failure("步骤", "对象", TimeoutError()), R18Unavailable)


async def test_connect_timeout_reaches_the_engine(monkeypatch: pytest.MonkeyPatch) -> None:
    from amane.crawlers.r18dev import database as database_module

    seen: list[dict[str, Any]] = []
    real = database_module.create_async_engine

    def capture(url: str, **kwargs: Any):  # type: ignore[no-untyped-def]
        seen.append(kwargs)
        return real(url, **kwargs)

    monkeypatch.setattr(database_module, "create_async_engine", capture)
    R18Database("postgresql+asyncpg://u:p@127.0.0.1:1/x", connect_timeout=7)
    R18Database("postgresql+asyncpg://u:p@127.0.0.1:1/x", connect_timeout=2)
    assert [kw["connect_args"]["timeout"] for kw in seen] == [7, 2]


async def test_pool_exhaustion_is_not_retried_and_never_pauses() -> None:
    """(fork) 连接池等不到连接: 算没取到, 但不是库连不上."""
    clock = _Clock()
    errors: list[BaseException] = [sa_exc.TimeoutError("pool") for _ in range(3)]
    db, log = _database(errors, clock, swap_retries=2, breaker_failures=1)
    for _ in range(3):
        with pytest.raises(R18Unavailable) as raised:
            await _use(db)
        assert raised.value.detail == "连接池等不到连接"
    assert log.count("connect") == 3 and clock.slept == []
    await _use(db)  # 没有暂停
    assert log.count("connect") == 4


async def test_lookup_budget_follows_the_connect_settings() -> None:
    db = R18Database("postgresql+asyncpg://u:p@127.0.0.1:1/x", connect_timeout=20, swap_retries=3)
    assert db.lookup_timeout_s == 20 * 4 + (1 + 2 + 3) + 5
    await db.close()


async def test_an_outer_timeout_is_reported_as_a_timeout(monkeypatch: pytest.MonkeyPatch) -> None:
    class _Slow(_Db):
        lookup_timeout_s = 0.05

        @asynccontextmanager
        async def session(self):  # type: ignore[no-untyped-def]
            await asyncio.sleep(10)
            yield

    warned, noted = MagicMock(), MagicMock()
    monkeypatch.setattr("amane.task_issues.warn", warned)
    monkeypatch.setattr("amane.failures.note", noted)

    assert await _mirror_products(_Slow(RuntimeError()), "SSIS-001", None, MagicMock()) is None  # type: ignore[arg-type]

    assert "超时" in warned.call_args.args[2] and "连不上" not in warned.call_args.args[2]
    noted.assert_not_called()


async def test_a_busy_pool_does_not_raise_the_mirror_alert(monkeypatch: pytest.MonkeyPatch) -> None:
    noted = MagicMock()
    monkeypatch.setattr("amane.failures.note", noted)
    for error in (sa_exc.TimeoutError("pool"), R18Unavailable.of(sa_exc.TimeoutError("pool"))):
        reported = report_read_failure("步骤", "对象", error)
        assert isinstance(reported, R18Unavailable) and reported.detail == "连接池等不到连接"
    assert "r18_mirror" not in [c.args[0] for c in noted.call_args_list]  # 任务外的步骤警告另算
    report_read_failure("步骤", "对象", ConnectionRefusedError())
    assert "r18_mirror" in [c.args[0] for c in noted.call_args_list]

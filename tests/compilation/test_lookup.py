"""补查计划、取页与 avbase 关系存放."""

from collections.abc import Sequence
from datetime import UTC, datetime, timedelta
from pathlib import Path

import pytest
import pytest_asyncio

from amane.compilation.archive import read_archived_pages
from amane.compilation.auto import is_due
from amane.compilation.avbase import AvbaseWork, WorkRef
from amane.compilation.lookup import Query, plan_lookups, run_lookups, unchecked_members
from amane.compilation.models import LibraryFilm
from amane.compilation.store import COMPILATION_DB_NAME, CompilationStore
from amane.net.errors import FailureReason, SourceError

from .fakes import FakeClient, page

NOW = datetime(2026, 1, 1, tzinfo=UTC)


def films(*numbers: str) -> list[LibraryFilm]:
    return [LibraryFilm(i, number) for i, number in enumerate(numbers, start=1)]


def terms(queries: Sequence[Query]) -> list[tuple[str, bool]]:
    return [(query.term, query.paged) for query in queries]


def test_plan_pages_a_label_only_when_enough_are_missing() -> None:
    library = films("AAA-001", "AAA-002", "AAA-003", "BBB-001", "CCC-001")
    queries = plan_lookups(library, [AvbaseWork("CCC-1", "")], {}, now=NOW)
    assert terms(queries) == [("AAA", True), ("BBB-001", False)]


def test_plan_retries_old_misses_and_drops_recent_ones() -> None:
    library = films("AAA-001", "AAA-002", "AAA-003", "BBB-001")
    days = {"AAA": 2, "AAA-001": 2, "BBB-001": 200}
    looked = {term: (NOW - timedelta(days=age)).isoformat() for term, age in days.items()}
    assert terms(plan_lookups(library, [], looked, now=NOW)) == [
        ("AAA-002", False),
        ("AAA-003", False),
        ("BBB-001", False),
    ]


def test_plan_adds_unknown_owners_of_library_films() -> None:
    works = [
        AvbaseWork("AAA-1", "", parents=(WorkRef("OFJE-300"),)),
        AvbaseWork("ZZZ-9", "", parents=(WorkRef("QQQ-1"),)),
    ]
    assert terms(plan_lookups(films("AAA-001"), works, {}, now=NOW)) == [("OFJE-300", False)]


def test_plan_looks_up_listed_members_first() -> None:
    """名单里的片查到发售日才能下结论, 排在片库影片之前, 片库里有的也一样; 已知的与别名不查."""
    listed = tuple(WorkRef(number) for number in ("ETQR-1", "ETQR-2", "BBB-1", "ETQR-3"))
    works = [AvbaseWork("BAZX-1", "", children=listed), AvbaseWork("ETQR-2", "")]
    library = films("BAZX-001", "ETQR-003", "AAA-001", "AAA-002", "AAA-003")
    assert terms(plan_lookups(library, works, {}, now=NOW)) == [("ETQR-1", False), ("ETQR-003", False), ("AAA", True)]
    assert unchecked_members(library, works, {"ETQR-1"}) == {"etqr3": "ETQR-003"}


def test_member_known_only_from_another_studio_is_still_looked_up() -> None:
    works = [
        AvbaseWork("BAZX-1", "", children=(WorkRef("OKS-1", "a"), WorkRef("OKS-2", "a"))),
        AvbaseWork("OKS-1", "b"),
        AvbaseWork("OKS-2", "a"),
    ]
    assert unchecked_members(films("BAZX-001"), works, ()) == {"oks1": "OKS-1"}


def test_plan_leaves_held_numbers_alone() -> None:
    listed = (WorkRef("ETQR-1"), WorkRef("ETQR-2"), WorkRef("BBB-001"))
    works = [
        AvbaseWork("BAZX-1", "", children=listed, parents=(WorkRef("OFJE-1"), WorkRef("OFJE-2"))),
        AvbaseWork("CCC-1", "", children=(WorkRef("DDD-1"), WorkRef("DDD-2"))),
    ]
    held = {"ETQR-2", "BBB-001", "OFJE-2", "CCC-001"}
    queries = plan_lookups(films("BAZX-001", "BBB-001", "CCC-001"), works, {}, now=NOW, held=held)
    assert terms(queries) == [("ETQR-1", False), ("OFJE-1", False)]


def test_plan_skips_paging_when_the_label_is_longer_than_the_list() -> None:
    library = films("IPTD-001", "IPTD-002", "IPTD-999")
    assert terms(plan_lookups(library, [], {}, now=NOW)) == [
        ("IPTD-001", False),
        ("IPTD-002", False),
        ("IPTD-999", False),
    ]


@pytest_asyncio.fixture
async def store(tmp_path: Path):
    opened = CompilationStore(tmp_path / COMPILATION_DB_NAME)
    yield opened
    await opened.close()


@pytest.mark.asyncio(loop_scope="function")
async def test_lookup_stops_paging_once_everything_is_found(store: CompilationStore) -> None:
    client = FakeClient({"AAA": page("AAA-1", "AAA-7"), "AAA&page=2": page("AAA-2"), "AAA&page=3": page("AAA-3")})
    queries = plan_lookups(films("AAA-001", "AAA-002", "AAA-007"), [], {}, now=NOW)
    report = await run_lookups(client, store, queries, limit=9)  # type: ignore[arg-type]
    assert (report.stopped, report.pending) == (None, 0)
    assert client.asked == ["AAA", "AAA&page=2"]
    assert {work.number for work in await store.load_works()} == {"AAA-1", "AAA-7", "AAA-2"}
    assert "AAA" in await store.lookups()


@pytest.mark.asyncio(loop_scope="function")
@pytest.mark.parametrize(
    ("answer", "stopped", "marked"),
    [
        pytest.param(SourceError(FailureReason.RATE_LIMITED), True, False, id="限速"),
        pytest.param(SourceError(FailureReason.NOT_FOUND), False, True, id="查无"),
        pytest.param("<html>維護中</html>", True, False, id="页面没有数据"),
        pytest.param(page(), False, True, id="搜不到"),
    ],
)
async def test_lookup_failures(store: CompilationStore, answer: str | Exception, stopped: bool, marked: bool) -> None:
    client = FakeClient({"AAA-1": answer, "BBB-1": page("BBB-1")})
    queries = [Query("AAA-1", frozenset({"x"})), Query("BBB-1", frozenset({"y"}))]
    report = await run_lookups(client, store, queries, limit=9)  # type: ignore[arg-type]
    assert (report.stopped is not None) is stopped
    assert ("AAA-1" in await store.lookups()) is marked
    assert client.asked == (["AAA-1"] if stopped else ["AAA-1", "BBB-1"])
    assert report.pending == (2 if stopped else 0)


@pytest.mark.asyncio(loop_scope="function")
async def test_lookup_limit_finishes_the_label_it_started(store: CompilationStore) -> None:
    client = FakeClient({"AAA": page("AAA-9"), "AAA&page=2": page("AAA-8")})
    queries = [Query("AAA", frozenset({"aaa1", "aaa2"}), paged=True), Query("BBB-1", frozenset({"y"}))]
    report = await run_lookups(client, store, queries, limit=1)  # type: ignore[arg-type]
    assert client.asked == ["AAA", "AAA&page=2"], "翻到要找的部数还没找齐就停, 剩下的逐部查"
    assert (report.requests, report.pending) == (2, 1)
    assert set(await store.lookups()) == {"AAA"}


@pytest.mark.asyncio(loop_scope="function")
async def test_store_keeps_the_newest_copy(store: CompilationStore) -> None:
    new = AvbaseWork("AAA-1", "", "新", children=(WorkRef("B-1", "p", "題"),), fetched_at="2026-02-01T00:00:00+00:00")
    await store.put_works([new])
    await store.put_works([AvbaseWork("aaa-001", "", "旧", fetched_at="2026-01-01T00:00:00+00:00")])
    assert await store.load_works() == [new]


class FakeCursor:
    def __init__(self, rows: list[tuple[int, str, str]]) -> None:
        self.rows = rows

    async def __aenter__(self) -> FakeCursor:
        return self

    async def __aexit__(self, *_: object) -> None:
        return None

    async def fetchall(self) -> list[tuple[int, str, str]]:
        return self.rows


class FakeArchive:
    """页面观测 (编号, 哈希, 时间) 与原文."""

    def __init__(self, rows: list[tuple[int, str, str]], bodies: dict[str, bytes]) -> None:
        self.rows = rows
        self.bodies = bodies

    async def connection(self) -> FakeArchive:
        return self

    def execute(self, _sql: str, args: tuple[int]) -> FakeCursor:
        return FakeCursor([row for row in self.rows if row[0] > args[0]])

    async def get(self, sha: str) -> bytes | None:
        return self.bodies.get(sha)


@pytest.mark.asyncio(loop_scope="function")
async def test_archive_resumes_after_the_last_page(store: CompilationStore) -> None:
    stamp = "2026-01-01T00:00:00+00:00"
    archive = FakeArchive(
        [(1, "a", stamp), (2, "gone", stamp), (3, "bad", stamp)], {"a": page("AAA-1").encode(), "bad": b"\xff"}
    )
    assert await read_archived_pages(store, archive, archive) == 1  # type: ignore[arg-type]
    archive.rows.append((4, "b", stamp))
    archive.bodies["b"] = page("BBB-1", "BBB-2").encode()
    assert await read_archived_pages(store, archive, archive) == 2  # type: ignore[arg-type]
    assert {work.number for work in await store.load_works()} == {"AAA-1", "BBB-1", "BBB-2"}


@pytest.mark.parametrize(
    ("hours", "changed", "pending", "due"),
    [(None, False, False, True), (0.5, True, True, False), (2, False, False, False), (2, True, False, True), (2, False, True, True), (25, False, False, True)],
)  # fmt: skip
def test_is_due(hours: float | None, changed: bool, pending: bool, due: bool) -> None:
    last = None if hours is None else (NOW - timedelta(hours=hours)).isoformat()
    assert is_due(last_run=last, changed=changed, pending=pending, now=NOW) is due

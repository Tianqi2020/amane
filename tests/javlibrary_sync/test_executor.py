"""同步执行器: 假站点 + 真实片库 (SQLite). 间隔用可注入的睡眠与随机数, 不真等."""

import asyncio
from collections.abc import Callable
from datetime import UTC, datetime, timedelta
from typing import Any

import pytest

from amane.config import JavlibrarySyncConfig
from amane.db.discard import DiscardRecord
from amane.db.repos import LedgerEntry
from amane.db.repository import Repository
from amane.javlibrary_sync.errors import ItemFailed, StopReason, SyncStopped
from amane.javlibrary_sync.executor import (
    MAX_CONSECUTIVE_FAILURES,
    NOT_FOUND,
    NOT_FOUND_RETRY,
    WRITE_GAP_S,
    SyncExecutor,
)
from amane.javlibrary_sync.parse import PAGE_SIZE, DetailState, ListEntry, ListKind, ListPage, SearchHit
from amane.javlibrary_sync.plan import StateKind

pytestmark = pytest.mark.asyncio(loop_scope="function")

OWN, WATCH = StateKind.OWNED, StateKind.WATCHED


def _entry(number: str) -> ListEntry:
    return ListEntry(number=number, video_code=f"jav{number.lower().replace('-', '')}")


def _detail(number: str, ajax_id: str) -> DetailState:
    return DetailState(
        video_code=_entry(number).video_code, ajax_id=ajax_id, subscribed=False, watched=False, owned=False
    )


class FakeGateway:
    """按编程回放站点: 列表按每页 20 条切, 写入只记下 (状态, 写接口 id, 加/撤)."""

    def __init__(
        self,
        *,
        owned: list[str] = (),  # type: ignore[assignment]
        watched: list[str] = (),  # type: ignore[assignment]
        wanted: list[str] = (),  # type: ignore[assignment]
        details: dict[str, str] | None = None,
    ) -> None:
        self.lists = {
            ListKind.OWNED: [_entry(n) for n in owned],
            ListKind.WATCHED: [_entry(n) for n in watched],
            ListKind.WANTED: [_entry(n) for n in wanted],
        }
        self.details = details or {}  # 番号 -> 写接口 id (站点上有这部片)
        self.calls: list[tuple[Any, ...]] = []
        self.writes: list[tuple[StateKind, str, bool]] = []
        self.fail_write: Callable[[StateKind, str, bool], Exception | None] = lambda *_: None
        self.fail_list: dict[ListKind, Exception] = {}

    async def fetch_list(self, kind: ListKind, page: int) -> ListPage:
        self.calls.append(("list", kind, page))
        if kind in self.fail_list:
            raise self.fail_list[kind]
        rows = self.lists[kind]
        chunk = rows[(page - 1) * PAGE_SIZE : page * PAGE_SIZE]
        return ListPage(tuple(chunk), total=len(rows), last_page=max(1, -(-len(rows) // PAGE_SIZE)))

    async def fetch_detail(self, video_code: str) -> DetailState:
        self.calls.append(("detail", video_code))
        for number, ajax_id in self.details.items():
            if _entry(number).video_code == video_code:
                return _detail(number, ajax_id)
        raise ItemFailed("not_found")

    async def search(self, number: str) -> SearchHit:
        self.calls.append(("search", number))
        if number in self.details:
            return SearchHit(detail=_detail(number, self.details[number]))
        return SearchHit()

    async def write(self, kind: StateKind, ajax_id: str, *, add: bool) -> None:
        self.calls.append(("write", kind, ajax_id, add))
        error = self.fail_write(kind, ajax_id, add)
        if error is not None:
            raise error
        self.writes.append((kind, ajax_id, add))


class Clock:
    """睡眠与随机数的替身: 记下每次睡多久; 随机取上限, 便于断言区间."""

    def __init__(self) -> None:
        self.slept: list[float] = []
        self.uniform_calls: list[tuple[float, float]] = []

    async def sleep(self, seconds: float) -> None:
        self.slept.append(seconds)

    def uniform(self, low: float, high: float) -> float:
        self.uniform_calls.append((low, high))
        return high


def _cfg(**kw: Any) -> JavlibrarySyncConfig:
    return JavlibrarySyncConfig(enabled=True, **kw)


def _executor(
    repo: Repository, gateway: FakeGateway, clock: Clock, cfg: JavlibrarySyncConfig | None = None, **kw: Any
) -> SyncExecutor:
    return SyncExecutor(repo, gateway, cfg or _cfg(), sleep=clock.sleep, uniform=clock.uniform, **kw)  # type: ignore[arg-type]


async def _film(repo: Repository, number: str, *, code: str | None = None, ajax_id: str | None = None) -> int:
    snapshot: dict[str, Any] = {}
    if code:
        snapshot["source_url"] = f"https://www.javlibrary.com/cn/?v={code}"
    if ajax_id:
        snapshot["ajax_id"] = ajax_id
    meta = await repo.upsert_metadata(number, raw={"javlibrary": snapshot} if snapshot else {})
    assert meta.id is not None
    return meta.id


async def _discard(repo: Repository, metadata_id: int) -> None:
    record = DiscardRecord(reasons=["画质差"], comment="", archives=[])
    assert await repo.apply_metadata_discard(metadata_id, record, []) is not None


async def test_library_films_are_marked_discarded_lose_watched_and_wanted_is_stored(repo: Repository) -> None:
    await _film(repo, "AAA-001", ajax_id="11")
    discarded = await _film(repo, "BBB-002", ajax_id="22")
    await _discard(repo, discarded)
    await _film(repo, "CCC-003", ajax_id="33")
    gateway = FakeGateway(owned=["BBB-002", "CCC-003"], watched=["BBB-002", "CCC-003"], wanted=["WWW-009"])
    clock = Clock()

    report = await _executor(repo, gateway, clock).run()

    assert report.stopped is None
    # AAA 两个都缺: 加两个; BBB 弃置: 已拥有保留, 撤看过了; CCC 已是目标: 不写
    assert sorted(gateway.writes, key=lambda w: (w[1], w[0].value)) == [
        (OWN, "11", True),
        (WATCH, "11", True),
        (WATCH, "22", False),
    ]
    assert (report.added, report.removed, report.failed) == (2, 1, 0)
    assert (report.planned_add, report.planned_remove) == (2, 1)
    assert (report.owned_listed, report.watched_listed, report.wanted_listed) == (2, 2, 1)
    ledger = await repo.javlibrary_ledger()
    assert (ledger["AAA-001"].owned, ledger["AAA-001"].watched) == (True, True)
    assert (ledger["BBB-002"].owned, ledger["BBB-002"].watched) == (None, False)
    assert "CCC-003" not in ledger  # 本来就是目标状态: 没写过, 不入账本
    wanted, total = await repo.javlibrary_wanted_list(limit=10)
    assert total == 1 and wanted[0].number == "WWW-009"
    assert report.ajax_sources == {"snapshot": 2}


async def test_second_run_is_idempotent_when_account_matches(repo: Repository) -> None:
    await _film(repo, "AAA-001", ajax_id="11")
    gateway = FakeGateway(owned=["AAA-001"], watched=["AAA-001"])

    report = await _executor(repo, gateway, Clock()).run()

    assert gateway.writes == [] and report.added == 0 and report.planned_add == 0


async def test_intervals_between_films_and_between_list_pages(repo: Repository) -> None:
    for index in range(3):
        await _film(repo, f"AAA-00{index}", ajax_id=str(index))
    gateway = FakeGateway(owned=[f"X-{i}" for i in range(25)])  # 两页
    clock = Clock()
    cfg = _cfg(interval_min_s=15, interval_max_s=30, list_interval_min_s=5, list_interval_max_s=10)

    await _executor(repo, gateway, clock, cfg).run()

    # 读清单: owned 第 1 页 (整次运行的第一个请求, 不等) / 第 2 页 / watched / wanted -> 3 次 5..10 秒
    assert clock.uniform_calls[:3] == [(5, 10)] * 3
    # 写入: 每部片之前一次 15..30 秒 (共 3 部), 同一部片的两次写入之间固定 WRITE_GAP_S
    assert clock.uniform_calls[3:] == [(15, 30)] * 3
    assert clock.slept.count(WRITE_GAP_S) == 3  # 每部片两个写入, 中间隔一次


async def test_budget_exhausted_stops_in_place_and_next_run_continues(repo: Repository) -> None:
    for number, ajax_id in (("AAA-001", "1"), ("BBB-002", "2"), ("CCC-003", "3")):
        await _film(repo, number, ajax_id=ajax_id)
    gateway = FakeGateway()
    allowed = {"n": 2}  # 预算只够两次写入

    def budget(kind: StateKind, ajax_id: str, add: bool) -> Exception | None:
        if allowed["n"] <= 0:
            return SyncStopped(StopReason.BUDGET_EXHAUSTED)
        allowed["n"] -= 1
        return None

    gateway.fail_write = budget

    first = await _executor(repo, gateway, Clock()).run()

    assert first.stopped is StopReason.BUDGET_EXHAUSTED
    assert len(gateway.writes) == 2 and first.added == 2
    ledger = await repo.javlibrary_ledger()
    assert sorted(k for k, row in ledger.items() if row.owned) == ["AAA-001"]  # 完成的写入已入账

    # 预算恢复后下次运行: 账号现状已含前两次写入, 只补剩下的
    gateway.fail_write = lambda *_: None
    gateway.lists[ListKind.OWNED] = [_entry("AAA-001")]
    gateway.lists[ListKind.WATCHED] = [_entry("AAA-001")]
    second = await _executor(repo, gateway, Clock()).run()

    assert second.stopped is None
    assert sorted((w[1], w[0].value) for w in gateway.writes[2:]) == [
        ("2", "owned"),
        ("2", "watched"),
        ("3", "owned"),
        ("3", "watched"),
    ]


async def test_login_lost_while_reading_lists_stops_before_any_write_or_wanted_update(repo: Repository) -> None:
    await _film(repo, "AAA-001", ajax_id="1")
    gateway = FakeGateway(wanted=["WWW-009"])
    gateway.fail_list[ListKind.WATCHED] = SyncStopped(StopReason.LOGIN_LOST)

    report = await _executor(repo, gateway, Clock()).run()

    assert report.stopped is StopReason.LOGIN_LOST
    assert gateway.writes == []
    assert await repo.javlibrary_wanted_count() == 0  # 没读完三份清单, 不对账


async def test_cancel_keeps_progress_already_written(repo: Repository) -> None:
    for number, ajax_id in (("AAA-001", "1"), ("BBB-002", "2")):
        await _film(repo, number, ajax_id=ajax_id)
    gateway = FakeGateway()

    class CancelOnSecondFilm(Clock):
        """读清单的 2 次翻页间隔 + 第一部前的间隔 + 第一部两次写入间隔 + 第二部前的间隔 -> 在第二部开写之前取消."""

        async def sleep(self, seconds: float) -> None:
            await super().sleep(seconds)
            if len(self.slept) == 2 + 1 + 1 + 1:
                raise asyncio.CancelledError

    with pytest.raises(asyncio.CancelledError):
        await _executor(repo, gateway, CancelOnSecondFilm()).run()

    assert len(gateway.writes) == 2  # 第一部已写完
    ledger = await repo.javlibrary_ledger()
    assert ledger["AAA-001"].owned and ledger["AAA-001"].watched
    assert "BBB-002" not in ledger


async def test_ajax_id_resolution_order_and_remembered_in_ledger(repo: Repository) -> None:
    await _film(repo, "LED-001")
    await repo.javlibrary_ledger_save(LedgerEntry(number="LED-001", ajax_id="100"))  # 账本里已有: 不再取
    await _film(repo, "SNAP-002", ajax_id="200")  # 影片快照里有
    await _film(repo, "KNOWN-003", code=_entry("KNOWN-003").video_code)  # 只知道站内编号: 开详情页
    await _film(repo, "FIND-004")  # 什么都不知道: 检索
    gateway = FakeGateway(details={"KNOWN-003": "300", "FIND-004": "400"})

    class Stored:
        def __init__(self) -> None:
            self.asked: list[int] = []

        async def ajax_id(self, metadata_id: int) -> str | None:
            self.asked.append(metadata_id)
            return None

    stored = Stored()
    report = await _executor(repo, gateway, Clock(), stored=stored).run()

    assert report.failed == 0
    assert report.ajax_sources == {"ledger": 1, "snapshot": 1, "detail": 1, "search": 1}
    # 动作按番号排序: FIND-004 先于 KNOWN-003
    lookups = [c for c in gateway.calls if c[0] in ("detail", "search")]
    assert lookups == [("search", "FIND-004"), ("detail", _entry("KNOWN-003").video_code)]
    assert len(stored.asked) == 2  # 账本与快照命中的不会去查留存页面
    ledger = await repo.javlibrary_ledger()
    assert {k: v.ajax_id for k, v in ledger.items()} == {
        "LED-001": "100",
        "SNAP-002": "200",
        "KNOWN-003": "300",
        "FIND-004": "400",
    }
    assert ledger["KNOWN-003"].video_code == _entry("KNOWN-003").video_code


async def test_stored_page_supplies_ajax_id_without_network(repo: Repository) -> None:
    meta_id = await _film(repo, "STO-001")
    gateway = FakeGateway()

    class Stored:
        async def ajax_id(self, metadata_id: int) -> str | None:
            return "777" if metadata_id == meta_id else None

    report = await _executor(repo, gateway, Clock(), stored=Stored()).run()

    assert report.ajax_sources == {"stored_page": 1}
    assert [c[0] for c in gateway.calls if c[0] in ("detail", "search")] == []
    assert {w[1] for w in gateway.writes} == {"777"}


async def test_ids_from_account_lists_save_a_search(repo: Repository) -> None:
    """账号清单里读到过这部片 (比如只缺「看过了」): 站内编号现成, 开详情页即可, 不必检索."""
    await _film(repo, "OWN-001")
    gateway = FakeGateway(owned=["OWN-001"], details={"OWN-001": "55"})

    await _executor(repo, gateway, Clock()).run()

    assert ("search", "OWN-001") not in gateway.calls
    assert ("detail", _entry("OWN-001").video_code) in gateway.calls
    assert gateway.writes == [(WATCH, "55", True)]


async def test_not_found_is_recorded_and_not_searched_again_within_a_week(repo: Repository) -> None:
    await _film(repo, "GONE-001")
    gateway = FakeGateway()  # 站点上没有这部片
    now = datetime.now(UTC)  # 账本的 updated_at 取真实当前时间

    report = await _executor(repo, gateway, Clock(), now=lambda: now).run()

    assert report.failures == {NOT_FOUND: 1} and gateway.writes == []
    assert (await repo.javlibrary_ledger())["GONE-001"].last_error == NOT_FOUND
    searches = [c for c in gateway.calls if c[0] == "search"]
    assert len(searches) == 1

    again = await _executor(repo, gateway, Clock(), now=lambda: now + timedelta(days=1)).run()
    assert again.failed == 0 and len([c for c in gateway.calls if c[0] == "search"]) == 1

    later = await _executor(repo, gateway, Clock(), now=lambda: now + NOT_FOUND_RETRY + timedelta(hours=1)).run()
    assert later.failed == 1 and len([c for c in gateway.calls if c[0] == "search"]) == 2


async def test_write_failure_is_recorded_per_film_and_run_continues(repo: Repository) -> None:
    await _film(repo, "AAA-001", ajax_id="1")
    await _film(repo, "BBB-002", ajax_id="2")
    gateway = FakeGateway()
    gateway.fail_write = lambda kind, ajax_id, add: ItemFailed("http_500") if ajax_id == "1" else None

    report = await _executor(repo, gateway, Clock()).run()

    assert report.failures == {"http_500": 1}
    assert {w[1] for w in gateway.writes} == {"2"}
    ledger = await repo.javlibrary_ledger()
    assert ledger["AAA-001"].last_error == "http_500" and ledger["AAA-001"].owned is None
    assert ledger["BBB-002"].last_error is None and ledger["BBB-002"].owned is True


async def test_too_many_consecutive_failures_stop_the_run(repo: Repository) -> None:
    for index in range(MAX_CONSECUTIVE_FAILURES + 2):
        await _film(repo, f"AAA-{index:03d}", ajax_id=str(index))
    gateway = FakeGateway()
    gateway.fail_write = lambda *_: ItemFailed("http_500")

    report = await _executor(repo, gateway, Clock()).run()

    assert report.stopped is StopReason.TOO_MANY_FAILURES
    assert report.failed == MAX_CONSECUTIVE_FAILURES


@pytest.mark.parametrize(
    ("include_deleted", "removes", "pending", "ledger_kept"),
    [(True, True, 0, False), (False, False, 0, True), (None, False, 1, True)],
    ids=["include", "exclude", "undecided"],
)
async def test_deleted_films_follow_the_setting(
    repo: Repository, include_deleted: bool | None, removes: bool, pending: int, ledger_kept: bool
) -> None:
    await repo.javlibrary_ledger_save(LedgerEntry(number="DEL-001", ajax_id="9", owned=True, watched=True))
    gateway = FakeGateway(owned=["DEL-001"], watched=["DEL-001"])

    report = await _executor(repo, gateway, Clock(), _cfg(include_deleted=include_deleted)).run()

    assert report.deleted_pending == pending
    assert bool(gateway.writes) is removes
    if removes:
        assert sorted(gateway.writes) == [(OWN, "9", False), (WATCH, "9", False)]
    assert ("DEL-001" in await repo.javlibrary_ledger()) is ledger_kept


async def test_wanted_list_keeps_first_seen_and_drops_unwanted(repo: Repository) -> None:
    gateway = FakeGateway(wanted=["W-1", "W-2"])
    await _executor(repo, gateway, Clock()).run()
    first, _ = await repo.javlibrary_wanted_list(limit=10)
    first_seen = {row.number: row.first_seen_at for row in first}

    gateway.lists[ListKind.WANTED] = [_entry("W-2"), _entry("W-3")]
    report = await _executor(repo, gateway, Clock()).run()

    second, total = await repo.javlibrary_wanted_list(limit=10)
    assert total == 2 and {row.number for row in second} == {"W-2", "W-3"}
    assert (report.wanted_added, report.wanted_removed) == (1, 1)
    assert {row.number: row.first_seen_at for row in second}["W-2"] == first_seen["W-2"]

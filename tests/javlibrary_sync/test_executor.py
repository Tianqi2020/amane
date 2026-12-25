"""同步执行器: 假站点 + 真实片库 (SQLite). 间隔用可注入的睡眠与随机数, 不真等."""

import asyncio
from collections.abc import AsyncGenerator, Callable
from contextlib import asynccontextmanager
from dataclasses import replace
from datetime import UTC, datetime, timedelta
from typing import Any

import pytest

from amane.config import JavlibrarySyncConfig
from amane.db.discard import DiscardRecord
from amane.db.repos import LedgerEntry
from amane.db.repository import Repository
from amane.javlibrary_sync.errors import ItemFailed, StopReason, SyncStopped
from amane.javlibrary_sync.executor import (
    DELETE_SPIKE_MIN,
    MAX_CONSECUTIVE_FAILURES,
    NOT_FOUND,
    NOT_FOUND_RETRY,
    NUMBER_MISMATCH,
    WRITE_GAP_S,
    SyncExecutor,
)
from amane.javlibrary_sync.parse import PAGE_SIZE, DetailState, ListEntry, ListKind, ListPage, SearchHit
from amane.javlibrary_sync.plan import StateKind

pytestmark = pytest.mark.asyncio(loop_scope="function")

OWN, WATCH = StateKind.OWNED, StateKind.WATCHED


def _code(number: str) -> str:
    return f"jav{number.lower().replace('-', '')}"


def _entry(number: str) -> ListEntry:
    return ListEntry(number=number, video_code=_code(number))


class FakeGateway:
    """可编程的站点: ``site`` 是站点上有的片 (番号 -> 写接口 id), 账号状态随写入变化 (列表页与详情页都从同一份状态读).

    ``wrong_pages`` 让某个站内编号的详情页显示成别的番号 (模拟编号对应错了片); ``ignore_writes`` 让写接口「成功」却不改状态.
    """

    def __init__(
        self,
        *,
        site: dict[str, str] | None = None,
        owned: list[str] = (),  # type: ignore[assignment]
        watched: list[str] = (),  # type: ignore[assignment]
        wanted: list[str] = (),  # type: ignore[assignment]
    ) -> None:
        self.site = dict(site or {})
        self.state: dict[str, set[StateKind]] = {}
        for number in owned:
            self.state.setdefault(number, set()).add(OWN)
        for number in watched:
            self.state.setdefault(number, set()).add(WATCH)
        self.wanted = list(wanted)
        self.wrong_pages: dict[str, str] = {}
        self.ignore_writes = False
        self.calls: list[tuple[Any, ...]] = []
        self.writes: list[tuple[StateKind, str, bool]] = []
        self.fail_write: Callable[[StateKind, str, bool], Exception | None] = lambda *_: None
        self.fail_list: dict[ListKind, Exception] = {}

    def _listed(self, kind: ListKind) -> list[ListEntry]:
        if kind is ListKind.WANTED:
            return [_entry(n) for n in self.wanted]
        marker = OWN if kind is ListKind.OWNED else WATCH
        return [_entry(n) for n, marks in sorted(self.state.items()) if marker in marks]

    async def fetch_list(self, kind: ListKind, page: int) -> ListPage:
        self.calls.append(("list", kind, page))
        if kind in self.fail_list:
            raise self.fail_list[kind]
        rows = self._listed(kind)
        chunk = rows[(page - 1) * PAGE_SIZE : page * PAGE_SIZE]
        return ListPage(tuple(chunk), total=len(rows), last_page=max(1, -(-len(rows) // PAGE_SIZE)))

    def _detail(self, number: str) -> DetailState:
        marks = self.state.get(number, set())
        return DetailState(
            video_code=_code(number),
            ajax_id=self.site[number],
            number=number,
            subscribed=False,
            watched=WATCH in marks,
            owned=OWN in marks,
        )

    async def fetch_detail(self, video_code: str) -> DetailState:
        self.calls.append(("detail", video_code))
        for number in self.site:
            if _code(number) == video_code:
                detail = self._detail(number)
                if video_code in self.wrong_pages:
                    return replace(detail, number=self.wrong_pages[video_code])
                return detail
        raise ItemFailed("not_found")

    async def search(self, number: str) -> SearchHit:
        self.calls.append(("search", number))
        return SearchHit(detail=self._detail(number)) if number in self.site else SearchHit()

    @asynccontextmanager
    async def film_segment(self) -> AsyncGenerator[None]:
        self.calls.append(("segment", "enter"))
        try:
            yield
        finally:
            self.calls.append(("segment", "exit"))

    async def write(self, kind: StateKind, ajax_id: str, *, add: bool, video_code: str | None = None) -> None:
        self.calls.append(("write", kind, ajax_id, add))
        error = self.fail_write(kind, ajax_id, add)
        if error is not None:
            raise error
        self.writes.append((kind, ajax_id, add))
        if self.ignore_writes:
            return
        for number, known in self.site.items():
            if known == ajax_id:
                marks = self.state.setdefault(number, set())
                if add:
                    marks.add(kind)
                else:
                    marks.discard(kind)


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
    async def everything_played() -> Any:
        """默认当作库里每部片都播放过 (看过了只按播放状态加): 不关心播放的用例照旧看「拥有 + 看过」; 播放相关的用例传 ``played_numbers``."""
        return (await repo.javlibrary_library_view()).films.keys()

    kw.setdefault("played_numbers", everything_played)
    return SyncExecutor(repo, gateway, cfg or _cfg(), sleep=clock.sleep, uniform=clock.uniform, **kw)  # type: ignore[arg-type]


def _evidence(*numbers: str) -> Callable[[], Any]:
    async def read() -> set[str]:
        return set(numbers)

    return read


async def _film(
    repo: Repository,
    number: str,
    *,
    code: str | None = None,
    ajax_id: str | None = None,
    page_number: str | None = None,
) -> int:
    """片库里加一部片; 有 ``ajax_id`` 时 raw 快照里带上它与页面番号 (默认就是这个番号)."""
    snapshot: dict[str, Any] = {}
    if code:
        snapshot["source_url"] = f"https://www.javlibrary.com/cn/?v={code}"
    if ajax_id:
        snapshot["ajax_id"] = ajax_id
        snapshot["number"] = page_number or number
    meta = await repo.upsert_metadata(number, raw={"javlibrary": snapshot} if snapshot else {})
    assert meta.id is not None
    return meta.id


async def _discard(repo: Repository, metadata_id: int) -> None:
    record = DiscardRecord(reasons=["画质差"], comment="", archives=[])
    assert await repo.apply_metadata_discard(metadata_id, record, []) is not None


def _lookups(gateway: FakeGateway) -> list[tuple[Any, ...]]:
    return [c for c in gateway.calls if c[0] in ("detail", "search")]


async def test_library_films_are_marked_discarded_keep_watched_and_wanted_is_stored(repo: Repository) -> None:
    await _film(repo, "AAA-001", ajax_id="11")
    discarded = await _film(repo, "BBB-002", ajax_id="22")
    await _discard(repo, discarded)
    await _film(repo, "CCC-003", ajax_id="33")
    gateway = FakeGateway(
        site={"AAA-001": "11", "BBB-002": "22", "CCC-003": "33"},
        owned=["BBB-002", "CCC-003"],
        watched=["BBB-002", "CCC-003"],
        wanted=["WWW-009"],
    )

    report = await _executor(repo, gateway, Clock()).run()

    assert report.stopped is None
    # AAA 两个都缺: 加两个; BBB 弃置: 仍是拥有, 看过了不撤 (只加不减); CCC 已是目标: 不写
    assert sorted(gateway.writes, key=lambda w: (w[1], w[0].value)) == [(OWN, "11", True), (WATCH, "11", True)]
    assert (report.added, report.removed, report.failed) == (2, 0, 0)
    assert (report.planned_add, report.planned_remove) == (2, 0)
    assert (report.owned_listed, report.watched_listed, report.wanted_listed) == (2, 2, 1)
    ledger = await repo.javlibrary_ledger()
    assert (ledger["AAA-001"].owned, ledger["AAA-001"].watched) == (True, True)
    assert "BBB-002" not in ledger
    assert ledger["AAA-001"].page_number == "AAA-001"
    assert "CCC-003" not in ledger  # 本来就是目标状态: 没写过, 不入账本
    wanted, total = await repo.javlibrary_wanted_list(limit=10)
    assert total == 1 and wanted[0].number == "WWW-009"
    assert report.ajax_sources == {"snapshot": 1}


async def test_watched_is_only_added_for_played_films_and_never_removed(repo: Repository) -> None:
    """看过了只按播放状态加、不撤 (用户 12-18): 没播放的片 (含只有资料、弃置) 只标拥有, 账号上已有的看过了不动."""
    await _film(repo, "AAA-001", ajax_id="11")
    await _film(repo, "BBB-002", ajax_id="22")
    gateway = FakeGateway(site={"AAA-001": "11", "BBB-002": "22"}, watched=["BBB-002"])

    async def played() -> set[str]:
        return {"AAA-001"}

    report = await _executor(repo, gateway, Clock(), played_numbers=played).run()

    assert sorted(gateway.writes, key=lambda w: (w[1], w[0].value)) == [
        (OWN, "11", True),
        (WATCH, "11", True),
        (OWN, "22", True),
    ]
    assert report.removed == 0


async def test_each_film_resolves_and_writes_inside_one_segment(repo: Repository) -> None:
    """一部片的取页面与全部写入在同一个独占段里, 段与段不交错; 别的片的请求不会落进这部片的段."""
    await _film(repo, "AAA-001", code=_code("AAA-001"))
    await _film(repo, "BBB-002", code=_code("BBB-002"))
    gateway = FakeGateway(site={"AAA-001": "11", "BBB-002": "22"})

    report = await _executor(repo, gateway, Clock()).run()

    assert report.stopped is None and report.added == 4
    marks = [c for c in gateway.calls if c[0] in {"segment", "detail", "write", "search"}]
    segments: list[list[tuple[Any, ...]]] = []
    for call in marks:
        if call == ("segment", "enter"):
            segments.append([])
        elif call != ("segment", "exit"):
            assert segments, "段外出现了站点请求"
            segments[-1].append(call)
    assert len(segments) == 2
    for inside in segments:
        # 取一次页面, 两个写入共用它 (本次运行第一部写完后还有一次核对用的重开)
        assert [c[0] for c in inside][:3] == ["detail", "write", "write"]
        assert [c[0] for c in inside].count("write") == 2


async def test_second_run_is_idempotent_when_account_matches(repo: Repository) -> None:
    await _film(repo, "AAA-001", ajax_id="11")
    gateway = FakeGateway(site={"AAA-001": "11"}, owned=["AAA-001"], watched=["AAA-001"])

    report = await _executor(repo, gateway, Clock()).run()

    assert gateway.writes == [] and report.added == 0 and report.planned_add == 0


async def test_intervals_between_films_and_between_list_pages(repo: Repository) -> None:
    site = {}
    for index in range(3):
        await _film(repo, f"AAA-00{index}", ajax_id=str(index))
        site[f"AAA-00{index}"] = str(index)
    gateway = FakeGateway(site=site, owned=[f"X-{i}" for i in range(25)])  # 两页
    clock = Clock()
    cfg = _cfg(interval_min_s=15, interval_max_s=30, list_interval_min_s=5, list_interval_max_s=10)

    await _executor(repo, gateway, clock, cfg).run()

    # 读清单: owned 第 1 页 (整次运行的第一个请求, 不等) / 第 2 页 / watched / wanted -> 3 次 5..10 秒
    assert clock.uniform_calls[:3] == [(5, 10)] * 3
    # 写入: 每部片之前一次 15..30 秒 (共 3 部), 同一部片的两次写入间固定 WRITE_GAP_S
    assert clock.uniform_calls[3:] == [(15, 30)] * 3
    assert clock.slept.count(WRITE_GAP_S) == 3 + 1  # 每部片两个写入中间隔一次, 加第一部写完后核对前隔一次


async def test_budget_exhausted_stops_in_place_and_next_run_continues(repo: Repository) -> None:
    site = {}
    for number, ajax_id in (("AAA-001", "1"), ("BBB-002", "2"), ("CCC-003", "3")):
        await _film(repo, number, ajax_id=ajax_id)
        site[number] = ajax_id
    gateway = FakeGateway(site=site)
    allowed = {"n": 3}  # 预算只够三次写入: AAA 两个 + BBB 一个

    def budget(kind: StateKind, ajax_id: str, add: bool) -> Exception | None:
        if allowed["n"] <= 0:
            return SyncStopped(StopReason.BUDGET_EXHAUSTED)
        allowed["n"] -= 1
        return None

    gateway.fail_write = budget

    first = await _executor(repo, gateway, Clock()).run()

    assert first.stopped is StopReason.BUDGET_EXHAUSTED
    assert len(gateway.writes) == 3 and first.added == 3  # BBB 只写成了一个: 已核对过之后的每次写入立刻入账本
    ledger = await repo.javlibrary_ledger()
    assert sorted(k for k, row in ledger.items() if row.owned) == ["AAA-001", "BBB-002"]
    assert ledger["BBB-002"].watched is None

    # 预算恢复后下次运行: 账号现状已含前面的写入 (列表页从同一份状态读), 只补剩下的
    gateway.fail_write = lambda *_: None
    second = await _executor(repo, gateway, Clock()).run()

    assert second.stopped is None
    assert sorted((w[1], w[0].value) for w in gateway.writes[3:]) == [
        ("2", "watched"),
        ("3", "owned"),
        ("3", "watched"),
    ]


async def test_login_lost_while_reading_lists_stops_before_any_write_or_wanted_update(repo: Repository) -> None:
    await _film(repo, "AAA-001", ajax_id="1")
    gateway = FakeGateway(site={"AAA-001": "1"}, wanted=["WWW-009"])
    gateway.fail_list[ListKind.WATCHED] = SyncStopped(StopReason.LOGIN_LOST)

    report = await _executor(repo, gateway, Clock()).run()

    assert report.stopped is StopReason.LOGIN_LOST
    assert gateway.writes == []
    assert await repo.javlibrary_wanted_count() == 0  # 没读完三份清单, 不对账


async def test_site_blocked_while_reading_lists_keeps_existing_wanted_entries(repo: Repository) -> None:
    """Q229: 过盾失败 (含失败暂停期间) 读清单中途停下: 「我想要」不动, 不撤销、不删除."""
    await repo.javlibrary_wanted_replace([("WWW-009", "javwww009"), ("WWW-010", "javwww010")])
    gateway = FakeGateway(site={}, wanted=[])
    gateway.fail_list[ListKind.WANTED] = SyncStopped(StopReason.SITE_BLOCKED)

    report = await _executor(repo, gateway, Clock()).run()

    assert report.stopped is StopReason.SITE_BLOCKED
    assert gateway.writes == []
    assert await repo.javlibrary_wanted_count() == 2


async def test_cancel_keeps_progress_already_verified(repo: Repository) -> None:
    site = {}
    for number, ajax_id in (("AAA-001", "1"), ("BBB-002", "2")):
        await _film(repo, number, ajax_id=ajax_id)
        site[number] = ajax_id
    gateway = FakeGateway(site=site)

    class CancelOnSecondFilm(Clock):
        """读清单的 2 次翻页间隔 + 第一部前的间隔 + 第一部两次写入间隔 + 核对前的间隔 + 第二部前的间隔 -> 第二部开写前取消."""

        async def sleep(self, seconds: float) -> None:
            await super().sleep(seconds)
            if len(self.slept) == 2 + 1 + 1 + 1 + 1:
                raise asyncio.CancelledError

    with pytest.raises(asyncio.CancelledError):
        await _executor(repo, gateway, CancelOnSecondFilm()).run()

    assert len(gateway.writes) == 2  # 第一部已写完并核对
    ledger = await repo.javlibrary_ledger()
    assert ledger["AAA-001"].owned and ledger["AAA-001"].watched
    assert "BBB-002" not in ledger


async def test_ajax_id_resolution_order_and_remembered_in_ledger(repo: Repository) -> None:
    await _film(repo, "LED-001")
    await repo.javlibrary_ledger_save(LedgerEntry(number="LED-001", ajax_id="100", page_number="LED-001"))
    await _film(repo, "SNAP-002", ajax_id="200")  # 影片快照里有
    await _film(repo, "KNOWN-003", code=_code("KNOWN-003"))  # 只知道站内编号: 开详情页
    await _film(repo, "FIND-004")  # 什么都不知道: 检索
    gateway = FakeGateway(site={"LED-001": "100", "SNAP-002": "200", "KNOWN-003": "300", "FIND-004": "400"})

    class Stored:
        def __init__(self) -> None:
            self.asked: list[tuple[int, str]] = []

        async def ajax_id(self, metadata_id: int, number: str) -> tuple[str, str] | None:
            self.asked.append((metadata_id, number))
            return None

    stored = Stored()
    report = await _executor(repo, gateway, Clock(), stored=stored).run()

    assert report.failed == 0
    assert report.ajax_sources == {"ledger": 1, "snapshot": 1, "detail": 1, "search": 1}
    # 动作按番号排序: FIND-004 先于 KNOWN-003; 第一部 (FIND-004) 写完后再开一次它的详情页核对
    assert _lookups(gateway) == [("search", "FIND-004"), ("detail", _code("FIND-004")), ("detail", _code("KNOWN-003"))]
    assert len(stored.asked) == 2  # 账本与快照命中的不会去查留存页面
    ledger = await repo.javlibrary_ledger()
    assert {k: v.ajax_id for k, v in ledger.items()} == {
        "LED-001": "100",
        "SNAP-002": "200",
        "KNOWN-003": "300",
        "FIND-004": "400",
    }
    assert ledger["KNOWN-003"].video_code == _code("KNOWN-003")
    assert ledger["KNOWN-003"].page_number == "KNOWN-003"


async def test_stored_page_supplies_ajax_id_without_network(repo: Repository) -> None:
    meta_id = await _film(repo, "STO-001")
    gateway = FakeGateway(site={"STO-001": "777"})

    class Stored:
        async def ajax_id(self, metadata_id: int, number: str) -> tuple[str, str] | None:
            return ("777", "STO-001") if metadata_id == meta_id else None

    report = await _executor(repo, gateway, Clock(), stored=Stored()).run()

    assert report.ajax_sources == {"stored_page": 1}
    assert _lookups(gateway) == [("search", "STO-001")]  # 只有第一部写完后的核对用了网络
    assert {w[1] for w in gateway.writes} == {"777"}


async def test_ids_from_account_lists_save_a_search(repo: Repository) -> None:
    """账号清单里读到过这部片 (比如只缺「看过了」): 站内编号现成, 开详情页即可, 不必检索."""
    await _film(repo, "OWN-001")
    gateway = FakeGateway(site={"OWN-001": "55"}, owned=["OWN-001"])

    await _executor(repo, gateway, Clock()).run()

    assert ("search", "OWN-001") not in gateway.calls
    assert ("detail", _code("OWN-001")) in gateway.calls
    assert gateway.writes == [(WATCH, "55", True)]


@pytest.mark.parametrize(
    ("source", "expected_calls"),
    [
        ("snapshot", ["search"]),
        ("ledger", ["search"]),
        ("site_code", ["detail", "search"]),
    ],
)
async def test_ajax_id_from_a_page_of_another_film_is_discarded_and_replaced(
    repo: Repository, source: str, expected_calls: list[str]
) -> None:
    """快照 / 账本里的 id 来自别的片的页面 (番号对不上) 或站内编号开出别的片: 一律丢弃, 改走检索, 账本里的旧 id 被替换."""
    if source == "snapshot":
        await _film(repo, "AAA-001", ajax_id="999", page_number="OTHER-777")
    elif source == "ledger":
        await _film(repo, "AAA-001")
        await repo.javlibrary_ledger_save(LedgerEntry(number="AAA-001", ajax_id="999", page_number="OTHER-777"))
    else:
        await _film(repo, "AAA-001", code=_code("AAA-001"))
    gateway = FakeGateway(site={"AAA-001": "11"})
    if source == "site_code":
        gateway.wrong_pages[_code("AAA-001")] = "OTHER-777"

    report = await _executor(repo, gateway, Clock()).run()

    assert {w[1] for w in gateway.writes} == {"11"}  # 从没拿别的片的 id 写过
    assert [c[0] for c in _lookups(gateway)][: len(expected_calls)] == expected_calls
    assert report.ajax_discarded == 1
    row = (await repo.javlibrary_ledger())["AAA-001"]
    assert (row.ajax_id, row.page_number) == ("11", "AAA-001")


async def test_ledger_id_without_page_number_is_not_trusted(repo: Repository) -> None:
    await _film(repo, "AAA-001")
    await repo.javlibrary_ledger_save(LedgerEntry(number="AAA-001", ajax_id="999"))
    gateway = FakeGateway(site={"AAA-001": "11"})

    await _executor(repo, gateway, Clock()).run()

    assert {w[1] for w in gateway.writes} == {"11"}


async def test_search_result_page_with_other_number_is_a_soft_failure(repo: Repository) -> None:
    await _film(repo, "AAA-001")

    class Wrong(FakeGateway):
        async def search(self, number: str) -> SearchHit:
            return SearchHit(detail=DetailState("javx", "5", "OTHER-1", subscribed=False, watched=False, owned=False))

    report = await _executor(repo, Wrong(), Clock()).run()

    assert report.failures == {NUMBER_MISMATCH: 1}


async def test_not_found_is_recorded_and_not_searched_again_within_a_week(repo: Repository) -> None:
    await _film(repo, "GONE-001")
    gateway = FakeGateway()  # 站点上没有这部片
    now = datetime.now(UTC)  # 账本的 updated_at 取真实当前时间

    report = await _executor(repo, gateway, Clock(), now=lambda: now).run()

    assert report.failures == {NOT_FOUND: 1} and gateway.writes == []
    assert (await repo.javlibrary_ledger())["GONE-001"].last_error == NOT_FOUND
    assert len([c for c in gateway.calls if c[0] == "search"]) == 1

    again = await _executor(repo, gateway, Clock(), now=lambda: now + timedelta(days=1)).run()
    assert again.failed == 0 and len([c for c in gateway.calls if c[0] == "search"]) == 1

    later = await _executor(repo, gateway, Clock(), now=lambda: now + NOT_FOUND_RETRY + timedelta(hours=1)).run()
    assert later.failed == 1 and len([c for c in gateway.calls if c[0] == "search"]) == 2


async def test_write_failure_is_recorded_per_film_and_run_continues(repo: Repository) -> None:
    await _film(repo, "AAA-001", ajax_id="1")
    await _film(repo, "BBB-002", ajax_id="2")
    gateway = FakeGateway(site={"AAA-001": "1", "BBB-002": "2"})
    gateway.fail_write = lambda kind, ajax_id, add: ItemFailed("http_500") if ajax_id == "1" else None

    report = await _executor(repo, gateway, Clock()).run()

    assert report.failures == {"http_500": 1}
    assert {w[1] for w in gateway.writes} == {"2"}
    ledger = await repo.javlibrary_ledger()
    assert ledger["AAA-001"].last_error == "http_500" and ledger["AAA-001"].owned is None
    assert ledger["BBB-002"].last_error is None and ledger["BBB-002"].owned is True


async def test_too_many_consecutive_failures_stop_the_run(repo: Repository) -> None:
    site = {}
    for index in range(MAX_CONSECUTIVE_FAILURES + 2):
        await _film(repo, f"AAA-{index:03d}", ajax_id=str(index))
        site[f"AAA-{index:03d}"] = str(index)
    gateway = FakeGateway(site=site)
    gateway.fail_write = lambda *_: ItemFailed("http_500")

    report = await _executor(repo, gateway, Clock()).run()

    assert report.stopped is StopReason.TOO_MANY_FAILURES
    assert report.failed == MAX_CONSECUTIVE_FAILURES


async def test_not_found_does_not_count_towards_consecutive_failures(repo: Repository) -> None:
    count = MAX_CONSECUTIVE_FAILURES * 3
    for index in range(count):
        await _film(repo, f"GONE-{index:03d}")
    gateway = FakeGateway()  # 全都找不到

    report = await _executor(repo, gateway, Clock()).run()

    assert report.stopped is None
    assert report.failures == {NOT_FOUND: count}


async def test_soft_failures_neither_add_to_nor_reset_the_hard_failure_streak(repo: Repository) -> None:
    site = {}
    for index in (1, 2, 3, 5, 6):  # H-4 夹在中间, 站点上找不到
        await _film(repo, f"H-{index}", ajax_id=str(index))
        site[f"H-{index}"] = str(index)
    await _film(repo, "H-4")
    gateway = FakeGateway(site=site)
    gateway.fail_write = lambda *_: ItemFailed("http_500")

    report = await _executor(repo, gateway, Clock()).run()

    assert report.stopped is StopReason.TOO_MANY_FAILURES
    assert report.failures == {"http_500": MAX_CONSECUTIVE_FAILURES, NOT_FOUND: 1}


@pytest.mark.parametrize(
    ("include_deleted", "removes", "pending", "ledger_kept"),
    [(True, True, 0, False), (False, False, 0, True), (None, False, 1, True)],
    ids=["include", "exclude", "undecided"],
)
async def test_deleted_films_follow_the_setting(
    repo: Repository, include_deleted: bool | None, removes: bool, pending: int, ledger_kept: bool
) -> None:
    await repo.javlibrary_ledger_save(
        LedgerEntry(number="DEL-001", ajax_id="9", page_number="DEL-001", owned=True, watched=True)
    )
    gateway = FakeGateway(site={"DEL-001": "9"}, owned=["DEL-001"], watched=["DEL-001"])

    report = await _executor(
        repo, gateway, Clock(), _cfg(include_deleted=include_deleted), deleted_numbers=_evidence("DEL-001")
    ).run()

    assert report.deleted_pending == pending
    assert bool(gateway.writes) is removes
    if removes:
        assert sorted(gateway.writes) == [(OWN, "9", False)]  # 删掉的片只撤「拥有」, 看过了不撤 (只加不减)
    assert ("DEL-001" in await repo.javlibrary_ledger()) is ledger_kept


async def test_deleted_film_without_archive_evidence_is_left_alone(repo: Repository) -> None:
    await repo.javlibrary_ledger_save(LedgerEntry(number="DEL-001", ajax_id="9", page_number="DEL-001", owned=True))
    gateway = FakeGateway(site={"DEL-001": "9"}, owned=["DEL-001"])

    report = await _executor(repo, gateway, Clock(), _cfg(include_deleted=True), deleted_numbers=_evidence()).run()

    assert gateway.writes == [] and report.planned_remove == 0
    assert "DEL-001" in await repo.javlibrary_ledger()


async def test_deleted_film_only_undoes_the_mark_the_ledger_says_we_set(repo: Repository) -> None:
    await repo.javlibrary_ledger_save(
        LedgerEntry(number="DEL-001", ajax_id="9", page_number="DEL-001", owned=True, watched=None)
    )
    gateway = FakeGateway(site={"DEL-001": "9"}, owned=["DEL-001"], watched=["DEL-001"])  # 看过了是用户自己标的

    await _executor(repo, gateway, Clock(), _cfg(include_deleted=True), deleted_numbers=_evidence("DEL-001")).run()

    assert gateway.writes == [(OWN, "9", False)]
    assert gateway.state["DEL-001"] == {WATCH}


async def test_stale_ledger_rows_of_deleted_films_with_clean_account_are_dropped(repo: Repository) -> None:
    await repo.javlibrary_ledger_save(LedgerEntry(number="OLD-001", ajax_id="9", page_number="OLD-001", owned=True))
    await repo.javlibrary_ledger_save(LedgerEntry(number="KEEP-002", ajax_id="8", page_number="KEEP-002", owned=True))
    gateway = FakeGateway(site={"KEEP-002": "8"}, owned=["KEEP-002"])  # OLD-001 在账号上已没有标记

    await _executor(repo, gateway, Clock(), deleted_numbers=_evidence("OLD-001")).run()

    assert set(await repo.javlibrary_ledger()) == {"KEEP-002"}


async def _deleted_batch(repo: Repository, count: int, *, confirmed: bool = False) -> FakeGateway:
    """账本里记着 ``count`` 部删掉的片 (两项都标过), 账号上也都还标着."""
    numbers = [f"DEL-{i:03d}" for i in range(count)]
    for index, number in enumerate(numbers):
        await repo.javlibrary_ledger_save(
            LedgerEntry(
                number=number,
                ajax_id=str(index),
                page_number=number,
                owned=True,
                watched=True,
                delete_confirmed=confirmed,
            )
        )
    return FakeGateway(site={n: str(i) for i, n in enumerate(numbers)}, owned=numbers, watched=numbers)


def _all_deleted(count: int) -> Callable[[], Any]:
    return _evidence(*(f"DEL-{i:03d}" for i in range(count)))


async def test_delete_spike_stops_before_undoing_a_large_batch(repo: Repository) -> None:
    count = DELETE_SPIKE_MIN + 1
    gateway = await _deleted_batch(repo, count)
    await _film(repo, "NEW-001", ajax_id="500")
    gateway.site["NEW-001"] = "500"

    report = await _executor(
        repo, gateway, Clock(), _cfg(include_deleted=True), deleted_numbers=_all_deleted(count)
    ).run()

    assert report.stopped is StopReason.DELETE_SPIKE and report.delete_spike == count
    assert {w[1] for w in gateway.writes} == {"500"}  # 正常的新增照做, 删除一条没动
    assert len(await repo.javlibrary_ledger()) == count + 1


async def test_delete_batch_at_the_limit_is_not_a_spike(repo: Repository) -> None:
    gateway = await _deleted_batch(repo, DELETE_SPIKE_MIN)

    report = await _executor(
        repo, gateway, Clock(), _cfg(include_deleted=True), deleted_numbers=_all_deleted(DELETE_SPIKE_MIN)
    ).run()

    assert report.stopped is None and report.removed == DELETE_SPIKE_MIN


async def test_confirmed_spike_batch_goes_through(repo: Repository) -> None:
    count = DELETE_SPIKE_MIN + 5
    gateway = await _deleted_batch(repo, count, confirmed=True)

    report = await _executor(
        repo, gateway, Clock(), _cfg(include_deleted=True), deleted_numbers=_all_deleted(count)
    ).run()

    assert report.stopped is None and report.removed == count


async def test_delete_spike_limit_grows_with_the_ledger(repo: Repository) -> None:
    """账本很大时阈值是账本行数的 5%: 600 行的账本里撤 25 部 (< 30) 不算异常."""
    for index in range(575):
        await repo.javlibrary_ledger_save(
            LedgerEntry(number=f"KEEP-{index:03d}", ajax_id="1", page_number=f"KEEP-{index:03d}")
        )
    gateway = await _deleted_batch(repo, 25)

    report = await _executor(repo, gateway, Clock(), _cfg(include_deleted=True), deleted_numbers=_all_deleted(25)).run()

    assert report.stopped is None and report.removed == 25


async def test_first_write_of_a_run_is_verified_against_the_detail_page(repo: Repository) -> None:
    await _film(repo, "AAA-001", ajax_id="11")
    await _film(repo, "BBB-002", ajax_id="22")
    gateway = FakeGateway(site={"AAA-001": "11", "BBB-002": "22"})
    gateway.ignore_writes = True  # 写接口「成功」, 页面按钮却没变

    report = await _executor(repo, gateway, Clock()).run()

    assert report.stopped is StopReason.WRITE_UNVERIFIED
    assert len(gateway.writes) == 2 and {w[1] for w in gateway.writes} == {"11"}  # 只写了第一部就停
    assert report.added == 0
    row = (await repo.javlibrary_ledger()).get("AAA-001")
    assert row is None or not (row.owned or row.watched)  # 没核对过的写入不记进账本


async def test_verification_happens_once_per_run(repo: Repository) -> None:
    for number, ajax_id in (("AAA-001", "1"), ("BBB-002", "2"), ("CCC-003", "3")):
        await _film(repo, number, ajax_id=ajax_id)
    gateway = FakeGateway(site={"AAA-001": "1", "BBB-002": "2", "CCC-003": "3"})

    await _executor(repo, gateway, Clock()).run()

    assert len([c for c in gateway.calls if c[0] == "search"]) == 1  # 只核对第一部 (无站内编号, 走检索)


async def test_verification_of_removal_requires_the_button_to_be_off(repo: Repository) -> None:
    await repo.javlibrary_ledger_save(LedgerEntry(number="DEL-001", ajax_id="9", page_number="DEL-001", owned=True))
    gateway = FakeGateway(site={"DEL-001": "9"}, owned=["DEL-001"])
    gateway.ignore_writes = True

    report = await _executor(
        repo, gateway, Clock(), _cfg(include_deleted=True), deleted_numbers=_evidence("DEL-001")
    ).run()

    assert report.stopped is StopReason.WRITE_UNVERIFIED


async def test_closed_gate_reads_and_plans_but_never_writes(repo: Repository, monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setattr("amane.javlibrary_sync.gateway.FAVORITE_TYPE_VERIFIED", False)
    await _film(repo, "AAA-001", ajax_id="11")
    gateway = FakeGateway(site={"AAA-001": "11"}, wanted=["WWW-009"])

    report = await _executor(repo, gateway, Clock()).run()

    assert report.stopped is StopReason.PARAMS_UNVERIFIED
    assert gateway.writes == [] and [c for c in gateway.calls if c[0] != "list"] == []
    assert (report.planned_add, report.wanted_listed) == (2, 1)
    assert await repo.javlibrary_wanted_count() == 1


async def test_closed_gate_with_nothing_to_do_is_a_normal_finish(
    repo: Repository, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setattr("amane.javlibrary_sync.gateway.FAVORITE_TYPE_VERIFIED", False)
    await _film(repo, "AAA-001", ajax_id="11")
    gateway = FakeGateway(site={"AAA-001": "11"}, owned=["AAA-001"], watched=["AAA-001"])

    report = await _executor(repo, gateway, Clock()).run()

    assert report.stopped is None


async def test_switching_off_mid_run_stops_between_films(repo: Repository) -> None:
    for number, ajax_id in (("AAA-001", "1"), ("BBB-002", "2")):
        await _film(repo, number, ajax_id=ajax_id)
    gateway = FakeGateway(site={"AAA-001": "1", "BBB-002": "2"})
    enabled = {"on": True}

    class SwitchOff(Clock):
        async def sleep(self, seconds: float) -> None:
            await super().sleep(seconds)
            if seconds == WRITE_GAP_S:
                enabled["on"] = False  # 第一部写入过程中用户关掉总开关

    report = await _executor(repo, gateway, SwitchOff(), is_enabled=lambda: enabled["on"]).run()

    assert report.stopped is StopReason.DISABLED
    assert {w[1] for w in gateway.writes} == {"1"}


async def test_wanted_list_keeps_first_seen_and_drops_unwanted(repo: Repository) -> None:
    gateway = FakeGateway(wanted=["W-1", "W-2"])
    await _executor(repo, gateway, Clock()).run()
    first, _ = await repo.javlibrary_wanted_list(limit=10)
    first_seen = {row.number: row.first_seen_at for row in first}

    gateway.wanted = ["W-2", "W-3"]
    report = await _executor(repo, gateway, Clock()).run()

    second, total = await repo.javlibrary_wanted_list(limit=10)
    assert total == 2 and {row.number for row in second} == {"W-2", "W-3"}
    assert (report.wanted_added, report.wanted_removed) == (1, 1)
    assert {row.number: row.first_seen_at for row in second}["W-2"] == first_seen["W-2"]


# --- 写成功但没记账 (应答丢失 / 记账前进程被杀): 写前先记「准备写」, 下次按账号现状核实 ---


class LostReply(FakeGateway):
    """写请求生效 (``applied``) 或没生效, 然后按 ``error`` 失败; ``lose`` 里的写接口 id 才这样."""

    lose: frozenset[str] = frozenset()
    applied = True
    error: BaseException = ItemFailed("timeout")

    async def write(self, kind: StateKind, ajax_id: str, *, add: bool, video_code: str | None = None) -> None:
        if ajax_id not in self.lose:
            await super().write(kind, ajax_id, add=add, video_code=video_code)
            return
        if self.applied:
            await super().write(kind, ajax_id, add=add, video_code=video_code)
        raise self.error


async def _nothing_played() -> set[str]:
    return set()


async def _sync(repo: Repository, gateway: FakeGateway, **kw: Any) -> None:
    """只看「拥有」的一次同步."""
    kw.setdefault("played_numbers", _nothing_played)
    await _executor(repo, gateway, Clock(), _cfg(include_deleted=True), **kw).run()


@pytest.mark.parametrize(
    ("lost", "error"),
    [
        ("1", ItemFailed("timeout")),  # 本次运行第一部 (还没核对过)
        ("2", ItemFailed("timeout")),  # 核对过之后的
        ("1", asyncio.CancelledError()),  # 写成后、记账前进程没了
        ("2", asyncio.CancelledError()),
        ("1", SyncStopped(StopReason.UNREACHABLE)),
    ],
)
async def test_a_write_that_took_effect_without_a_reply_is_recorded_next_run(
    repo: Repository, lost: str, error: BaseException
) -> None:
    await _film(repo, "AAA-001", ajax_id="1")
    await _film(repo, "BBB-002", ajax_id="2")
    gateway = LostReply(site={"AAA-001": "1", "BBB-002": "2"})
    gateway.lose, gateway.error = frozenset({lost}), error
    number = {"1": "AAA-001", "2": "BBB-002"}[lost]

    if isinstance(error, asyncio.CancelledError):
        with pytest.raises(asyncio.CancelledError):
            await _sync(repo, gateway)
    else:
        await _sync(repo, gateway)
    assert (await repo.javlibrary_ledger())[number].owned is None
    gateway.lose = frozenset()
    await _sync(repo, gateway)

    row = (await repo.javlibrary_ledger())[number]
    assert row.owned is True and row.owned_pending is None
    assert row.synced_at is not None and row.last_error is None
    assert [w for w in gateway.writes if w[1] == lost] == [(OWN, lost, True)]  # 没有重复写

    await _sync(repo, gateway, deleted_numbers=_evidence(number))  # 影片记录还在: 不算删除
    assert gateway.state[number] == {OWN}


async def test_a_recovered_add_is_undone_when_the_film_is_deleted(repo: Repository) -> None:
    await repo.javlibrary_ledger_save(
        LedgerEntry(number="DEL-001", ajax_id="9", page_number="DEL-001", owned_pending=True)
    )
    gateway = FakeGateway(site={"DEL-001": "9"}, owned=["DEL-001"])  # 上次写成了, 之后片删了

    await _sync(repo, gateway, deleted_numbers=_evidence("DEL-001"))

    assert gateway.writes == [(OWN, "9", False)]


async def test_a_removal_that_took_effect_without_a_reply_is_recorded_next_run(repo: Repository) -> None:
    await repo.javlibrary_ledger_save(
        LedgerEntry(number="DEL-001", ajax_id="9", page_number="DEL-001", owned=True, watched=True)
    )
    gateway = LostReply(site={"DEL-001": "9"}, owned=["DEL-001"], watched=["DEL-001"])
    gateway.lose = frozenset({"9"})

    await _sync(repo, gateway, deleted_numbers=_evidence("DEL-001"))
    assert (await repo.javlibrary_ledger())["DEL-001"].owned_pending is False
    gateway.state["DEL-001"] = {WATCH}
    await _sync(repo, gateway, deleted_numbers=_evidence("DEL-001"))

    row = (await repo.javlibrary_ledger())["DEL-001"]
    assert (row.owned, row.owned_pending) == (False, None)
    gateway.state["DEL-001"].add(OWN)  # 之后用户自己又标上
    gateway.lose = frozenset()
    gateway.writes.clear()
    await _sync(repo, gateway, deleted_numbers=_evidence("DEL-001"))
    assert gateway.writes == []


async def test_a_write_that_did_not_take_effect_is_written_again(repo: Repository) -> None:
    await _film(repo, "AAA-001", ajax_id="1")
    gateway = LostReply(site={"AAA-001": "1"})
    gateway.lose, gateway.applied = frozenset({"1"}), False

    await _sync(repo, gateway)
    row = (await repo.javlibrary_ledger())["AAA-001"]
    assert (row.owned, row.owned_pending) == (None, True)
    gateway.lose = frozenset()
    await _sync(repo, gateway)

    assert gateway.writes == [(OWN, "1", True)]
    row = (await repo.javlibrary_ledger())["AAA-001"]
    assert (row.owned, row.owned_pending) == (True, None)


@pytest.mark.parametrize(
    "error",
    [
        ItemFailed("site_error_-2"),
        ItemFailed("http_404"),
        SyncStopped(StopReason.LOGIN_LOST),
        SyncStopped(StopReason.WRITE_REJECTED),
        SyncStopped(StopReason.BUDGET_EXHAUSTED),
    ],
)
async def test_a_mark_the_user_sets_after_our_rejected_write_is_not_ours(
    repo: Repository, error: BaseException
) -> None:
    await _film(repo, "AAA-001", ajax_id="1")
    gateway = LostReply(site={"AAA-001": "1"})
    gateway.lose, gateway.applied, gateway.error = frozenset({"1"}), False, error

    await _sync(repo, gateway)
    assert (await repo.javlibrary_ledger())["AAA-001"].owned_pending is None
    gateway.state["AAA-001"] = {OWN}  # 用户自己标的
    gateway.lose = frozenset()
    await _sync(repo, gateway)

    assert (await repo.javlibrary_ledger())["AAA-001"].owned is None


async def test_a_pending_write_that_did_not_show_up_is_forgotten_even_without_a_new_write(repo: Repository) -> None:
    """准备写的没在账号上出现, 之后也不打算再写 (没播放了): 清掉, 用户以后手工标的不认作我们的."""
    await _film(repo, "AAA-001", ajax_id="1")
    await repo.javlibrary_ledger_save(
        LedgerEntry(number="AAA-001", ajax_id="1", page_number="AAA-001", owned=True, watched_pending=True)
    )
    gateway = FakeGateway(site={"AAA-001": "1"}, owned=["AAA-001"])

    await _sync(repo, gateway)
    gateway.state["AAA-001"].add(WATCH)
    await _sync(repo, gateway)

    row = (await repo.javlibrary_ledger())["AAA-001"]
    assert (row.watched, row.watched_pending) == (None, None)


async def test_marks_the_user_already_had_are_never_taken_over(repo: Repository) -> None:
    await _film(repo, "AAA-001", ajax_id="1")
    await repo.javlibrary_ledger_save(LedgerEntry(number="AAA-001", ajax_id="1", page_number="AAA-001"))
    gateway = FakeGateway(site={"AAA-001": "1"}, owned=["AAA-001"])

    await _sync(repo, gateway)

    assert gateway.writes == []
    assert (await repo.javlibrary_ledger())["AAA-001"].owned is None


async def test_a_successful_write_leaves_nothing_pending(repo: Repository) -> None:
    await _film(repo, "AAA-001", ajax_id="1")
    await _film(repo, "BBB-002", ajax_id="2")
    gateway = FakeGateway(site={"AAA-001": "1", "BBB-002": "2"})

    await _executor(repo, gateway, Clock()).run()

    for row in (await repo.javlibrary_ledger()).values():
        assert (row.owned, row.watched, row.owned_pending, row.watched_pending) == (True, True, None, None)

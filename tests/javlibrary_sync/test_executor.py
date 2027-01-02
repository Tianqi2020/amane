"""同步执行器: 假站点 + 真实片库 (SQLite). 间隔用可注入的睡眠与随机数, 不真等."""

import asyncio
from collections.abc import AsyncGenerator, Awaitable, Callable
from contextlib import asynccontextmanager
from dataclasses import replace
from datetime import UTC, datetime, timedelta
from typing import Any

import pytest

from amane.config import JavlibrarySyncConfig
from amane.db.discard import DiscardRecord
from amane.db.repos import LedgerEntry
from amane.db.repository import Repository
from amane.javlibrary_sync.codes import fold_key
from amane.javlibrary_sync.diffs import DiffAction, DiffCategory
from amane.javlibrary_sync.errors import ItemFailed, StopReason, SyncStopped
from amane.javlibrary_sync.executor import (
    ALREADY,
    LOCAL_CHANGED,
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

    async def write(
        self,
        kind: StateKind,
        ajax_id: str,
        *,
        add: bool,
        video_code: str | None = None,
        confirm: Callable[[], Awaitable[bool]] | None = None,
    ) -> bool:
        if confirm is not None and not await confirm():
            return False
        self.calls.append(("write", kind, ajax_id, add))
        error = self.fail_write(kind, ajax_id, add)
        if error is not None:
            raise error
        self.writes.append((kind, ajax_id, add))
        if self.ignore_writes:
            return True
        for number, known in self.site.items():
            if known == ajax_id:
                marks = self.state.setdefault(number, set())
                if add:
                    marks.add(kind)
                else:
                    marks.discard(kind)
        return True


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


async def _decide(
    repo: Repository, number: str, category: DiffCategory, action: DiffAction = DiffAction.TO_CLOUD
) -> None:
    """记一条用户批准的、待执行的决定."""
    await repo.javlibrary_decisions_add("test", [(number, category.value, action.value, "pending")], datetime.now(UTC))


async def _approve_local(repo: Repository, *, watched: bool) -> None:
    """模拟用户把「本地有、账号没标」全部选成「本地同步到账号」."""
    pending = {(fold_key(d.number), d.category) for d in await repo.javlibrary_decisions(["pending"])}
    seen = {fold_key(m.number) for m in await repo.watch_marks()}
    for number, film in sorted((await repo.javlibrary_library_view()).films.items()):
        wanted = [DiffCategory.OWNED_LOCAL_ONLY] if film.owned else []
        if watched and fold_key(number) in seen:
            wanted.append(DiffCategory.WATCHED_LOCAL_ONLY)
        for category in wanted:
            if (fold_key(number), category.value) not in pending:
                await _decide(repo, number, category)


class Approving(SyncExecutor):
    approve = True
    approve_watched = True

    async def run(self) -> Any:
        if self.approve:
            await _approve_local(self._repo, watched=self.approve_watched)
        return await super().run()


def _executor(
    repo: Repository,
    gateway: FakeGateway,
    clock: Clock,
    cfg: JavlibrarySyncConfig | None = None,
    *,
    approve: bool = True,
    approve_watched: bool = True,
    **kw: Any,
) -> SyncExecutor:
    executor = Approving(repo, gateway, cfg or _cfg(), sleep=clock.sleep, uniform=clock.uniform, **kw)  # type: ignore[arg-type]
    executor.approve, executor.approve_watched = approve, approve_watched
    return executor


async def _film(
    repo: Repository,
    number: str,
    *,
    code: str | None = None,
    ajax_id: str | None = None,
    page_number: str | None = None,
    video: bool = True,
    watched: bool = True,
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
    if video:
        await repo.create_media_file(1, path=f"/lib/{number}.mp4", number=number, metadata_id=meta.id)
    if watched:
        await repo.watch_marks_set_javlibrary([number])
    return meta.id


async def _discard(repo: Repository, metadata_id: int) -> None:
    record = DiscardRecord(reasons=["画质差"], comment="", archives=[])
    assert await repo.apply_metadata_discard(metadata_id, record, []) is not None


def _lookups(gateway: FakeGateway) -> list[tuple[Any, ...]]:
    return [c for c in gateway.calls if c[0] in ("detail", "search")]


async def test_nothing_is_written_without_a_decision_and_the_account_is_stored(repo: Repository) -> None:
    await _film(repo, "AAA-001", ajax_id="11")
    gateway = FakeGateway(site={"AAA-001": "11"}, owned=["BBB-002"], watched=["BBB-002"], wanted=["WWW-009"])

    report = await _executor(repo, gateway, Clock(), _cfg(include_deleted=True), approve=False).run()

    assert report.stopped is None and gateway.writes == []
    assert (report.planned_add, report.planned_remove) == (0, 0)
    assert (report.owned_listed, report.watched_listed, report.wanted_listed) == (1, 1, 1)
    rows = {r.number: (r.owned, r.watched, r.wanted) for r in await repo.javlibrary_remote_rows()}
    assert rows == {"BBB-002": (True, True, False), "WWW-009": (False, False, True)}
    assert await repo.javlibrary_remote_read_at() is not None
    wanted, total = await repo.javlibrary_wanted_list(limit=10)
    assert total == 1 and wanted[0].number == "WWW-009"


async def test_approved_writes_go_out_and_finish_the_decisions(repo: Repository) -> None:
    await _film(repo, "AAA-001", ajax_id="11")
    gateway = FakeGateway(site={"AAA-001": "11", "BBB-002": "22"}, owned=["BBB-002"])
    await _decide(repo, "BBB-002", DiffCategory.OWNED_CLOUD_ONLY)

    report = await _executor(repo, gateway, Clock()).run()

    assert sorted(gateway.writes, key=lambda w: (w[1], w[0].value)) == [
        (OWN, "11", True),
        (WATCH, "11", True),
        (OWN, "22", False),
    ]
    assert (report.added, report.removed, report.failed) == (2, 1, 0)
    assert {d.status for d in await repo.javlibrary_decisions()} == {"done"}
    rows = {r.number: (r.owned, r.watched) for r in await repo.javlibrary_remote_rows()}
    assert rows == {"AAA-001": (True, True), "BBB-002": (False, False)}
    assert report.ajax_sources["snapshot"] == 1


async def test_decisions_already_true_or_no_longer_holding_are_not_written(repo: Repository) -> None:
    await _film(repo, "AAA-001", ajax_id="11")  # 账号已经标了
    await _film(repo, "BBB-002", ajax_id="22")  # 批准撤拥有之后片又回来了
    gateway = FakeGateway(site={"AAA-001": "11", "BBB-002": "22"}, owned=["AAA-001", "BBB-002"])
    await _decide(repo, "AAA-001", DiffCategory.OWNED_LOCAL_ONLY)
    await _decide(repo, "BBB-002", DiffCategory.OWNED_CLOUD_ONLY)

    report = await _executor(repo, gateway, Clock(), approve=False).run()

    assert gateway.writes == [] and report.planned_add == 0 and report.planned_remove == 0
    outcomes = {d.number: (d.status, d.error) for d in await repo.javlibrary_decisions()}
    assert outcomes == {"AAA-001": ("done", ALREADY), "BBB-002": ("failed", LOCAL_CHANGED)}


async def test_watched_is_refreshed_after_the_lists_are_read(repo: Repository) -> None:
    calls: list[str] = []

    async def refresh() -> Any:
        calls.append("emby")
        return None

    await _executor(repo, FakeGateway(), Clock(), refresh_watched=refresh).run()

    assert calls == ["emby"]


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
    await _decide(repo, "DEL-001", DiffCategory.OWNED_CLOUD_ONLY)
    gateway = FakeGateway(site={"DEL-001": "9"}, owned=["DEL-001"])
    gateway.ignore_writes = True

    report = await _executor(repo, gateway, Clock()).run()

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

    async def write(
        self,
        kind: StateKind,
        ajax_id: str,
        *,
        add: bool,
        video_code: str | None = None,
        confirm: Callable[[], Awaitable[bool]] | None = None,
    ) -> bool:
        if ajax_id not in self.lose:
            return await super().write(kind, ajax_id, add=add, video_code=video_code, confirm=confirm)
        if self.applied:
            await super().write(kind, ajax_id, add=add, video_code=video_code, confirm=confirm)
        raise self.error


async def _sync(repo: Repository, gateway: FakeGateway, **kw: Any) -> None:
    """只看「拥有」的一次同步."""
    await _executor(repo, gateway, Clock(), approve_watched=False, **kw).run()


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
    assert gateway.state[number] == {OWN}


async def test_a_removal_that_took_effect_without_a_reply_is_recorded_next_run(repo: Repository) -> None:
    await repo.javlibrary_ledger_save(
        LedgerEntry(number="DEL-001", ajax_id="9", page_number="DEL-001", owned=True, watched=True)
    )
    gateway = LostReply(site={"DEL-001": "9"}, owned=["DEL-001"], watched=["DEL-001"])
    gateway.lose = frozenset({"9"})
    await _decide(repo, "DEL-001", DiffCategory.OWNED_CLOUD_ONLY)

    await _sync(repo, gateway)
    assert (await repo.javlibrary_ledger())["DEL-001"].owned_pending is False
    gateway.state["DEL-001"] = {WATCH}
    await _sync(repo, gateway)

    row = (await repo.javlibrary_ledger())["DEL-001"]
    assert (row.owned, row.owned_pending) == (False, None)
    gateway.state["DEL-001"].add(OWN)  # 之后用户自己又标上
    gateway.lose = frozenset()
    gateway.writes.clear()
    await _sync(repo, gateway)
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


async def test_the_same_write_approved_twice_goes_out_once(repo: Repository) -> None:
    """本地拥有、账号没标、账号想要的片落在两类里, 两类都批准 (或同一条提交了两次): 只写一次, 决定一起记完成."""
    await _film(repo, "AAA-001", ajax_id="11", watched=False)
    gateway = FakeGateway(site={"AAA-001": "11"}, wanted=["AAA-001"])
    for category in (DiffCategory.OWNED_LOCAL_ONLY, DiffCategory.WANTED_CLOUD_OWNED, DiffCategory.OWNED_LOCAL_ONLY):
        await _decide(repo, "AAA-001", category)

    report = await _executor(repo, gateway, Clock(), approve=False).run()

    assert gateway.writes == [(OWN, "11", True)] and (report.planned_add, report.added) == (1, 1)
    assert [d.status for d in await repo.javlibrary_decisions()] == ["done"] * 3


async def test_local_state_is_checked_again_before_each_film(repo: Repository) -> None:
    """运行中途本地变成拥有 (下载回来了): 那部撤拥有的决定不写, 记 local_changed."""
    await _film(repo, "AAA-001", ajax_id="11", watched=False)
    gateway = FakeGateway(site={"AAA-001": "11", "BBB-002": "22"}, owned=["BBB-002"])
    await _decide(repo, "AAA-001", DiffCategory.OWNED_LOCAL_ONLY)
    await _decide(repo, "BBB-002", DiffCategory.OWNED_CLOUD_ONLY)

    async def arrives(done: int, total: int, key: str) -> None:
        if key == "BBB-002":
            await _film(repo, "BBB-002", ajax_id="22", watched=False)

    report = await _executor(repo, gateway, Clock(), approve=False, progress=arrives).run()

    assert gateway.writes == [(OWN, "11", True)] and report.removed == 0
    outcomes = {d.number: (d.status, d.error) for d in await repo.javlibrary_decisions()}
    assert outcomes == {"AAA-001": ("done", None), "BBB-002": ("failed", LOCAL_CHANGED)}


async def _cancel_all(repo: Repository) -> None:
    await repo.javlibrary_decisions_delete([d.id for d in await repo.javlibrary_decisions(["pending"])])


async def test_a_decision_cancelled_during_the_wait_is_not_written(repo: Repository) -> None:
    """两部之间要等十几秒: 第一部写完后的等待里清掉第二部的决定, 第二部连站点都不查."""
    for number, ajax_id in (("AAA-001", "11"), ("BBB-002", "22")):
        await _film(repo, number, ajax_id=None, watched=False)
        await _decide(repo, number, DiffCategory.OWNED_LOCAL_ONLY)
    gateway = FakeGateway(site={"AAA-001": "11", "BBB-002": "22"})
    between_films = float(_cfg().interval_max_s)

    class Cancelling(Clock):
        async def sleep(self, seconds: float) -> None:
            if gateway.writes and seconds == between_films:
                rows = await repo.javlibrary_decisions(["pending"])
                await repo.javlibrary_decisions_delete([d.id for d in rows if d.number == "BBB-002"])
            await super().sleep(seconds)

    clock = Cancelling()
    await _executor(repo, gateway, clock, approve=False).run()

    assert between_films in clock.slept and gateway.writes == [(OWN, "11", True)]
    assert all("BBB-002" not in call and _code("BBB-002") not in call for call in _lookups(gateway))


async def test_a_decision_cancelled_right_before_the_write_is_not_written(repo: Repository) -> None:
    await _film(repo, "AAA-001", ajax_id=None, watched=False)
    await _decide(repo, "AAA-001", DiffCategory.OWNED_LOCAL_ONLY)

    class Cancelling(FakeGateway):
        async def search(self, number: str) -> SearchHit:
            await _cancel_all(repo)
            return await super().search(number)

    gateway = Cancelling(site={"AAA-001": "11"})
    report = await _executor(repo, gateway, Clock(), approve=False).run()

    assert _lookups(gateway) and gateway.writes == [] and (report.added, report.stopped) == (0, None)


async def test_a_decision_cancelled_while_the_page_is_reopened_is_not_written(repo: Repository) -> None:
    """网关写之前还要重开详情页 (排站点限速): 那时取消的不写, 账本不留「准备写」, 不算失败."""
    await _film(repo, "AAA-001", ajax_id="11", code="javaaa001", watched=False)
    await _decide(repo, "AAA-001", DiffCategory.OWNED_LOCAL_ONLY)

    class Reopening(FakeGateway):
        async def fetch_detail(self, video_code: str) -> DetailState:
            await _cancel_all(repo)
            return await super().fetch_detail(video_code)

        async def write(
            self,
            kind: StateKind,
            ajax_id: str,
            *,
            add: bool,
            video_code: str | None = None,
            confirm: Callable[[], Awaitable[bool]] | None = None,
        ) -> bool:
            assert video_code is not None
            await self.fetch_detail(video_code)
            return await super().write(kind, ajax_id, add=add, video_code=video_code, confirm=confirm)

    gateway = Reopening(site={"AAA-001": "11"})
    report = await _executor(repo, gateway, Clock(), approve=False).run()

    assert _lookups(gateway) and gateway.writes == []
    assert (report.added, report.failed, report.stopped) == (0, 0, None)
    row = (await repo.javlibrary_ledger())["AAA-001"]
    assert row.owned_pending is None and row.last_error is None


# --- Q355: 半份清单、首部第二个写入失败、整表读 ---


class Truncated(FakeGateway):
    """「已拥有」清单第 ``empty_page`` 页解析出 0 条; ``pager`` 覆盖分页器给出的末页."""

    empty_page = 0
    pager: int | None = None

    async def fetch_list(self, kind: ListKind, page: int) -> ListPage:
        got = await super().fetch_list(kind, page)
        if kind is not ListKind.OWNED:
            return got
        if page == self.empty_page:
            got = replace(got, entries=())
        if self.pager is not None:
            got = replace(got, last_page=self.pager)
        return got


@pytest.mark.parametrize(("empty_page", "pager"), [(2, None), (3, None), (0, 1), (1, 1)])
async def test_incomplete_list_is_not_stored_and_nothing_is_decided(
    repo: Repository, empty_page: int, pager: int | None
) -> None:
    owned = [f"AAA-{i:03d}" for i in range(1, 2 * PAGE_SIZE + 6)]
    gateway = Truncated(site={n: n for n in owned}, owned=owned)
    gateway.empty_page, gateway.pager = empty_page, pager
    await _decide(repo, owned[-1], DiffCategory.OWNED_CLOUD_ONLY)

    report = await _executor(repo, gateway, Clock(), approve=False).run()

    assert report.stopped is StopReason.PAGE_UNRECOGNIZED and gateway.writes == []
    assert await repo.javlibrary_remote_read_at() is None
    assert [d.status for d in await repo.javlibrary_decisions()] == ["pending"]


async def test_second_write_of_the_first_film_fails_so_the_first_is_verified_before_it_counts(
    repo: Repository,
) -> None:
    await _film(repo, "AAA-001", ajax_id="11", code=_code("AAA-001"))
    gateway = FakeGateway(site={"AAA-001": "11"})
    gateway.fail_write = lambda kind, *_: ItemFailed("timeout") if kind is WATCH else None
    await _decide(repo, "AAA-001", DiffCategory.OWNED_LOCAL_ONLY)
    await _decide(repo, "AAA-001", DiffCategory.WATCHED_LOCAL_ONLY)

    report = await _executor(repo, gateway, Clock(), approve=False).run()

    assert (report.added, report.failed) == (1, 1)
    write_at = gateway.calls.index(("write", OWN, "11", True))
    assert ("detail", _code("AAA-001")) in gateway.calls[write_at:]
    row = (await repo.javlibrary_ledger())["AAA-001"]
    assert (row.owned, row.owned_pending, row.last_error) == (True, None, "timeout")
    assert sorted(d.status for d in await repo.javlibrary_decisions()) == ["done", "failed"]


async def test_second_write_fails_and_the_first_does_not_verify_so_it_is_not_recorded_as_written(
    repo: Repository,
) -> None:
    await _film(repo, "AAA-001", ajax_id="11", code=_code("AAA-001"))
    gateway = FakeGateway(site={"AAA-001": "11"})
    gateway.ignore_writes = True
    gateway.fail_write = lambda kind, *_: ItemFailed("timeout") if kind is WATCH else None
    await _decide(repo, "AAA-001", DiffCategory.OWNED_LOCAL_ONLY)
    await _decide(repo, "AAA-001", DiffCategory.WATCHED_LOCAL_ONLY)

    report = await _executor(repo, gateway, Clock(), approve=False).run()

    assert report.stopped is StopReason.WRITE_UNVERIFIED and report.added == 0
    row = (await repo.javlibrary_ledger())["AAA-001"]
    assert (row.owned, row.owned_pending) == (None, True)
    assert sorted(d.status for d in await repo.javlibrary_decisions()) == ["failed", "pending"]


async def test_checking_for_cancellation_does_not_reread_all_decisions(
    repo: Repository, monkeypatch: pytest.MonkeyPatch
) -> None:
    numbers = ["AAA-001", "AAA-002", "AAA-003"]
    for number in numbers:
        await _film(repo, number, ajax_id=number, watched=False)
        await _decide(repo, number, DiffCategory.OWNED_LOCAL_ONLY)
    gateway = FakeGateway(site={n: n for n in numbers})
    original = repo.javlibrary_decisions
    reads: list[int] = []

    async def counting(*args: Any) -> Any:
        rows = await original(*args)
        reads.append(len(rows))
        return rows

    monkeypatch.setattr(repo, "javlibrary_decisions", counting)
    report = await _executor(repo, gateway, Clock(), approve=False).run()

    assert report.added == 3 and reads == [3]


# --- Q377 (G07-02): 决定清掉时写请求在通道里 ---


async def test_a_write_that_went_out_after_the_cancel_stays_in_the_history(repo: Repository) -> None:
    """``confirm`` 已经通过之后决定被清掉、写请求照样出去了: 决定历史里要有这次写入."""
    await _film(repo, "AAA-001", ajax_id="11", watched=False)
    await _decide(repo, "AAA-001", DiffCategory.OWNED_LOCAL_ONLY)

    class Queued(FakeGateway):
        async def write(
            self,
            kind: StateKind,
            ajax_id: str,
            *,
            add: bool,
            video_code: str | None = None,
            confirm: Callable[[], Awaitable[bool]] | None = None,
        ) -> bool:
            if confirm is not None and not await confirm():
                return False
            await _cancel_all(repo)
            return await super().write(kind, ajax_id, add=add, video_code=video_code)

    gateway = Queued(site={"AAA-001": "11"})
    report = await _executor(repo, gateway, Clock(), approve=False).run()

    assert gateway.writes == [(OWN, "11", True)]
    history = await repo.javlibrary_decisions()
    assert [(d.number, d.status, d.error) for d in history] == [("AAA-001", "done", "cancel_too_late")]
    # 「已取消但已写」(N-07⑧): 任务结果和账本也要算上这次写入
    assert report.added == 1
    assert "AAA-001" in await repo.javlibrary_ledger()


async def test_half_a_wanted_list_keeps_the_stored_wanted_rows(repo: Repository) -> None:
    """(Q355) 后面某份清单读不全时, 上次存的想要清单不动, 前面读全的清单也不拿来存快照."""
    await repo.javlibrary_wanted_replace([("WWW-001", "javwww001"), ("WWW-002", "javwww002")])

    class HalfWanted(FakeGateway):
        async def fetch_list(self, kind: ListKind, page: int) -> ListPage:
            got = await super().fetch_list(kind, page)
            return replace(got, entries=(), total=2) if kind is ListKind.WANTED else got

    report = await _executor(repo, HalfWanted(wanted=["WWW-001"]), Clock(), approve=False).run()

    assert report.stopped is StopReason.PAGE_UNRECOGNIZED
    assert await repo.javlibrary_wanted_count() == 2 and await repo.javlibrary_remote_read_at() is None

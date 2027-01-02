"""依赖项的检查、更新与自动更新的规则."""

from __future__ import annotations

import asyncio
from dataclasses import dataclass, field
from datetime import UTC, datetime, timedelta
from typing import TYPE_CHECKING

import pytest

from amane import failures
from amane.config import HotSettings
from amane.config.manager import AutoUpdatable, DependenciesConfig
from amane.dependencies.base import (
    Context,
    Dependency,
    DependencyAction,
    DependencyError,
    DependencyKind,
    DependencyState,
    Latest,
    Probe,
    TrialError,
)
from amane.dependencies.fetch import FetchError
from amane.dependencies.journal import Journal
from amane.dependencies.records import Choice, RecordBook
from amane.dependencies.service import DependencyBusy, DependencyService, UnknownDependency
from tests.dependencies.fakes import Site
from tests.helpers import wait_until

if TYPE_CHECKING:
    from pathlib import Path

    from amane.dependencies.base import Report

UPDATE = DependencyAction.UPDATE


class Fake(Dependency):
    """``answers`` 是官方依次给出的最新版或错误, 最后一个一直用下去."""

    kind = DependencyKind.MANAGED

    def __init__(self, context: Context, name: str = "mihomo", *answers: str | Exception) -> None:
        super().__init__(context)
        self.name = name
        self.version = "1.0"
        self.answers = list(answers) or ["1.0"]
        self.state = DependencyState.READY
        self.used = True
        self.in_use: str | None = None
        self.fails: Exception | None = None
        self.release = asyncio.Event()
        self.release.set()
        self.asked = 0
        self.tried: list[str] = []

    def wanted(self) -> bool:
        return self.used

    async def probe(self) -> Probe:
        return Probe(state=self.state, version=self.version)

    async def latest(self) -> Latest | None:
        self.asked += 1
        answer = self.answers.pop(0) if len(self.answers) > 1 else self.answers[0]
        if isinstance(answer, Exception):
            raise answer
        return Latest(answer, f"https://notes.example/{answer}")

    async def busy(self) -> str | None:
        return self.in_use

    async def update(self, latest: Latest, report: Report) -> None:
        self.tried.append(latest.version)
        report.step(f"下载 {latest.version}")
        report.progress(1, 2)
        await self.release.wait()
        if self.fails is not None:
            raise self.fails
        self.version = latest.version

    async def act(self, action: DependencyAction, report: Report) -> None:
        if action is DependencyAction.STOP:
            self.state = DependencyState.STOPPED
        else:
            await super().act(action, report)


@dataclass
class Bench:
    folder: Path
    settings: DependenciesConfig = field(default_factory=DependenciesConfig)
    clock: datetime = datetime(2026, 1, 1, tzinfo=UTC)
    items: list[Fake] = field(default_factory=list)

    def __post_init__(self) -> None:
        self.records = RecordBook(self.folder)
        self.context = Context(lambda: self.hot, self.folder, Site(), self.records)
        self.service = DependencyService(
            self.items, lambda: self.hot, self.records, Journal(self.folder / "logs"), now=lambda: self.clock
        )

    @property
    def hot(self) -> HotSettings:
        return HotSettings(dependencies=self.settings)

    def add(self, name: str = "mihomo", *answers: str | Exception) -> Fake:
        item = Fake(self.context, name, *answers)
        self.items.append(item)
        return item

    async def settled(self) -> None:
        """等正在做的操作做完."""

        async def idle() -> bool:
            rows = (await self.service.overview()).rows
            return not any(row.operation and not row.operation.finished_at for row in rows)

        await wait_until(idle, interval=0)

    async def tick(self, *, days: float = 0) -> None:
        self.clock += timedelta(days=days)
        await self.service.tick()
        await self.settled()

    def said(self, name: str = "mihomo") -> list[tuple[str, str]]:
        return [(entry.level, entry.text) for entry in self.service.journal.read(name, 100)]


@pytest.fixture
def bench(tmp_path: Path) -> Bench:
    return Bench(tmp_path)


@pytest.mark.asyncio
async def test_checks_every_given_number_of_days(bench: Bench) -> None:
    item, unused = bench.add("mihomo"), bench.add("ollama")
    unused.used = False
    bench.settings.check_every_days = 3
    await bench.tick()
    assert (item.asked, unused.asked) == (1, 0)  # 第一次就检查; 现在用不到的不查
    await bench.tick(days=2.9)
    assert item.asked == 1
    bench.settings.check_every_days = 2
    await bench.tick()
    assert item.asked == 2
    overview = await bench.service.overview()
    assert overview.next_check_at == bench.clock + timedelta(days=2) and not overview.due


@pytest.mark.asyncio
async def test_periodic_checks_can_be_turned_off(bench: Bench) -> None:
    item = bench.add("mihomo", "2.0")
    bench.settings = DependenciesConfig(check_updates=False, auto_update=[AutoUpdatable.MIHOMO])
    await bench.tick(days=100)
    assert item.asked == 0
    assert (await bench.service.overview()).next_check_at is None
    await bench.service.check()  # 自己点检查照样查, 但不自动更新
    await bench.tick()
    assert (item.asked, item.version) == (1, "1.0")
    assert bench.service.newer() == {"mihomo"}


@pytest.mark.asyncio
async def test_only_chosen_programs_update_themselves(bench: Bench) -> None:
    chosen, other = bench.add("mihomo", "2.0"), bench.add("ollama", "2.0")
    bench.settings.auto_update = [AutoUpdatable.MIHOMO]
    await bench.tick()
    assert (chosen.version, other.version) == ("2.0", "1.0")
    rows = {row.name: row for row in (await bench.service.overview()).rows}
    assert (rows["mihomo"].newer, rows["mihomo"].auto_update) == (False, True)
    assert (rows["ollama"].newer, rows["ollama"].auto_update) == (True, False)
    assert rows["ollama"].probe.actions == [UPDATE]
    assert bench.service.newer() == {"ollama"}


@pytest.mark.asyncio
async def test_auto_update_waits_until_it_is_not_in_use(bench: Bench) -> None:
    item = bench.add("mihomo", "2.0")
    bench.settings.auto_update = [AutoUpdatable.MIHOMO]
    item.in_use = "正在用"
    await bench.tick()
    assert item.tried == []
    with pytest.raises(DependencyBusy, match="正在用"):
        await bench.service.run("mihomo", UPDATE)
    item.in_use = None
    await bench.tick()
    assert (item.version, item.asked) == ("2.0", 2)  # 没有到检查的时间, 只在更新前再问一次


@pytest.mark.asyncio
async def test_version_that_does_not_work_is_not_tried_again(bench: Bench) -> None:
    item = bench.add("mihomo", "2.0", "2.0", "2.0", "2.1")
    bench.settings.auto_update = [AutoUpdatable.MIHOMO]
    item.fails = TrialError("新版起不来")
    for days in (0, 7):
        await bench.tick(days=days)
    assert item.tried == ["2.0"]
    assert ("error", "新版起不来") in bench.said()
    item.fails = None
    await bench.tick(days=7)
    assert item.version == "2.1"  # 出了更新的版本才继续


@pytest.mark.asyncio
async def test_failed_download_is_retried_after_the_next_check(bench: Bench) -> None:
    item = bench.add("mihomo", "2.0")
    bench.settings.auto_update = [AutoUpdatable.MIHOMO]
    item.fails = FetchError("HTTP 503")
    await bench.tick()
    await bench.tick()
    assert item.tried == ["2.0"]
    item.fails = None
    await bench.tick(days=7)
    assert item.version == "2.0"


@pytest.mark.asyncio
async def test_rolled_back_version_is_not_installed_automatically(bench: Bench) -> None:
    item = bench.add("mihomo", "2.0")
    bench.records.choose("mihomo", Choice(skipped="2.0"))
    bench.settings.auto_update = [AutoUpdatable.MIHOMO]
    await bench.tick()
    assert item.tried == []
    await bench.service.run("mihomo", UPDATE)  # 自己点更新不受影响
    await bench.settled()
    assert item.version == "2.0"


@pytest.mark.asyncio
async def test_progress_and_one_operation_at_a_time(bench: Bench) -> None:
    item = bench.add("mihomo", "2.0")
    await bench.service.check()
    item.release.clear()
    await bench.service.run("mihomo", UPDATE)
    await wait_until(lambda: item.tried, interval=0)
    row = (await bench.service.overview()).rows[0]
    assert row.operation is not None and row.probe.actions == []
    assert (row.operation.message, row.operation.done, row.operation.total) == ("下载 2.0", 1, 2)
    with pytest.raises(DependencyBusy, match="还没做完"):
        await bench.service.run("mihomo", DependencyAction.STOP)
    item.release.set()
    await bench.settled()
    row = (await bench.service.overview()).rows[0]
    assert row.operation is not None and row.operation.ok is True
    assert row.operation.message == "已从 1.0 更新到 2.0"


@pytest.mark.parametrize(
    ("answer", "says"),
    [
        (FetchError("HTTP 403"), "连不上官方网站 (HTTP 403)"),
        (DependencyError("GitHub 上没有正式版"), "GitHub 上没有正式版"),
    ],
)
@pytest.mark.asyncio
async def test_check_that_fails_is_shown(bench: Bench, answer: Exception, says: str) -> None:
    bench.add("mihomo", answer)
    good = bench.add("ollama", "2.0")
    await bench.service.check()
    bad, other = (await bench.service.overview()).rows
    assert bad.check is not None and bad.check.problem == says and not bad.newer
    assert other.newer and good.asked == 1
    assert bench.said() == [("warning", f"检查新版没有成功: {says}")]


@pytest.mark.asyncio
async def test_operations(bench: Bench) -> None:
    item = bench.add()
    await bench.service.run("mihomo", DependencyAction.STOP)
    await bench.settled()
    assert item.state is DependencyState.STOPPED
    await bench.service.run("mihomo", DependencyAction.ROLLBACK)
    await bench.settled()
    operation = (await bench.service.overview()).rows[0].operation
    assert operation is not None and (operation.ok, operation.message) == (False, "这一项没有这个操作")
    with pytest.raises(UnknownDependency, match="没有这个依赖项: x"):
        await bench.service.run("x", UPDATE)


@pytest.mark.asyncio
async def test_closing_stops_a_running_update(bench: Bench) -> None:
    item = bench.add("mihomo", "2.0")
    item.release.clear()
    bench.service.start()
    await bench.service.run("mihomo", UPDATE)
    await wait_until(lambda: item.tried, interval=0)
    await bench.service.aclose()
    assert item.version == "1.0"
    assert bench.said()[-1] == ("error", "程序关闭, 没有做完")


def test_journal_keeps_the_latest_and_skips_broken_lines(tmp_path: Path) -> None:
    journal = Journal(tmp_path / "logs")
    assert journal.read("x", 10) == []
    for number in range(9000):
        journal.write("x", f"第 {number} 条, " + "很长" * 20)
    with journal.path("x").open("a", encoding="utf-8") as out:
        out.write("{不完整\n")
    journal.write("x", "最后", "error")
    entries = journal.read("x", 3)
    assert [entry.text.split(",")[0] for entry in entries] == ["第 8999 条", "最后"]
    assert journal.path("x").stat().st_size < 1024 * 1024


@pytest.mark.asyncio
async def test_rollback_waits_until_it_is_not_in_use(bench: Bench) -> None:
    item = bench.add()
    item.in_use = "正在用"
    with pytest.raises(DependencyBusy, match="正在用"):
        await bench.service.run("mihomo", DependencyAction.ROLLBACK)
    assert (await bench.service.overview()).rows[0].operation is None


@pytest.mark.asyncio
async def test_failed_operation_raises_an_alert(bench: Bench, monkeypatch: pytest.MonkeyPatch) -> None:
    noted: list[str] = []
    cleared: list[str] = []
    monkeypatch.setattr(failures, "note", lambda key, *args, **kwargs: noted.append(key))
    monkeypatch.setattr(failures, "ok", cleared.append)
    item = bench.add("mihomo", "2.0")
    bench.settings.auto_update = [AutoUpdatable.MIHOMO]
    item.fails = FetchError("HTTP 503")
    await bench.tick()
    assert noted == ["dependency_operation:mihomo"]
    item.fails = None
    await bench.tick(days=7)
    assert "dependency_operation:mihomo" in cleared

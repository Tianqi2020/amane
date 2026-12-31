"""解密钥匙没导出过时旧文件先留着: 导出过或用户确认过才删 (Q357)."""

from __future__ import annotations

import asyncio
from dataclasses import replace
from types import SimpleNamespace
from typing import TYPE_CHECKING, cast
from unittest.mock import AsyncMock, Mock

import pytest
import pytest_asyncio
from sqlmodel import select

from amane.cloud115.apply import Applier
from amane.cloud115.classify import Classifier
from amane.cloud115.jobs import turn_upload
from amane.cloud115.jobs.records import JobTrouble
from amane.cloud115.plan import Cloud115PlanKind, DeleteStep
from amane.cloud115.repack.pipeline import batch_of
from amane.cloud115.scope import Scope
from amane.config.manager import DiscardPackKind
from amane.db.cloud115_models import (
    Cloud115KeyHold,
    Cloud115OpReason,
    Cloud115OriginalProblem,
    Cloud115OriginalStatus,
    Cloud115OriginalStep,
)
from amane.handlers.cloud115 import current_plan
from amane.library.rar import RarError, RarOpenError

from .bench import CONFIG, KEY, TARGET, VIDEO, Bench, archive

if TYPE_CHECKING:
    from pathlib import Path

    from amane.cloud115.apply import ApplyReport
    from amane.cloud115.jobs.records import JobContext
    from amane.db.cloud115_models import Cloud115Job, Cloud115Original
    from amane.db.repos.cloud115 import FileRow
    from amane.db.repository import Repository

OLD = "/片/ABC-001/ABC-001.rar"


@pytest_asyncio.fixture
async def bench(repo: Repository, fake_rar: str, tmp_path: Path) -> Bench:
    bench = Bench(repo, fake_rar, tmp_path / "work")
    bench.exported = False
    return bench


@pytest.mark.asyncio
async def test_old_file_stays_until_key_exported(bench: Bench) -> None:
    bench.courier.put(OLD, archive({"ABC-001.mp4": VIDEO}))
    await bench.scan()
    row = await bench.process(await bench.only())

    assert row.status == Cloud115OriginalStatus.VERIFIED
    assert bench.files() == {TARGET, OLD}
    assert bench.cloud.recycle == []


async def _held(bench: Bench) -> list[str]:
    return [hold.path for hold, _ in await bench.repo.cloud115_key_holds()]


async def _confirm(bench: Bench, *paths: str) -> int:
    holds = [hold for hold, _ in await bench.repo.cloud115_key_holds()]
    refs = [(hold.file_id, hold.key_id) for hold in holds if not paths or hold.path in paths]
    return await bench.repo.cloud115_confirm_holds(refs, by="ui", statement="界面按钮「确认删除旧文件」")


async def _waiting_row(bench: Bench) -> Cloud115Original:
    bench.courier.put(OLD, archive({"ABC-001.mp4": VIDEO}))
    await bench.scan()
    return await bench.process(await bench.only())


@pytest.mark.asyncio
async def test_waiting_is_listed_and_not_picked_again(bench: Bench) -> None:
    row = await _waiting_row(bench)

    assert (row.step, row.problem) == (Cloud115OriginalStep.PLACED, None)
    assert await _held(bench) == [OLD]
    assert await bench.rows() == []
    await bench.scan()  # 旧文件还在: 不当成撤销过, 也不重新打包
    kept = await bench.repo.cloud115_original(row.id or 0)
    assert kept is not None and (kept.status, kept.step) == (row.status, Cloud115OriginalStep.PLACED)
    assert await bench.rows() == [] and await _held(bench) == [OLD]


@pytest.mark.asyncio
async def test_confirmed_old_file_is_removed_and_recorded(bench: Bench) -> None:
    await _waiting_row(bench)

    assert await _confirm(bench) == 1
    row = await bench.process(await bench.only())

    assert (row.status, row.step) == (Cloud115OriginalStatus.VERIFIED, Cloud115OriginalStep.SWAPPED)
    assert bench.files() == {TARGET} and await _held(bench) == []
    async with bench.repo._session() as session:
        [record] = (await session.exec(select(Cloud115KeyHold))).all()
    assert (record.confirmed_by, record.statement, record.path) == ("ui", "界面按钮「确认删除旧文件」", OLD)
    assert record.confirmed_at is not None
    assert (bench.courier.downloads, bench.courier.uploads) == (1, 1)


@pytest.mark.asyncio
async def test_exporting_the_key_releases_the_old_file(bench: Bench) -> None:
    await _waiting_row(bench)

    await bench.repo.note_keys_exported([KEY.id])
    assert await _held(bench) == []
    row = await bench.process(await bench.only())

    assert row.step == Cloud115OriginalStep.SWAPPED and bench.files() == {TARGET}


@pytest.mark.asyncio
async def test_all_volumes_need_confirming(bench: Bench) -> None:
    content = archive({"ABC-001.mp4": VIDEO})
    bench.courier.put("/片/ABC-001.part1.rar", content)
    bench.courier.put("/片/ABC-001.part2.rar", archive({}))
    await bench.scan()
    await bench.process(await bench.only())

    await _confirm(bench, "/片/ABC-001.part1.rar")
    assert await bench.rows() == [] and bench.cloud.recycle == []
    await _confirm(bench)
    await bench.process(await bench.only())
    assert bench.files() == {TARGET}


@pytest.mark.asyncio
async def test_missing_pack_keeps_old_file(bench: Bench) -> None:
    """等的时候新包没了: 确认过也不删."""
    row = await _waiting_row(bench)
    await bench.cloud.delete(row.remote_id or "")

    await _confirm(bench)
    row = await bench.process(await bench.only())

    assert (row.status, row.problem) == (Cloud115OriginalStatus.PROBLEM, Cloud115OriginalProblem.CHANGED)
    assert bench.files() == {OLD}


@pytest.mark.asyncio
async def test_undone_swap_keeps_old_file(bench: Bench) -> None:
    row = await _waiting_row(bench)
    scope, classifier = Scope.from_config(CONFIG), Classifier.from_config(CONFIG)
    applier = Applier(
        bench.cloud,
        bench.repo,
        classifier,
        batch=7,
        scan_id=1,
        scope=scope,
        step_limit=None,
        page_size=100,
        read_only=lambda _: False,
    )
    assert await _confirm(bench) == 1
    await applier.undo(batch_of(row.id or 0))
    async with bench.repo._session() as session:  # 撤销就是改了主意: 以前的确认作废, 清单里也不再挂着
        [record] = (await session.exec(select(Cloud115KeyHold))).all()
    assert (record.confirmed_at, record.confirmed_by, record.statement) == (None, None, None)
    assert await _held(bench) == []
    await bench.repo.note_keys_exported([KEY.id])
    await bench.scan()

    for waiting in await bench.rows():
        await bench.process(waiting)

    assert OLD in bench.files()
    kept = await bench.repo.cloud115_original(row.id or 0)
    assert kept is not None and kept.status == Cloud115OriginalStatus.IGNORED


@pytest.mark.asyncio
async def test_organize_does_not_delete_packed_copies_before_export(bench: Bench) -> None:
    """整理清单里「装在新包里的副本」也是删原件: 同样要钥匙导出过或确认过."""
    bench.courier.put("/片/甲/ABC-001.mp4", VIDEO)
    bench.courier.put("/片/甲/ABC-001(1).mp4", VIDEO)
    await bench.scan()
    for row in await bench.rows():
        await bench.process(row)
    before = bench.files()
    assert len(before) == 3 and bench.cloud.recycle == []

    async def tidy() -> ApplyReport:
        plan = await current_plan(bench.repo, CONFIG, {})
        applier = Applier(
            bench.cloud,
            bench.repo,
            Classifier.from_config(CONFIG),
            batch=7,
            scan_id=1,
            scope=Scope.from_config(CONFIG),
            step_limit=None,
            page_size=100,
            read_only=lambda _: False,
        )
        return await applier.run(*plan.selected({Cloud115PlanKind.IDENTICAL}))

    report = await tidy()
    assert bench.files() == before and report.deleted == 0 and "钥匙还没导出" in " ".join(report.problems)
    assert set(await _held(bench)) == before - {TARGET}

    await _confirm(bench)
    for row in await bench.rows():
        await bench.process(row)
    await tidy()
    assert bench.files() == {TARGET}


@pytest.mark.asyncio
async def test_confirmation_is_void_once_the_content_changes(bench: Bench) -> None:
    row = await _waiting_row(bench)
    old = await bench.repo.cloud115_file(row.source_id)
    assert old is not None and row.remote_id is not None
    assert await _confirm(bench) == 1
    assert await bench.repo.cloud115_key_cleared(old, row.remote_id)

    changed = replace(old, size=old.size + 1)
    assert not await bench.repo.cloud115_key_cleared(changed, row.remote_id)

    async with bench.repo._session() as session:
        [record] = (await session.exec(select(Cloud115KeyHold))).all()
    assert (record.confirmed_at, record.size) == (None, changed.size)


@pytest.mark.asyncio
async def test_unknown_key_is_never_released_by_export(bench: Bench) -> None:
    """查不到新包用的是哪把钥匙: 导出钥匙不算数, 只能由用户确认."""
    bench.courier.put(OLD, archive({"ABC-001.mp4": VIDEO}))
    await bench.scan()
    [node] = [node for node in bench.cloud.nodes.values() if node.name == "ABC-001.rar"]
    file = cast(
        "FileRow", SimpleNamespace(id=node.id, size=3, sha1="AA", name=node.name, path=OLD, effective_number="A")
    )
    await bench.repo.note_keys_exported([KEY.id])

    assert not await bench.repo.cloud115_key_cleared(file, "no-such-pack")
    [(hold, _)] = await bench.repo.cloud115_key_holds()
    assert hold.key_id == ""

    assert await bench.repo.cloud115_confirm_holds([(hold.file_id, "")], by="ui", statement="确认") == 1
    assert await bench.repo.cloud115_key_cleared(file, "no-such-pack")


@pytest.mark.asyncio
async def test_clearing_ads_never_waits_for_a_key() -> None:
    """(fork) 云下载清广告走 ``retire(JUNK)``: 不是删换进新包的原件, 钥匙导没导出都照删."""
    applier = SimpleNamespace(_repo=Mock(cloud115_key_cleared=AsyncMock(return_value=False)))
    step = DeleteStep(Cloud115OpReason.JUNK, cast("FileRow", Mock()))

    assert await Applier._key_cleared(cast("Applier", applier), step)
    applier._repo.cloud115_key_cleared.assert_not_called()


@pytest.mark.asyncio
@pytest.mark.parametrize(
    ("error", "expected"),
    [(RarOpenError("打不开"), RarOpenError), (RarError("坏了"), JobTrouble)],
    ids=["local-fault", "bad-archive"],
)
async def test_pack_once_keeps_a_local_fault_apart_from_a_bad_pack(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, error: Exception, expected: type[Exception]
) -> None:
    """(fork) 转好的和重做的包上传都经 ``pack_once``: 打不开文件是本机的毛病, 原样抛给服务."""
    monkeypatch.setattr(turn_upload, "pack_files", AsyncMock(side_effect=error))
    ctx = SimpleNamespace(
        repo=Mock(cloud115_registered_pack=AsyncMock(return_value=None)),
        hot=Mock(),
        work=tmp_path / "work",
        disk=asyncio.Lock(),
    )

    with pytest.raises(expected):
        await turn_upload.pack_once(
            tmp_path / "out" / "ABC-001.rar",
            DiscardPackKind.ARCHIVE,
            (),
            None,
            cast("Cloud115Job", SimpleNamespace(number="ABC-001", variant="")),
            cast("JobContext", ctx),
        )

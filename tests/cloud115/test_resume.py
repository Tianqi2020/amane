"""同一批被程序重启打断后接着做: 清单按改过的现状重算, 只许比原来少; 结果数字、腾空的文件夹、原文件名接得上."""

from __future__ import annotations

from datetime import UTC, datetime, timedelta
from functools import partial
from typing import TYPE_CHECKING, Any, Literal

import pytest

from amane.cloud115.apply import Applier
from amane.cloud115.classify import Classifier
from amane.cloud115.guard import GuardedApi, read_only
from amane.cloud115.plan import Cloud115PlanKind
from amane.cloud115.scope import Scope
from amane.db.cloud115_models import Cloud115OpKind, Cloud115OpReason, Cloud115OpStatus

from .fake import FakeCloud115
from .test_flow import _cfg, _plan, _scan
from .test_intent import Killed, _kill_after

if TYPE_CHECKING:
    from amane.cloud115.apply import ApplyReport
    from amane.config.manager import Cloud115Config
    from amane.db.repository import Repository

pytestmark = [pytest.mark.asyncio(loop_scope="function"), pytest.mark.usefixtures("holds_ready")]

Mode = Literal["copy", "move"]

_REVIEW_AND_APPROVE = {Cloud115PlanKind.REVIEW, Cloud115PlanKind.APPROVED}
_ORGANIZE = {Cloud115PlanKind.JUNK, Cloud115PlanKind.IDENTICAL, Cloud115PlanKind.ORGANIZE_OTHER}
_WAITING = "/原档/待审核/"


def _unknown_source(mode: Mode) -> Cloud115Config:
    """定不了来源: 要先进「待审核」."""
    return _cfg(include_paths=["/片"], trusted_paths=["/片"], folder_rules=[], archive_mode=mode)


async def _applier(
    fake: FakeCloud115,
    repo: Repository,
    cfg: Cloud115Config,
    batch: int = 7,
    *,
    waited: list[float] | None = None,
    **changes: Any,
) -> Applier:
    async def sleep(seconds: float) -> None:
        if waited is not None:
            waited.append(seconds)

    scan = await repo.cloud115_latest_scan(finished=True)
    assert scan is not None and scan.id is not None
    args: dict[str, Any] = {"sleep": sleep, **changes}
    return Applier(
        GuardedApi(fake, repo, lambda: cfg),
        repo,
        Classifier.from_config(cfg),
        batch=batch,
        scan_id=scan.id,
        scope=Scope.from_config(cfg),
        step_limit=None,
        page_size=100,
        read_only=partial(read_only, cfg),
        **args,
    )


async def _run(
    fake: FakeCloud115, repo: Repository, cfg: Cloud115Config, kinds: set[Cloud115PlanKind], batch: int = 7
) -> ApplyReport:
    applier = await _applier(fake, repo, cfg, batch)
    assert await applier.recover()
    return await applier.run(*(await _plan(repo, cfg)).selected(kinds))


async def _killed_run(
    fake: FakeCloud115,
    repo: Repository,
    cfg: Cloud115Config,
    kinds: set[Cloud115PlanKind],
    method: str,
    batch: int = 7,
) -> None:
    _kill_after(fake, method)
    with pytest.raises(Killed):
        await _run(fake, repo, cfg, kinds, batch)


def _archived(fake: FakeCloud115) -> set[str]:
    return {path for path in fake.tree() if path.startswith("/原档/")}


@pytest.mark.parametrize(("mode", "method"), [("move", "move"), ("copy", "copy")])
async def test_what_was_just_put_up_for_review_is_not_approved(repo: Repository, mode: Mode, method: str) -> None:
    fake = FakeCloud115()
    fake.add("/片/甲/SSIS-001.mp4", size=9, sha1="A" * 40)
    fake.add("/片/甲/SSIS-002.mp4", size=8, sha1="B" * 40)
    cfg = _unknown_source(mode)
    await _scan(fake, repo, cfg)
    await _killed_run(fake, repo, cfg, _REVIEW_AND_APPROVE, method)

    report = await _run(fake, repo, cfg, _REVIEW_AND_APPROVE)

    assert (report.stopped, report.failed, report.skipped) == (None, 0, 0), report.problems
    assert _archived(fake) == {f"{_WAITING}片/甲/SSIS-001.mp4", f"{_WAITING}片/甲/SSIS-002.mp4"}
    assert (report.moved if mode == "move" else report.copied) == 2
    # 下一批 (看过了) 照常通过.
    await _run(fake, repo, cfg, {Cloud115PlanKind.APPROVED}, batch=8)
    assert not [path for path in _archived(fake) if path.startswith(_WAITING)]


async def test_a_rerun_in_the_move_stage_deletes_nothing_new(repo: Repository) -> None:
    fake = FakeCloud115()
    fake.add("/片/甲/SSIS-001.mp4", size=9, sha1="A" * 40)
    cfg = _unknown_source("move")
    await _scan(fake, repo, cfg)
    await _run(fake, repo, cfg, {Cloud115PlanKind.REVIEW}, batch=1)
    other = "/片/乙/SSIS-001.mp4"  # 等审核时又来一份一样的: 通过之前两边都不删
    fake.add(other, size=9, sha1="A" * 40)
    await _scan(fake, repo, cfg)
    kinds = {Cloud115PlanKind.IDENTICAL, Cloud115PlanKind.APPROVED}
    assert (await _plan(repo, cfg)).deletes == []
    await _killed_run(fake, repo, cfg, kinds, "move", batch=2)

    report = await _run(fake, repo, cfg, kinds, batch=2)

    assert (report.stopped, report.deleted) == (None, 0), report.problems
    assert other in fake.tree()
    assert any("删除没有执行" in text for text in report.problems), report.problems
    assert [step.file.path for step in (await _plan(repo, cfg)).deletes] == [other]  # 下一批照常列出


async def test_a_rerun_in_the_delete_stage_finishes_the_deletes(repo: Repository) -> None:
    fake = FakeCloud115()
    fake.add("/下载/SSIS-001/SSIS-001.mp4", size=10, sha1="A" * 40)
    fake.add("/下载/SSIS-001/一.url", size=1, sha1="B" * 40)
    fake.add("/下载/SSIS-001/二.url", size=1, sha1="C" * 40)
    await _scan(fake, repo)
    await _killed_run(fake, repo, _cfg(), _ORGANIZE, "delete")

    report = await _run(fake, repo, _cfg(), _ORGANIZE)

    assert (report.stopped, report.deleted, report.moved) == (None, 2, 1), report.problems
    assert not [path for path in fake.tree() if path.endswith(".url")]


@pytest.mark.parametrize("method", ["mkdir", "rename", "move"])
async def test_a_rerun_reports_the_whole_batch_and_clears_emptied_folders(repo: Repository, method: str) -> None:
    fake = FakeCloud115()
    fake.add("/杂/abp-123/1.mp4", size=50, sha1="D" * 40)
    await _scan(fake, repo)
    await _killed_run(fake, repo, _cfg(), _ORGANIZE, method)

    report = await _run(fake, repo, _cfg(), _ORGANIZE)

    assert (report.stopped, report.failed, report.skipped) == (None, 0, 0), report.problems
    assert "/杂/abp-123" not in fake.dirs()
    assert (report.renamed, report.moved, report.dirs_removed, report.deleted) == (1, 1, 1, 0)
    ops = await repo.cloud115_ops(7)
    assert report.steps == len(ops)
    assert report.dirs_created == sum(op.kind == Cloud115OpKind.MKDIR for op in ops)
    # 改了名还没移动就断的, 归档前叫什么仍是原名.
    [mark] = [mark for mark in (await repo.cloud115_marks()).values() if mark.origin]
    assert mark.origin == "/杂/abp-123/1.mp4"


async def _copied_then_undo_killed(fake: FakeCloud115, repo: Repository) -> Cloud115Config:
    fake.add("/下载/SSIS-001/SSIS-001.MP4", size=70, sha1="A" * 40)
    fake.add("/下载/SSIS-005/正片.mp4", size=75, sha1="C" * 40)
    cfg = _cfg(include_paths=["/下载"], trusted_paths=["/下载"], archive_mode="copy")
    await _scan(fake, repo, cfg)
    assert (await _run(fake, repo, cfg, _ORGANIZE)).copied == 2
    _kill_after(fake, "delete")
    with pytest.raises(Killed):
        await (await _applier(fake, repo, cfg, 9)).undo(7)
    return cfg


async def test_undoing_a_copy_cut_after_the_delete_finishes(repo: Repository) -> None:
    fake = FakeCloud115()
    cfg = await _copied_then_undo_killed(fake, repo)

    report = await (await _applier(fake, repo, cfg, 9)).undo(7)

    assert (report.stopped, report.failed, report.unreturned) == (None, 0, 0), report.problems
    assert report.deleted == 2  # 打断之前删掉的也算
    assert _archived(fake) == set()
    assert not [row for row in await repo.cloud115_files() if row.path.startswith("/原档/")]
    assert {op.status for op in await repo.cloud115_ops(7)} == {Cloud115OpStatus.UNDONE}


async def test_undo_counts_leave_out_what_an_earlier_task_undid(repo: Repository) -> None:
    fake = FakeCloud115()
    cfg = await _copied_then_undo_killed(fake, repo)
    done_before = sum(op.status == Cloud115OpStatus.UNDONE for op in await repo.cloud115_ops(7))
    assert done_before

    since = datetime.now(UTC)
    report = await (await _applier(fake, repo, cfg, 10)).undo(7, since=since)

    ops = await repo.cloud115_ops(7)
    assert report.steps == len(ops) - done_before


async def test_a_copy_that_is_gone_but_not_recycled_is_not_called_undone(repo: Repository) -> None:
    fake = FakeCloud115()
    cfg = await _copied_then_undo_killed(fake, repo)
    left = next(node for node in fake.nodes.values() if fake.path_of(node.id).startswith("/原档/") and not node.is_dir)
    await fake.move(left.id, fake.add("/别处/"))  # 用户自己挪走的

    report = await (await _applier(fake, repo, cfg, 9)).undo(7)

    assert report.unreturned >= 1
    assert any("副本已不在整理后的位置" in text for text in report.problems), report.problems


@pytest.mark.parametrize(("age", "shows"), [(10, True), (10, False), (300, False)])
async def test_a_copy_sent_just_before_a_restart_gets_time_to_show(repo: Repository, age: int, shows: bool) -> None:
    fake = FakeCloud115()
    fake.add("/下载/SSIS-001/SSIS-001.mp4", size=70, sha1="A" * 40)
    cfg = _cfg(include_paths=["/下载"], trusted_paths=["/下载"], archive_mode="copy")
    await _scan(fake, repo, cfg)

    async def die(*_: Any) -> None:
        raise Killed

    real = fake.copy
    setattr(fake, "copy", die)  # noqa: B010
    with pytest.raises(Killed):
        await _run(fake, repo, cfg, _ORGANIZE)
    setattr(fake, "copy", real)  # noqa: B010
    [left] = await repo.cloud115_pending_ops()
    assert left.kind == Cloud115OpKind.COPY and left.parent_after is not None
    created = left.created_at.replace(tzinfo=UTC)
    waited: list[float] = []

    async def sleep(seconds: float) -> None:
        waited.append(seconds)
        if shows:  # 115 的副本这时才列得到
            assert left.parent_after is not None
            await real(left.file_id, left.parent_after)

    now = created + timedelta(seconds=age)
    applier = await _applier(fake, repo, cfg, sleep=sleep, now=lambda: now)
    await applier.reconcile()

    assert waited == ([] if age > 60 else [50.0])
    assert await repo.cloud115_pending_ops() == []
    kept = [op for op in await repo.cloud115_ops(7) if op.kind == Cloud115OpKind.COPY]
    assert [(op.status, op.reason) for op in kept] == (
        [(Cloud115OpStatus.DONE, Cloud115OpReason.ORGANIZE_OTHER)] if shows else []
    )


async def test_a_rerun_after_identical_deletes_removes_no_junk(repo: Repository) -> None:
    fake = FakeCloud115()
    fake.add("/片/乙/SSIS-002.mp4", size=8, sha1="B" * 40)  # 先加的留下
    fake.add("/片/甲/SSIS-001.mp4", size=9, sha1="A" * 40)
    fake.add("/片/甲/SSIS-002.mp4", size=8, sha1="B" * 40)
    tool = "/片/甲/附带/工具.exe"  # 上级有两部片时不算垃圾
    fake.add(tool, size=1, sha1="C" * 40)
    cfg = _cfg(include_paths=["/片"], trusted_paths=["/片"], folder_rules=[{"path": "/片", "version": "DMM"}])
    await _scan(fake, repo, cfg)
    kinds = {Cloud115PlanKind.JUNK, Cloud115PlanKind.IDENTICAL}
    assert [step.file.path for step in (await _plan(repo, cfg)).deletes] == ["/片/甲/SSIS-002.mp4"]
    await _killed_run(fake, repo, cfg, kinds, "delete")

    report = await _run(fake, repo, cfg, kinds)

    assert (report.stopped, report.deleted) == (None, 1), report.problems
    assert tool in fake.tree()
    assert any("垃圾没有删除" in text for text in report.problems), report.problems
    assert [step.file.path for step in (await _plan(repo, cfg)).deletes] == [tool]  # 下一批照常列出


async def test_a_subtitle_does_not_overtake_its_film_in_review(repo: Repository) -> None:
    fake = FakeCloud115()
    fake.add("/片/甲/SSIS-001.mp4", size=9, sha1="A" * 40)
    fake.add("/片/甲/SSIS-001.srt", size=1, sha1="B" * 40)
    known = "/片/龘 - DMM/SSIS-001.mp4"  # 同番号, 来源明确; 排在后面, 打断时还没移
    fake.add(known, size=7, sha1="C" * 40)
    cfg = _cfg(
        include_paths=["/片"],
        trusted_paths=["/片"],
        folder_rules=[],
        sources=[
            {"name": "DMM", "words": ["DMM"]},
            {"name": "字幕", "words": ["外挂字幕"]},
        ],  # 登记了「字幕」才单独归档字幕
    )
    await _scan(fake, repo, cfg)
    kinds = {Cloud115PlanKind.REVIEW, Cloud115PlanKind.ORGANIZE_OTHER}
    await _killed_run(fake, repo, cfg, kinds, "move")

    report = await _run(fake, repo, cfg, kinds)

    assert (report.stopped, report.failed, report.skipped) == (None, 0, 0), report.problems
    assert "/片/甲/SSIS-001.srt" in fake.tree()
    assert known not in fake.tree()
    assert {path for path in _archived(fake) if not path.startswith(_WAITING)} == {
        "/原档/未分类/SSIS/SSIS-001/DMM-原版/SSIS-001.mp4"
    }
    assert any("附属文件留在原处" in text for text in report.problems), report.problems


@pytest.mark.parametrize("parts", [1, 2])
async def test_followers_of_a_copy_in_review_still_go_with_it(repo: Repository, parts: int) -> None:
    fake = FakeCloud115()
    names = [f"SSIS-001-cd{part}.mp4" for part in range(1, parts + 1)] if parts > 1 else ["SSIS-001.mp4"]
    for index, name in enumerate(names):
        fake.add(f"/片/甲/{name}", size=9 + index, sha1="AB"[index] * 40)
    fake.add("/片/甲/SSIS-001.srt", size=1, sha1="C" * 40)
    before = fake.tree()
    cfg = _unknown_source("copy")
    await _scan(fake, repo, cfg)
    await _killed_run(fake, repo, cfg, {Cloud115PlanKind.REVIEW}, "copy")

    report = await _run(fake, repo, cfg, {Cloud115PlanKind.REVIEW})

    assert (report.stopped, report.failed, report.skipped) == (None, 0, 0), report.problems
    waiting = {f"{_WAITING}片/甲/{name}" for name in (*names, "SSIS-001.srt")}
    assert set(fake.tree()) == {*before, *waiting}

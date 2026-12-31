"""CLOUD115_SCAN / CLOUD115_APPLY 任务: 登录信息的读取与失效清理、前置条件、结果翻译、负载校验."""

from __future__ import annotations

from datetime import UTC, datetime
from typing import TYPE_CHECKING, Any, Literal

import pytest
from pydantic import ValidationError

from amane.cloud115.api import Cloud115Api, Cloud115LoginApp, LoginLost, Session
from amane.cloud115.plan import Cloud115PlanKind
from amane.cloud115.session_store import load_session, save_session
from amane.config import HotSettings
from amane.config.manager import Cloud115Config, Cloud115FolderRule
from amane.db.cloud115_models import Cloud115OpKind
from amane.handlers.cloud115 import Cloud115ApplyHandler, Cloud115ScanHandler, current_plan
from amane.handlers.models import Cloud115ApplyPayload, Cloud115ScanPayload

from .fake import FakeCloud115

if TYPE_CHECKING:
    from pathlib import Path

    from amane.db.repository import Repository

pytestmark = [pytest.mark.asyncio(loop_scope="function")]


SESSION = Session(
    cookies={"UID": "1_T1_x", "CID": "c", "SEID": "s"},
    user_id="1",
    user_name="tester",
    app=Cloud115LoginApp.TV,
    logged_in_at=datetime(2026, 1, 1, tzinfo=UTC),
)


def _drive() -> FakeCloud115:
    fake = FakeCloud115()
    fake.add("/下载/SSIS-001/SSIS-001.mp4", size=10, sha1="A" * 40)
    fake.add("/下载/SSIS-001/最新地址.url", size=1)
    return fake


def _config(
    include: tuple[str, ...] = ("/下载",), ops_per_run: int = 300, mode: Literal["copy", "move"] = "move"
) -> Cloud115Config:
    return Cloud115Config(
        include_paths=list(include),
        trusted_paths=list(include),
        folder_rules=[Cloud115FolderRule(path=path, version="DMM") for path in include],
        junk_keyword_max_mb=0,
        ops_per_run=ops_per_run,
        archive_mode=mode,
    )


async def _payload(
    repo: Repository,
    kinds: list[Cloud115PlanKind],
    *,
    mode: Literal["copy", "move"] = "move",
    until_done: bool = False,
) -> Cloud115ApplyPayload:
    """和接口提交的一样: 带上此刻清单里看得到的项."""
    plan = await current_plan(repo, _config(mode=mode), await repo.cloud115_library_films())
    return Cloud115ApplyPayload(archive_mode=mode, kinds=kinds, until_done=until_done, seen=plan.seen(kinds))


def _handlers(
    repo: Repository,
    data_dir: Path,
    fake: FakeCloud115,
    batch: int | None = 5,
    include: tuple[str, ...] = ("/下载",),
    ops_per_run: int = 300,
    mode: Literal["copy", "move"] = "move",
) -> tuple[Any, Any]:
    hot = HotSettings(cloud115=_config(include, ops_per_run, mode))

    def factory(session: Session, cfg: Cloud115Config, _data_dir: Path) -> Cloud115Api:
        assert session.cookies == SESSION.cookies and cfg.archive_root == "Amane"
        return fake

    scan = Cloud115ScanHandler(repo, hot, data_dir=data_dir, api_factory=factory)
    apply = Cloud115ApplyHandler(repo, hot, data_dir=data_dir, api_factory=factory, batch_id=lambda: batch)
    return scan, apply


async def test_scan_and_apply_need_login_and_a_finished_scan(repo: Repository, tmp_path: Path) -> None:
    fake = _drive()
    scan, apply = _handlers(repo, tmp_path, fake)
    for handler, payload in (
        (scan, Cloud115ScanPayload()),
        (apply, Cloud115ApplyPayload(archive_mode="move", kinds=[Cloud115PlanKind.JUNK], seen=[])),
    ):
        result = await handler.handle(payload)
        assert not result.success and "页登录" in (result.error or "")
        assert result.result is not None and result.result.stopped == "not_logged_in"
    assert fake.calls == []

    save_session(tmp_path, SESSION)
    result = await apply.handle(Cloud115ApplyPayload(archive_mode="move", kinds=[Cloud115PlanKind.JUNK], seen=[]))
    assert not result.success and "还没盘点过" in (result.error or "")

    fake.fail["list_page"] = LoginLost("请重新登录", code=99)
    result = await scan.handle(Cloud115ScanPayload())
    assert not result.success and "重新登录" in (result.error or "") and "错误码 99" in (result.error or "")
    assert load_session(tmp_path) is None, "登录失效后会话文件删掉, 界面提示重新登录"
    assert fake.closed
    save_session(tmp_path, SESSION)
    result = await apply.handle(Cloud115ApplyPayload(archive_mode="move", kinds=[Cloud115PlanKind.JUNK], seen=[]))
    assert not result.success and "盘点还没做完" in (result.error or "")

    _, no_batch = _handlers(repo, tmp_path, fake, batch=None)
    result = await no_batch.handle(Cloud115ApplyPayload(archive_mode="move", kinds=[Cloud115PlanKind.JUNK], seen=[]))
    assert not result.success and "任务" in (result.error or "")


async def test_scan_needs_a_chosen_folder(repo: Repository, tmp_path: Path) -> None:
    fake = _drive()
    save_session(tmp_path, SESSION)
    scan, _ = _handlers(repo, tmp_path, fake, include=())
    result = await scan.handle(Cloud115ScanPayload())
    assert not result.success and "还没选要整理的文件夹" in (result.error or "")
    assert fake.calls == [] and await repo.cloud115_files(include_dirs=True) == []


async def test_scan_apply_and_undo_report_results(repo: Repository, tmp_path: Path) -> None:
    fake = _drive()
    save_session(tmp_path, SESSION)
    scan, apply = _handlers(repo, tmp_path, fake)
    scanned = await scan.handle(Cloud115ScanPayload())
    assert scanned.success and scanned.result is not None and scanned.result.finished
    assert scanned.result.entries_seen == 4

    done = await apply.handle(await _payload(repo, [Cloud115PlanKind.JUNK, Cloud115PlanKind.ORGANIZE_OTHER]))
    assert done.success and done.result is not None
    assert (done.result.batch, done.result.deleted, done.result.moved, done.result.renamed) == (5, 1, 1, 0)
    assert set(fake.tree()) == {"/Amane/未分类/SSIS/SSIS-001/DMM-原版/SSIS-001.mp4"}

    _, undo = _handlers(repo, tmp_path, fake, batch=6)
    undone = await undo.handle(Cloud115ApplyPayload(undo_batch=5))
    assert undone.success and undone.result is not None and undone.result.undo_batch == 5
    assert set(fake.tree()) == {"/下载/SSIS-001/SSIS-001.mp4", "/下载/SSIS-001/最新地址.url"}


@pytest.mark.parametrize("until_done", [False, True])
async def test_until_done_ignores_the_step_limit(repo: Repository, tmp_path: Path, until_done: bool) -> None:
    fake = _drive()
    save_session(tmp_path, SESSION)
    scan, apply = _handlers(repo, tmp_path, fake, ops_per_run=1)
    assert (await scan.handle(Cloud115ScanPayload())).success
    kinds = [Cloud115PlanKind.JUNK, Cloud115PlanKind.ORGANIZE_OTHER]
    done = await apply.handle(await _payload(repo, kinds, until_done=until_done))
    assert done.success and done.result is not None
    assert (done.result.stopped, done.result.remaining, done.result.moved) == (
        (None, 0, 1) if until_done else ("limit", 1, 0)
    )


async def test_a_run_cut_by_a_restart_goes_on_in_the_same_batch(repo: Repository, tmp_path: Path) -> None:
    """重启后重排的还是同一个任务 (同一批): 做完的不重做, 步数上限与结果数字连打断之前的一起算."""
    fake = _drive()
    fake.add("/下载/SSIS-002/SSIS-002.mp4", size=20, sha1="B" * 40)
    save_session(tmp_path, SESSION)
    kinds = [Cloud115PlanKind.ORGANIZE_OTHER]
    scan, apply = _handlers(repo, tmp_path, fake, ops_per_run=6, mode="copy")
    assert (await scan.handle(Cloud115ScanPayload())).success
    payload = await _payload(repo, kinds, mode="copy")
    first = await apply.handle(payload)
    assert first.result is not None and (first.result.stopped, first.result.copied) == ("limit", 1)

    tree = fake.tree()
    again = await apply.handle(payload)
    assert again.success and again.result is not None
    assert (again.result.stopped, again.result.steps, again.result.copied) == ("limit", first.result.steps, 1)
    assert fake.tree() == tree

    rest = await apply.handle(payload.model_copy(update={"until_done": True}))
    assert rest.success and rest.result is not None and (rest.result.stopped, rest.result.copied) == (None, 2)
    copies = [op.path_before for op in await repo.cloud115_ops(5) if op.kind == Cloud115OpKind.COPY]
    assert sorted(path for path in copies if path) == ["/下载/SSIS-001/SSIS-001.mp4", "/下载/SSIS-002/SSIS-002.mp4"]


@pytest.mark.parametrize(
    ("raw", "message"),
    [
        ({}, "没有选要做的整理"),
        ({"kinds": ["junk"], "undo_batch": 3}, "撤销时不能同时执行整理"),
        ({"kinds": ["junk", "junk"]}, "不能重复"),
        ({"kinds": ["everything"]}, "junk"),
        ({"undo_batch": 0}, "批次号不能是 0"),
    ],
)
async def test_apply_payload_validation(raw: dict[str, Any], message: str) -> None:
    with pytest.raises(ValidationError, match=message):
        Cloud115ApplyPayload.model_validate(raw)


async def test_an_undo_that_leaves_a_file_behind_is_not_reported_done(repo: Repository, tmp_path: Path) -> None:
    fake = _drive()
    save_session(tmp_path, SESSION)
    scan, apply = _handlers(repo, tmp_path, fake)
    assert (await scan.handle(Cloud115ScanPayload())).success
    assert (await apply.handle(await _payload(repo, [Cloud115PlanKind.ORGANIZE_OTHER]))).success
    fake.add("/下载/SSIS-001/SSIS-001.mp4", size=3)  # 原处被别的同名文件占了

    _, undo = _handlers(repo, tmp_path, fake, batch=6)
    undone = await undo.handle(Cloud115ApplyPayload(undo_batch=5))

    assert not undone.success and "没搬回" in (undone.error or "")
    assert "现在在 /Amane/" in (undone.error or "")


async def test_apply_without_the_seen_list_does_nothing(repo: Repository, tmp_path: Path) -> None:
    fake = _drive()
    save_session(tmp_path, SESSION)
    scan, apply = _handlers(repo, tmp_path, fake)
    assert (await scan.handle(Cloud115ScanPayload())).success
    before = fake.tree()

    result = await apply.handle(Cloud115ApplyPayload(archive_mode="move", kinds=[Cloud115PlanKind.JUNK]))

    assert not result.success and "清单" in (result.error or "") and fake.tree() == before

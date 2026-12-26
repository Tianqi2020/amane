"""盘点 → 整理清单 → 执行 → 撤销, 全程跑在假 115 (``fake.FakeCloud115``) 与真实 SQLite 上; 断言网盘的最终状态."""

from __future__ import annotations

from typing import TYPE_CHECKING

import pytest

from amane.cloud115.api import LoginLost, Rejected, StopReason, Throttled, Unreachable
from amane.cloud115.apply import MAX_CONSECUTIVE_REJECTED, WRITE_WAITS, Applier
from amane.cloud115.classify import Classifier, match_key
from amane.cloud115.plan import Cloud115PlanKind, Plan
from amane.cloud115.repack.originals import select_originals
from amane.cloud115.scan import Scanner
from amane.cloud115.scope import Scope
from amane.cloud115.versions import Versions
from amane.config.manager import Cloud115Config
from amane.db.cloud115_models import Cloud115OpKind
from amane.handlers.cloud115 import current_plan, ensure_rules
from amane.parsing import ContentType

from .fake import FakeCloud115

if TYPE_CHECKING:
    from amane.db.repository import Repository

pytestmark = [pytest.mark.asyncio(loop_scope="function"), pytest.mark.usefixtures("holds_ready")]

A, B, C, D, E, F, G = (f"{c * 40}" for c in "ABCDEFG")


ALL_KINDS = set(Cloud115PlanKind)


def _messy() -> FakeCloud115:
    fake = FakeCloud115()
    fake.add("/下载/[色花堂]SSIS-001-C/[色花堂]SSIS-001-C.mp4", size=100, sha1=A)
    fake.add("/下载/[色花堂]SSIS-001-C/最新地址.url", size=1, sha1=B)
    fake.add("/下载/[色花堂]SSIS-001-C/SSIS-001.srt", size=2, sha1=C)
    fake.add("/备份/旧/SSIS-001(1).mp4", size=100, sha1=A)
    fake.add("/杂/abp-123/1.mp4", size=50, sha1=D)
    fake.add("/杂/MIDE-500-cd1.mp4", size=60, sha1=E)
    fake.add("/杂/MIDE-500-cd2.mp4", size=61, sha1=F)
    fake.add("/杂/IPX-777.mp4", size=70, sha1="1" * 40)
    fake.add("/杂/IPX-777 4K.mp4", size=71, sha1="2" * 40)
    fake.add("/原档/未分类/SSNI/SSNI-100/DMM-原版/SSNI-100.mp4", size=80, sha1=G)
    fake.add("/我的接收/广告.url", size=1)
    fake.add("/空/")
    return fake


def _cfg(**changes: object) -> Cloud115Config:
    folders = ["/下载", "/备份", "/杂", "/空", "/新", "/a", "/b", "/c", "/d", "/x"]
    defaults: dict[str, object] = {
        "include_paths": folders,
        "trusted_paths": folders,
        "folder_rules": [{"path": folder, "version": "DMM"} for folder in folders],
        "archive_root": "原档",
        "junk_keyword_max_mb": 0,
        "archive_mode": "move",  # 复制方式在 test_copy_mode
    }
    return Cloud115Config.model_validate({**defaults, **changes})


async def _scan(fake: FakeCloud115, repo: Repository, cfg: Cloud115Config | None = None, *, page_size: int = 2):
    cfg = cfg or _cfg()
    return await Scanner(
        fake, repo, Classifier.from_config(cfg), scope=Scope.from_config(cfg), page_size=page_size
    ).run()


async def _plan(repo: Repository, cfg: Cloud115Config | None = None) -> Plan:
    return await current_plan(repo, cfg or _cfg(), await repo.cloud115_library_films())


async def _apply(
    fake: FakeCloud115,
    repo: Repository,
    kinds: set[Cloud115PlanKind],
    *,
    batch: int = 7,
    limit: int | None = None,
    cfg: Cloud115Config | None = None,
    waited: list[float] | None = None,
) -> Applier:
    async def sleep(seconds: float) -> None:
        if waited is not None:
            waited.append(seconds)

    cfg = cfg or _cfg()
    classifier = Classifier.from_config(cfg)
    latest = await repo.cloud115_latest_scan(finished=True)
    assert latest is not None and latest.id is not None
    plan = await _plan(repo, cfg)
    applier = Applier(
        fake,
        repo,
        classifier,
        batch=batch,
        scan_id=latest.id,
        scope=Scope.from_config(cfg),
        step_limit=limit,
        page_size=2,
        sleep=sleep,
        read_only=lambda _: False,
    )
    deletes, moves = plan.selected(kinds)
    await applier.run(deletes, moves)
    return applier


async def _undo(fake: FakeCloud115, repo: Repository, batch: int) -> None:
    cfg = _cfg()
    undo = Applier(
        fake,
        repo,
        Classifier.from_config(cfg),
        batch=batch + 100,
        scan_id=1,
        scope=Scope.from_config(cfg),
        step_limit=None,
        page_size=100,
        read_only=lambda _: False,
    )
    report = await undo.undo(batch)
    assert (report.stopped, report.skipped, report.failed) == (None, 0, 0), report.problems


async def test_scan_lists_only_the_scope_and_resumes(repo: Repository) -> None:
    fake = _messy()
    fake.fail["list_page"] = Throttled("操作太频繁", code=990009)
    fake.calls.clear()
    stopped = await _scan(fake, repo)
    assert (stopped.stopped, stopped.finished) == (StopReason.THROTTLED, False)

    resumed = await _scan(fake, repo)
    assert resumed.finished and resumed.stopped is None and resumed.scan_id == stopped.scan_id

    rows = {row.path: row for row in await repo.cloud115_files(include_dirs=True)}
    assert "/我的接收" in rows and rows["/我的接收"].excluded
    assert "/我的接收/广告.url" not in rows
    assert set(fake.tree()) - {"/我的接收/广告.url"} == {path for path, row in rows.items() if not row.is_dir}
    table = [
        ("/下载/[色花堂]SSIS-001-C/[色花堂]SSIS-001-C.mp4", "video", "SSIS-001", "name"),
        ("/下载/[色花堂]SSIS-001-C/最新地址.url", "junk", None, None),
        ("/下载/[色花堂]SSIS-001-C/SSIS-001.srt", "subtitle", "SSIS-001", "name"),
        ("/杂/abp-123/1.mp4", "video", "ABP-123", "folder"),
        ("/杂/MIDE-500-cd2.mp4", "video", "MIDE-500", "name"),
    ]
    for path, category, number, source in table:
        row = rows[path]
        assert (row.category, row.number, row.number_from) == (category, number, source), path
    assert rows["/杂/MIDE-500-cd2.mp4"].cd == 2

    # 网盘变了: 删一个、加一个、改一个目录名; 重新盘点后索引跟上, 旧行删掉.
    gone = next(node.id for node in fake.nodes.values() if node.name == "IPX-777 4K.mp4")
    await fake.delete(gone)
    fake.add("/新/STARS-200.mp4", size=5, sha1="3" * 40)
    folder = next(node for node in fake.nodes.values() if node.name == "abp-123")
    folder.name = "ABP-123 已看"
    again = await Scanner(
        fake, repo, Classifier.from_config(_cfg()), scope=Scope.from_config(_cfg()), page_size=500
    ).run()
    assert again.finished and again.scan_id > resumed.scan_id
    paths = {row.path for row in await repo.cloud115_files()}
    assert "/杂/IPX-777 4K.mp4" not in paths and "/杂/abp-123/1.mp4" not in paths
    assert {"/新/STARS-200.mp4", "/杂/ABP-123 已看/1.mp4"} <= paths


async def test_scan_stops_on_login_lost_and_unreachable(repo: Repository) -> None:
    for error, reason in (
        (LoginLost("请重新登录", code=99), StopReason.LOGIN_LOST),
        (Unreachable("超时"), StopReason.UNREACHABLE),
    ):
        fake = _messy()
        fake.fail_always["list_page"] = error
        report = await _scan(fake, repo)
        assert (report.stopped, report.finished, report.dirs_listed) == (reason, False, 0)
        assert report.error


async def test_plan_lists_junk_copies_and_moves(repo: Repository) -> None:
    fake = _messy()
    await _scan(fake, repo)
    await repo.upsert_metadata("SSIS-001")
    plan = await _plan(repo)
    assert [(s.kind, s.file.path) for s in plan.deletes] == [
        (Cloud115PlanKind.JUNK, "/下载/[色花堂]SSIS-001-C/最新地址.url"),
        (Cloud115PlanKind.IDENTICAL, "/备份/旧/SSIS-001(1).mp4"),
    ]
    assert plan.deletes[1].keeper is not None and plan.deletes[1].keeper.name == "[色花堂]SSIS-001-C.mp4"
    library, other = Cloud115PlanKind.ORGANIZE_LIBRARY, Cloud115PlanKind.ORGANIZE_OTHER
    folder = "/下载/[色花堂]SSIS-001-C"
    # 文件名照旧, 只有名字里认不出番号的补上; 同一番号的几个清晰度都归档; 旁边的字幕跟着走.
    assert sorted((s.kind, s.file.path, s.target_path) for s in plan.moves) == [
        (library, f"{folder}/SSIS-001.srt", "/原档/单集/SSIS/SSIS-001/DMM-原版/SSIS-001.srt"),
        (library, f"{folder}/[色花堂]SSIS-001-C.mp4", "/原档/单集/SSIS/SSIS-001/DMM-原版/[色花堂]SSIS-001-C.mp4"),
        (other, "/杂/IPX-777 4K.mp4", "/原档/未分类/IPX/IPX-777/DMM-原版/IPX-777 4K.mp4"),
        (other, "/杂/IPX-777.mp4", "/原档/未分类/IPX/IPX-777/DMM-原版/IPX-777.mp4"),
        (other, "/杂/MIDE-500-cd1.mp4", "/原档/未分类/MIDE/MIDE-500/DMM-原版/MIDE-500-cd1.mp4"),
        (other, "/杂/MIDE-500-cd2.mp4", "/原档/未分类/MIDE/MIDE-500/DMM-原版/MIDE-500-cd2.mp4"),
        (other, "/杂/abp-123/1.mp4", "/原档/未分类/ABP/ABP-123/DMM-原版/ABP-123 1.mp4"),
    ]
    assert (plan.in_place, plan.blocked) == (1, [])


async def test_identical_keeper_prefers_clear_source_then_archive_then_plain_name(repo: Repository) -> None:
    fake = FakeCloud115()
    fake.add("/a/SSIS-002 (1).mp4", size=9, sha1=A)
    fake.add("/b/SSIS-002.mp4", size=9, sha1=A)
    fake.add("/原档/未分类/SSIS/SSIS-002/DMM-原版/SSIS-002.mp4", size=9, sha1=A)
    fake.add("/c/SSIS-003 (2).mp4", size=8, sha1=B)
    fake.add("/d/SSIS-003.mp4", size=8, sha1=B)
    # 同一个文件放在几个来源里: 认不出来源的不如认得出的, 登记表里靠前的优先.
    fake.add("/好/别的/ABP-004.rar", size=7, sha1=C)
    fake.add("/好/原版 - 1080官方/ABP-004.rar", size=7, sha1=C)
    fake.add("/好/原版 - R18官方/ABP-004 (1).rar", size=7, sha1=C)
    cfg = _cfg(include_paths=["/a", "/b", "/c", "/d", "/好"], trusted_paths=["/a", "/b", "/c", "/d", "/好"])
    await _scan(fake, repo, cfg)
    plan = await _plan(repo, cfg)
    kept = {s.file.path: s.keeper.path for s in plan.deletes if s.keeper is not None}
    assert kept == {
        "/a/SSIS-002 (1).mp4": "/原档/未分类/SSIS/SSIS-002/DMM-原版/SSIS-002.mp4",
        "/b/SSIS-002.mp4": "/原档/未分类/SSIS/SSIS-002/DMM-原版/SSIS-002.mp4",
        "/c/SSIS-003 (2).mp4": "/d/SSIS-003.mp4",
        "/好/别的/ABP-004.rar": "/好/原版 - R18官方/ABP-004 (1).rar",
        "/好/原版 - 1080官方/ABP-004.rar": "/好/原版 - R18官方/ABP-004 (1).rar",
    }
    assert {s.file.path for s in plan.moves} == {"/d/SSIS-003.mp4", "/好/原版 - R18官方/ABP-004 (1).rar"}


async def test_identical_keeper_prefers_the_higher_grade_over_the_list_order(repo: Repository) -> None:
    fake = FakeCloud115()
    fake.add("/好/甲/ABP-004.rar", size=7, sha1=C)
    fake.add("/好/乙/ABP-004.rar", size=7, sha1=C)
    sources = [{"name": "甲", "words": ["甲"], "grade": "cleaned"}, {"name": "乙", "words": ["乙"]}]
    cfg = _cfg(include_paths=["/好"], trusted_paths=["/好"], sources=sources)
    await _scan(fake, repo, cfg)
    [step] = (await _plan(repo, cfg)).deletes
    assert step.keeper is not None and (step.file.path, step.keeper.path) == (
        "/好/甲/ABP-004.rar",
        "/好/乙/ABP-004.rar",
    )


async def test_apply_then_undo_restores_the_drive(repo: Repository) -> None:
    fake = _messy()
    await _scan(fake, repo)
    before_files, before_dirs = fake.tree(), fake.dirs()

    applier = await _apply(fake, repo, ALL_KINDS)
    report = applier.report
    assert report.stopped is None and (report.skipped, report.failed, report.remaining) == (0, 0, 0)
    assert fake.overwritten == []
    after = fake.tree()
    assert {
        "/原档/未分类/SSIS/SSIS-001/DMM-原版/[色花堂]SSIS-001-C.mp4",
        "/原档/未分类/SSIS/SSIS-001/DMM-原版/SSIS-001.srt",
        "/原档/未分类/MIDE/MIDE-500/DMM-原版/MIDE-500-cd1.mp4",
        "/原档/未分类/IPX/IPX-777/DMM-原版/IPX-777 4K.mp4",
        "/原档/未分类/ABP/ABP-123/DMM-原版/ABP-123 1.mp4",
        "/原档/未分类/SSNI/SSNI-100/DMM-原版/SSNI-100.mp4",
    } <= set(after)
    assert "/备份/旧/SSIS-001(1).mp4" not in after and "/下载/[色花堂]SSIS-001-C/最新地址.url" not in after
    # 整理腾空的文件夹删到回收站; 原来就空的文件夹不动.
    assert not {"/备份/旧", "/杂/abp-123", "/下载/[色花堂]SSIS-001-C"} & fake.dirs()
    # 设置里指定的文件夹 (/备份) 空了也留着.
    assert {"/空", "/备份"} <= fake.dirs()
    assert (report.deleted, report.dirs_removed) == (2, 3)
    # 索引跟着改了: 不用重新盘点就能看到新位置.
    paths = {row.path for row in await repo.cloud115_files()}
    assert "/原档/未分类/ABP/ABP-123/DMM-原版/ABP-123 1.mp4" in paths and "/杂/abp-123/1.mp4" not in paths
    # 再算一次清单: 没有要做的.
    again = await _plan(repo)
    assert (again.deletes, again.moves, again.blocked) == ([], [], [])
    batches, _ = await repo.cloud115_batches()
    assert [b.batch for b in batches] == [7] and batches[0].done == report.steps

    undo = Applier(
        fake,
        repo,
        Classifier.from_config(_cfg()),
        batch=8,
        scan_id=1,
        scope=Scope.from_config(_cfg()),
        step_limit=1,
        page_size=2,
        read_only=lambda _: False,
    )
    undone = await undo.undo(7)
    assert undone.stopped is None and (undone.skipped, undone.failed) == (0, 0)
    assert fake.tree() == before_files and fake.dirs() == before_dirs
    # 撤销时删掉的是本批新建的空文件夹 (115 上同样进回收站).
    films = {"SSIS", "SSIS-001", "MIDE", "MIDE-500", "ABP", "ABP-123", "IPX", "IPX-777"}
    assert {node.name for _, node, _ in fake.recycle} == films | {"DMM-原版"}
    assert {op.status for op in await repo.cloud115_ops(7)} == {"undone"}
    paths = {row.path for row in await repo.cloud115_files()}
    assert "/备份/旧/SSIS-001(1).mp4" in paths and "/杂/abp-123/1.mp4" in paths


@pytest.mark.parametrize("occupant", ["ABP-123 1.mp4", "abp-123 1.MP4"])
async def test_apply_never_overwrites_and_skips_files_changed_since_scan(repo: Repository, occupant: str) -> None:
    fake = _messy()
    await _scan(fake, repo)
    # 盘点之后: 归档位置被别的文件占了 (索引里没有; 只差大小写的也算), 另一个文件被换了内容.
    fake.add(f"/原档/未分类/ABP/ABP-123/DMM-原版/{occupant}", size=1, sha1="9" * 40)
    changed = next(node for node in fake.nodes.values() if node.name == "MIDE-500-cd1.mp4")
    changed.size = 999

    report = (await _apply(fake, repo, {Cloud115PlanKind.ORGANIZE_OTHER})).report
    assert fake.overwritten == []
    assert (report.skipped, report.failed, report.moved) == (2, 0, 5)
    assert any("已有同名文件" in text for text in report.problems)
    assert any("不一样了" in text for text in report.problems)
    assert fake.tree()[f"/原档/未分类/ABP/ABP-123/DMM-原版/{occupant}"] == (1, "9" * 40)
    assert "/杂/abp-123/1.mp4" in fake.tree()


@pytest.mark.parametrize("done", [True, False], ids=["done", "not_done"])
@pytest.mark.parametrize("method", ["mkdir", "rename", "move", "delete"])
async def test_unanswered_change_is_checked_before_sending_again(repo: Repository, method: str, done: bool) -> None:
    fake = _messy()
    await _scan(fake, repo)
    before = fake.tree()
    (fake.unanswered if done else fake.fail)[method] = Unreachable("Timeout")
    waited: list[float] = []

    report = (await _apply(fake, repo, ALL_KINDS, waited=waited)).report

    assert (report.stopped, report.skipped, report.failed, report.remaining) == (None, 0, 0, 0)
    assert waited == [WRITE_WAITS[0]] and fake.overwritten == []
    assert (report.deleted, report.dirs_removed) == (2, 3)
    recorded = [op.kind for op in await repo.cloud115_ops(7)]
    # 已经做成的不再发; 每一步只记一次, 撤销才能照着做回去.
    assert fake.calls.count(method) == recorded.count(Cloud115OpKind(method)) + (0 if done else 1)
    await _undo(fake, repo, 7)
    assert fake.tree() == before


async def test_changes_stop_when_115_never_answers(repo: Repository) -> None:
    fake = _messy()
    await _scan(fake, repo)
    before = fake.tree()
    fake.fail_always["mkdir"] = Unreachable("Timeout")
    waited: list[float] = []

    report = (await _apply(fake, repo, {Cloud115PlanKind.ORGANIZE_OTHER}, waited=waited)).report

    assert (report.stopped, report.steps, fake.tree()) == (StopReason.UNREACHABLE, 0, before)
    assert waited == list(WRITE_WAITS)


async def test_identical_copy_kept_when_keeper_disappeared(repo: Repository) -> None:
    fake = _messy()
    await _scan(fake, repo)
    keeper = next(node for node in fake.nodes.values() if node.name == "[色花堂]SSIS-001-C.mp4")
    del fake.nodes[keeper.id]
    report = (await _apply(fake, repo, {Cloud115PlanKind.IDENTICAL})).report
    assert (report.deleted, report.skipped) == (0, 1)
    assert "/备份/旧/SSIS-001(1).mp4" in fake.tree()


async def test_apply_stops_on_account_errors_and_after_repeated_rejections(repo: Repository) -> None:
    fake = _messy()
    await _scan(fake, repo)
    fake.fail_always["delete"] = LoginLost("请重新登录", code=99)
    report = (await _apply(fake, repo, {Cloud115PlanKind.JUNK, Cloud115PlanKind.IDENTICAL})).report
    assert report.stopped is StopReason.LOGIN_LOST and report.deleted == 0 and report.remaining == 2
    assert await repo.cloud115_ops(7) == []

    many = FakeCloud115()
    many.add("/x/y/SSIS-900.mp4", size=9)
    for index in range(MAX_CONSECUTIVE_REJECTED + 3):
        many.add(f"/x/y/{index}.url", size=1)
    await _scan(many, repo)
    many.fail_always["delete"] = Rejected("文件不存在")
    report = (await _apply(many, repo, {Cloud115PlanKind.JUNK}, batch=9)).report
    assert report.stopped is StopReason.TOO_MANY_REJECTED
    assert report.failed == MAX_CONSECUTIVE_REJECTED and report.remaining == 3


async def test_step_limit_stops_and_next_run_continues(repo: Repository) -> None:
    fake = _messy()
    await _scan(fake, repo)
    first = (await _apply(fake, repo, ALL_KINDS, batch=7, limit=3)).report
    assert first.stopped is StopReason.LIMIT and first.remaining > 0 and first.steps >= 3
    second = (await _apply(fake, repo, ALL_KINDS, batch=8)).report
    assert second.stopped is None and second.remaining == 0
    assert "/原档/未分类/ABP/ABP-123/DMM-原版/ABP-123 1.mp4" in fake.tree() and fake.overwritten == []


async def test_undo_reports_what_it_could_not_put_back(repo: Repository) -> None:
    fake = _messy()
    await _scan(fake, repo)
    await _apply(fake, repo, {Cloud115PlanKind.JUNK, Cloud115PlanKind.ORGANIZE_OTHER})
    # 撤销前: 回收站被清空、原文件夹里出现了同名文件.
    fake.recycle.clear()
    fake.add("/杂/MIDE-500-CD1.mp4", size=3)
    report = await Applier(
        fake,
        repo,
        Classifier.from_config(_cfg()),
        batch=8,
        scan_id=1,
        scope=Scope.from_config(_cfg()),
        step_limit=300,
        page_size=2,
        read_only=lambda _: False,
    ).undo(7)
    assert report.skipped >= 2 and fake.overwritten == []
    statuses = {op.path_before: (op.status, op.error) for op in await repo.cloud115_ops(7)}
    assert statuses["/下载/[色花堂]SSIS-001-C/最新地址.url"][0] == "undo_failed"
    assert "回收站" in (statuses["/下载/[色花堂]SSIS-001-C/最新地址.url"][1] or "")


async def test_manual_number_and_hold_change_the_plan(repo: Repository) -> None:
    fake = _messy()
    await _scan(fake, repo)
    rows = {row.path: row for row in await repo.cloud115_files()}
    await repo.cloud115_annotate(rows["/杂/IPX-777 4K.mp4"].id, manual_number="ipx-778")
    await repo.cloud115_annotate(rows["/杂/abp-123/1.mp4"].id, manual_number="")
    await repo.cloud115_annotate(rows["/杂/MIDE-500-cd1.mp4"].id, hold=True)
    plan = await _plan(repo)
    targets = {s.file.path: s.target_path for s in plan.moves}
    assert targets["/杂/IPX-777 4K.mp4"] == "/原档/未分类/IPX/IPX-778/DMM-原版/IPX-778 IPX-777 4K.mp4"
    assert targets["/杂/IPX-777.mp4"] == "/原档/未分类/IPX/IPX-777/DMM-原版/IPX-777.mp4"
    assert "/杂/abp-123/1.mp4" not in targets and "/杂/MIDE-500-cd1.mp4" not in targets
    assert targets["/杂/MIDE-500-cd2.mp4"] == "/原档/未分类/MIDE/MIDE-500/DMM-原版/MIDE-500-cd2.mp4"
    cleared = await repo.cloud115_annotate(rows["/杂/abp-123/1.mp4"].id, clear_manual=True)
    assert cleared is not None and cleared.effective_number == "ABP-123"
    assert await repo.cloud115_annotate("missing", hold=True) is None


async def test_rules_change_reclassifies_without_rescan(repo: Repository) -> None:
    fake = FakeCloud115()
    fake.add("/a/加群看更多.mp4", size=10)
    fake.add("/a/加群看更多 完整版.mp4", size=500 * 1024 * 1024)
    fake.add("/a/readme.html", size=1)
    await _scan(fake, repo, _cfg(junk_keyword_max_mb=300))
    before = {row.name: row.category for row in await repo.cloud115_files()}
    assert before == {"加群看更多.mp4": "junk", "加群看更多 完整版.mp4": "video", "readme.html": "junk"}

    changed = Classifier.from_config(_cfg(junk_keywords=[], junk_extensions=[".url"]))
    latest = await repo.cloud115_latest_scan()
    assert latest is not None
    assert await ensure_rules(repo, changed, latest.rules_fp) == 2
    after = {row.name: row.category for row in await repo.cloud115_files()}
    assert after == {"加群看更多.mp4": "video", "加群看更多 完整版.mp4": "video", "readme.html": "other"}
    assert await ensure_rules(repo, changed, changed.fingerprint) == 0


@pytest.mark.parametrize(
    ("changes", "listed_ads", "list_calls", "target"),
    [
        (
            {
                "include_paths": ["/杂", "/我的接收"],
                "trusted_paths": ["/杂"],
                "sources": [{"name": "甲站", "label": "正片"}],
                "folder_rules": [{"path": "/杂", "version": "甲站"}],
                "page_size": 500,
            },
            True,
            9,
            "/Amane/未分类/ABP/ABP-123/甲站-正片/ABP-123 1.mp4",
        ),
        (
            {
                "include_paths": ["/杂", "/我的接收"],
                "exclude_paths": ["/我的接收"],
                "unverified_folder": "待核实",
                "page_size": 32,
                "archive_root": "115原档",
            },
            False,
            5,
            "/115原档/待核实/ABP/ABP-123/ABP-123 1.mp4",
        ),
    ],
)
async def test_scan_and_plan_follow_settings(
    repo: Repository, changes: dict[str, object], listed_ads: bool, list_calls: int, target: str
) -> None:
    fake = _messy()
    for index in range(70):
        fake.add(f"/杂/abp-123/预览{index}.jpg", size=1)
    fake.add("/Amane/未分类/SSNI/SSNI-101/DMM-原版/SSNI-101.mp4", size=81, sha1="4" * 40)
    cfg = Cloud115Config.model_validate(changes)
    await _scan(fake, repo, cfg, page_size=cfg.page_size)
    paths = {row.path for row in await repo.cloud115_files()}
    assert ("/我的接收/广告.url" in paths) is listed_ads
    # 根目录、指定的文件夹与归档文件夹各列一次; 70 多项的那个目录每页 32 项要列三页, 500 项一页; 别的文件夹不列.
    assert fake.calls.count("list_page") == list_calls
    assert not any(path.startswith(("/下载", "/备份", "/空")) for path in paths)
    plan = await _plan(repo, cfg)
    assert target in {step.target_path for step in plan.moves}


async def test_changed_scope_is_followed_by_the_next_scan(repo: Repository) -> None:
    fake = FakeCloud115()
    fake.add("/云下载/影片/SSIS-001/SSIS-001.mp4", size=9, sha1=A)
    fake.add("/云下载/ABP-001.mp4", size=8, sha1=B)
    fake.add("/云下载/游戏/data/setup.exe", size=7, sha1=C)
    fake.add("/文档/说明.txt", size=1)

    async def indexed(**changes: object) -> set[str]:
        cfg = Cloud115Config.model_validate(changes)
        assert (await _scan(fake, repo, cfg)).finished
        return {row.path for row in await repo.cloud115_files()}

    film = "/云下载/影片/SSIS-001/SSIS-001.mp4"
    assert await indexed(include_paths=["/云下载/影片"]) == {film}
    assert await repo.cloud115_unlisted_under(["/云下载/影片", "/云下载", "/没有"]) == ["/没有"]
    # 放宽: 上级文件夹里直接放着的文件与兄弟文件夹补进来; 没做完的盘点接着列时也一样.
    fake.fail["list_page"] = Throttled("操作太频繁", code=990009)
    wide = Cloud115Config.model_validate({"include_paths": ["/云下载"]})
    assert not (await _scan(fake, repo, wide)).finished
    assert await indexed(include_paths=["/云下载"]) == {film, "/云下载/ABP-001.mp4", "/云下载/游戏/data/setup.exe"}
    # 收窄: 范围外的从索引里去掉, 115 上的文件不动.
    before = fake.tree()
    narrowed = await indexed(include_paths=["/云下载"], exclude_paths=["/云下载/游戏"])
    assert narrowed == {film, "/云下载/ABP-001.mp4"}
    assert await indexed(include_paths=["/文档"]) == {"/文档/说明.txt"}
    assert fake.tree() == before


async def test_unverified_films_are_kept_apart(repo: Repository) -> None:
    fake = FakeCloud115()
    fake.add("/好/SSIS-001/SSIS-001.mp4", size=9, sha1=A)
    fake.add("/好/ABP-001.mp4", size=8, sha1=B)
    fake.add("/网上/[某站]SSIS-001.mp4", size=5, sha1=C)
    fake.add("/网上/SSIS-001/SSIS-001 4K.mp4", size=6, sha1=D)
    fake.add("/网上/另存/[某站]SSIS-001.mp4", size=7, sha1=E)
    fake.add("/网上/ABP-001 副本.mp4", size=8, sha1=B)
    fake.add("/网上/认领.mp4", size=4, sha1=F, node_id="claimed")
    # 早先放进「未核实」的同一份内容: 留核实过的那份.
    fake.add("/Amane/未核实/ABP/ABP-001/ABP-001.mp4", size=8, sha1=B)
    cfg = Cloud115Config.model_validate(
        {
            "include_paths": ["/好", "/网上"],
            "trusted_paths": ["/好"],
            "folder_rules": [{"path": "/好", "version": "MGSTAGE"}, {"path": "/网上/另存", "version": "ISO"}],
            "junk_keyword_max_mb": 0,
            "archive_mode": "move",
        }
    )
    await _scan(fake, repo, cfg)
    await repo.cloud115_annotate("claimed", manual_number="ipx-009")
    plan = await _plan(repo, cfg)

    assert {(step.file.path, step.keeper.path) for step in plan.deletes if step.keeper is not None} == {
        ("/网上/ABP-001 副本.mp4", "/好/ABP-001.mp4"),
        ("/Amane/未核实/ABP/ABP-001/ABP-001.mp4", "/好/ABP-001.mp4"),
    }
    assert {(step.kind, step.target_path) for step in plan.moves} == {
        (Cloud115PlanKind.ORGANIZE_OTHER, "/Amane/未分类/SSIS/SSIS-001/MGSTAGE-原版/SSIS-001.mp4"),
        (Cloud115PlanKind.ORGANIZE_OTHER, "/Amane/未分类/ABP/ABP-001/MGSTAGE-原版/ABP-001.mp4"),
        (Cloud115PlanKind.ORGANIZE_UNVERIFIED, "/Amane/未核实/SSIS/SSIS-001/[某站]SSIS-001.mp4"),
        (Cloud115PlanKind.ORGANIZE_UNVERIFIED, "/Amane/未核实/SSIS/SSIS-001/ISO-原版/[某站]SSIS-001.mp4"),
        (Cloud115PlanKind.ORGANIZE_UNVERIFIED, "/Amane/未核实/SSIS/SSIS-001/SSIS-001 4K.mp4"),
        # 手动填过番号的算核实过, 但看不出来源.
        (Cloud115PlanKind.REVIEW, "/Amane/待审核/网上/认领.mp4"),
    }
    assert plan.blocked == []


async def test_unknown_sources_wait_in_the_review_folder_until_approved(repo: Repository) -> None:
    """看不出来源的、来源标明要审核的先放「待审核」, 文件夹结构与文件名不变, 用户说通过才归档; 在那之前不删、不重新打包."""
    fake = FakeCloud115()
    fake.add("/片/某系列/原版 - 分段/SSIS-001_1.mp4", size=9, sha1=A)
    fake.add("/片/某系列/原版 - 分段/SSIS-001_1.srt", size=1)
    fake.add("/片/某系列/原版 - WMV/SSIS-001_1.mp4", size=8, sha1=B)  # 同名, 靠原来的文件夹名分开
    fake.add("/片/某系列/原版 - 某论坛/SSIS-002.mp4", size=7, sha1=C)
    fake.add("/片/某系列/原版 - 某论坛/IPX-005/正片.mp4", size=4, sha1=F)
    fake.add("/片/某系列/原版 - DMM/SSIS-003.mp4", size=6, sha1=D)
    fake.add("/片/某系列/ABP-009/第一段.mp4", size=5, sha1=E, node_id="held")
    cfg = _cfg(
        include_paths=["/片"],
        trusted_paths=["/片"],
        folder_rules=[],
        sources=[{"name": "DMM", "words": ["DMM"]}, {"name": "某论坛", "words": ["某论坛"], "review": True}],
    )
    await _scan(fake, repo, cfg)
    before, folders = fake.tree(), fake.dirs()

    first = await _apply(fake, repo, {Cloud115PlanKind.REVIEW}, batch=1, cfg=cfg)
    assert first.report.deleted == 0
    approved = {
        "/片/某系列/原版 - 分段/SSIS-001_1.mp4": "/原档/未核实/SSIS/SSIS-001/原版 - 分段/SSIS-001_1.mp4",
        "/片/某系列/原版 - 分段/SSIS-001_1.srt": "/原档/未核实/SSIS/SSIS-001/原版 - 分段/SSIS-001_1.srt",
        "/片/某系列/原版 - WMV/SSIS-001_1.mp4": "/原档/未核实/SSIS/SSIS-001/原版 - WMV/SSIS-001_1.mp4",
        "/片/某系列/原版 - 某论坛/SSIS-002.mp4": "/原档/未分类/SSIS/SSIS-002/某论坛-原版/SSIS-002.mp4",
        "/片/某系列/原版 - 某论坛/IPX-005/正片.mp4": "/原档/未分类/IPX/IPX-005/某论坛-原版/IPX-005 正片.mp4",
        "/片/某系列/ABP-009/第一段.mp4": "/原档/待审核/片/某系列/ABP-009/第一段.mp4",
    }
    waiting = {f"/原档/待审核{path}" for path in approved}
    assert set(fake.tree()) == {*waiting, "/片/某系列/原版 - DMM/SSIS-003.mp4"}
    assert folders <= fake.dirs()  # 腾空的文件夹也留着

    # 等审核时: 又来一份内容相同的, 两边都不删; 标了「不整理」的通过时不动; 重新打包只挑不用审核的.
    fake.add("/片/某系列/原版 - DMM/另一份/SSIS-002.mp4", size=7, sha1=C)
    await _scan(fake, repo, cfg)
    await repo.cloud115_annotate("held", hold=True)
    plan = await _plan(repo, cfg)
    assert plan.deletes == []
    assert {(step.kind, step.target_path) for step in plan.moves if step.file.path in waiting} == {
        (Cloud115PlanKind.APPROVED, target) for path, target in approved.items() if "ABP-009" not in path
    }
    selection = select_originals(
        await repo.cloud115_files(),
        scope=Scope.from_config(cfg),
        versions=Versions.from_config(cfg),
        marks=await repo.cloud115_marks(),
        holds=await repo.processing_hold_snapshot(),
        packed=(),
    )
    assert {item.first.path.rsplit("/", 1)[0] for item in selection.originals} == {
        "/片/某系列/原版 - DMM",
        "/片/某系列/原版 - DMM/另一份",
    }

    await _apply(fake, repo, {Cloud115PlanKind.APPROVED}, batch=2, cfg=cfg)
    assert {path for path in fake.tree() if path.startswith("/原档/")} == set(approved.values())
    settled = await _plan(repo, cfg)
    assert not [step for step in settled.moves if step.file.path.startswith("/原档/")]
    assert [step.file.name for step in settled.deletes] == ["SSIS-002.mp4"]  # 归档之后照常查副本

    for batch in (2, 1):
        await _undo(fake, repo, batch)
    assert {path: file for path, file in fake.tree().items() if "/另一份/" not in path} == before


async def test_trusting_a_folder_later_moves_its_films_out_of_unverified(repo: Repository) -> None:
    fake = FakeCloud115()
    fake.add("/片/FC2系列/某卖家/原版 - DMM官方/FC2-1234567.mp4", size=9, sha1=A)
    fake.add("/片/FC2系列/另一家/FC2-7654321_SP.mp4", size=8, sha1=B)
    fake.add("/片/FC2系列/原版 - DMM官方/FC2-7777777.mp4", size=7, sha1=C)
    paths: dict[str, object] = {"include_paths": ["/片"], "trusted_paths": [], "folder_rules": []}
    await _scan(fake, repo, _cfg(**paths))
    before = fake.tree()
    await repo.upsert_metadata("FC2-7777777", studio="片库里的卖家", content_type=ContentType.FC2)
    await _apply(fake, repo, ALL_KINDS, cfg=_cfg(**paths))
    unverified = {
        "/原档/未核实/FC2/某卖家/FC2-1234567/DMM-原版/FC2-1234567.mp4",
        "/原档/未核实/FC2/另一家/FC2-7654321/FC2-7654321_SP.mp4",
        "/原档/未核实/FC2/片库里的卖家/FC2-7777777/DMM-原版/FC2-7777777.mp4",
    }
    assert set(fake.tree()) == unverified

    # 重新盘点 (索引行重建) 之后再标成来源可信: 按原来的文件夹名归档; 定不了来源的那部等用户选.
    trusted = _cfg(**{**paths, "trusted_paths": ["/片"]})
    assert await repo.cloud115_abandon_scan() is False
    await _scan(fake, repo, trusted)
    plan = await _plan(repo, trusted)
    assert plan.in_place == 1
    [unknown] = await repo.cloud115_for_keys([match_key("FC2-7654321")])
    await repo.cloud115_annotate(unknown.id, version="MGSTAGE-月额")
    await _apply(fake, repo, ALL_KINDS, batch=8, cfg=trusted)
    assert set(fake.tree()) == {
        "/原档/FC2/某卖家/FC2-1234567/DMM-原版/FC2-1234567.mp4",
        "/原档/FC2/另一家/FC2-7654321/MGSTAGE-月额-原版/FC2-7654321_SP.mp4",
        "/原档/FC2/片库里的卖家/FC2-7777777/DMM-原版/FC2-7777777.mp4",
    }
    assert fake.overwritten == []
    # 之后又不再标可信: 已归档的不搬回去.
    settled = await _plan(repo, _cfg(**paths))
    assert settled.moves == []
    for batch in (8, 7):
        await _undo(fake, repo, batch)
    assert fake.tree() == before


async def test_manual_marks_survive_a_rename_on_115(repo: Repository) -> None:
    fake = FakeCloud115()
    fake.add("/a/旧名/x.mp4", size=9, sha1=A, node_id="x")
    fake.add("/a/旧名/y.mp4", size=8, sha1=B, node_id="y")
    await _scan(fake, repo)
    await repo.cloud115_annotate("x", manual_number="abp-001", version="R18")
    await repo.cloud115_annotate("y", hold=True)
    next(node for node in fake.nodes.values() if node.name == "旧名").name = "新名"
    await _scan(fake, repo)
    rows = {row.id: row for row in await repo.cloud115_files()}
    assert (rows["x"].path, rows["x"].effective_number, rows["y"].hold) == ("/a/新名/x.mp4", "ABP-001", True)
    plan = await _plan(repo)
    assert [step.target_path for step in plan.moves] == ["/原档/未分类/ABP/ABP-001/R18-原版/ABP-001 x.mp4"]


async def test_partial_scan_lists_one_folder_and_keeps_the_rest(repo: Repository) -> None:
    fake = FakeCloud115()
    fake.add("/a/甲/SSIS-001.mp4", size=9, sha1=A)
    fake.add("/a/乙/SSIS-002.mp4", size=8, sha1=B)
    fake.add("/b/SSIS-003.mp4", size=7, sha1=C)
    narrow = _cfg(include_paths=["/a"])
    assert not await repo.cloud115_partial_scan(), "还没盘点过"
    await _scan(fake, repo, narrow)

    async def listed(cfg: Cloud115Config, path: str | None) -> tuple[set[str], int]:
        assert await repo.cloud115_partial_scan(path)
        assert not await repo.cloud115_partial_scan(path), "没做完时不能再开"
        fake.calls.clear()
        report = await _scan(fake, repo, cfg, page_size=100)
        assert report.finished
        return {row.path for row in await repo.cloud115_files()}, len(fake.calls)

    # 两处都变了, 只列其中一个文件夹: 另一处的变化看不到.
    fake.add("/a/甲/ABP-001.mp4", size=6, sha1=D)
    fake.add("/a/乙/ABP-002.mp4", size=5, sha1=E)
    paths, _ = await listed(narrow, "/a/甲")
    assert paths == {"/a/甲/SSIS-001.mp4", "/a/甲/ABP-001.mp4", "/a/乙/SSIS-002.mp4"}
    # 新加进范围的只列它 (根目录与范围的起点总要重列).
    paths, calls = await listed(_cfg(include_paths=["/a", "/b"]), None)
    assert paths == {"/a/甲/SSIS-001.mp4", "/a/甲/ABP-001.mp4", "/a/乙/SSIS-002.mp4", "/b/SSIS-003.mp4"}
    assert calls == 3
    assert (await repo.cloud115_latest_scan(finished=True)) == (await repo.cloud115_latest_scan())


async def test_junk_outside_film_folders_and_files_out_of_scope_stay(repo: Repository) -> None:
    fake = FakeCloud115()
    fake.add("/x/SSIS-001/SSIS-001.mp4", size=500, sha1=A)
    fake.add("/x/SSIS-001/最新地址.url", size=1)
    fake.add("/x/SSIS-001/宣传/加群.exe", size=1)
    fake.add("/x/合集/ABP-001.mp4", size=500, sha1=B)
    fake.add("/x/合集/ABP-002.mp4", size=500, sha1=C)
    fake.add("/x/合集/说明/readme.html", size=1)
    fake.add("/x/IPX-001.mp4", size=500, sha1=D)
    fake.add("/x/setup.exe", size=1)
    fake.add("/x/某游戏/game.exe", size=1)
    fake.add("/x/某游戏/web/index.html", size=1)
    fake.add("/游戏/某游戏/game.exe", size=1)
    fake.add("/游戏/某游戏/ABP-001.mp4", size=500, sha1=B)
    cfg = _cfg(include_paths=["/x"])
    await _scan(fake, repo, cfg)
    plan = await _plan(repo, cfg)
    assert {step.file.path for step in plan.deletes} == {"/x/SSIS-001/最新地址.url", "/x/SSIS-001/宣传/加群.exe"}
    assert not any(step.file.path.startswith("/游戏") for step in plan.moves)
    # 索引还是旧范围时, 清单也按现在的设置收窄.
    narrow = _cfg(include_paths=["/x/合集"])
    plan = await _plan(repo, narrow)
    assert plan.deletes == [] and {step.number for step in plan.moves} == {"ABP-001", "ABP-002"}


@pytest.mark.parametrize(
    ("path", "covers", "enters"),
    [
        ("/", False, True),
        ("/a", False, True),
        ("/a/b", True, True),
        ("/a/b/c", True, True),
        ("/a/bc", False, False),
        ("/a/b/skip", False, False),
        ("/a/b/skip/x", False, False),
        ("/Amane/SSIS", True, True),
        ("/other", False, False),
    ],
)
async def test_scope_boundaries(path: str, covers: bool, enters: bool) -> None:
    scope = Scope(include=("/a/b",), exclude=("/a/b/skip",), archive="/Amane")
    assert (scope.covers(path), scope.enters(path)) == (covers, enters)


async def test_plan_preview_follows_new_rules_without_writing(repo: Repository) -> None:
    """(fork) 预览按新规则算, 但不改索引; 执行清单 / 改设置时才写回."""
    fake = FakeCloud115()
    fake.add("/a/加群看更多.mp4", size=10)
    await _scan(fake, repo, _cfg(junk_keyword_max_mb=300))

    plan = await current_plan(repo, _cfg(junk_keywords=[]), {})

    assert not plan.deletes
    assert [row.category for row in await repo.cloud115_files()] == ["junk"]


async def test_old_transcoded_packs_get_a_number_without_moving(repo: Repository) -> None:
    """归档里没带版本号的转码包原地改名补 v00; 认不出的、带号的、原版、还要移动的、归档外的都不列."""
    fake = FakeCloud115()
    films = "/原档/未分类/ABC"
    renamed = {
        f"{films}/ABC-101/DMM-NAS版/ABC-101-DMM-NAS版-1080P.rar": "ABC-101-DMM-NAS版-v00-1080P.rar",
        f"{films}/ABC-102/NAS版/ABC-102-CD1-NAS版-1080P.rar": "ABC-102-CD1-NAS版-v00-1080P.rar",
    }
    kept = [
        f"{films}/ABC-103/DMM-NAS版/ABC-103-DMM-NAS版-v01-1080P.rar",
        f"{films}/ABC-104/DMM-NAS版/ABC-104.rar",
        f"{films}/ABC-105/DMM-原版/ABC-105-DMM-原版-1080P.rar",
        f"{films}/ABC-106/DMM-NAS版/ABC-106-DMM-NAS版.rar",
        f"{films}/ABC-106/DMM-NAS版/ABC-106-DMM-NAS版-v00.rar",
    ]
    moving = [
        "/原档/别处/ABC-107/DMM-NAS版/ABC-107-DMM-NAS版.rar",
        "/下载/ABC-108/DMM-NAS版/ABC-108-DMM-NAS版.rar",
    ]
    for index, path in enumerate([*renamed, *kept, *moving]):
        fake.add(path, size=10, sha1=f"{index:040X}")
    await _scan(fake, repo)
    before = fake.tree()

    plan = await _plan(repo)
    listed = {step.file.path: step for step in plan.moves if step.kind is Cloud115PlanKind.NUMBER_PACKS}
    assert {path: step.name for path, step in listed.items()} == renamed
    assert f"{films}/ABC-106/DMM-NAS版/ABC-106-DMM-NAS版.rar" in {item.file.path for item in plan.blocked}
    assert set(moving) <= {step.file.path for step in plan.moves}

    report = (await _apply(fake, repo, {Cloud115PlanKind.NUMBER_PACKS})).report

    assert (report.renamed, report.moved, report.deleted) == (2, 0, 0), report.problems
    targets = {path: f"{path.rsplit('/', 1)[0]}/{name}" for path, name in renamed.items()}
    assert fake.tree() == {targets.get(path, path): found for path, found in before.items()}
    assert not [step for step in (await _plan(repo)).moves if step.kind is Cloud115PlanKind.NUMBER_PACKS]

    await _undo(fake, repo, 7)
    assert fake.tree() == before

"""盘点 → 整理清单 → 执行 → 撤销, 全程跑在假 115 (``fake.FakeCloud115``) 与真实 SQLite 上; 断言网盘的最终状态."""

from __future__ import annotations

from typing import TYPE_CHECKING

import pytest
import pytest_asyncio

from amane.cloud115.api import LoginLost, Rejected, StopReason, Throttled, Unreachable
from amane.cloud115.apply import MAX_CONSECUTIVE_REJECTED, Applier
from amane.cloud115.classify import Classifier
from amane.cloud115.plan import Cloud115PlanKind, build_plan
from amane.cloud115.scan import Scanner
from amane.config.manager import Cloud115Config
from amane.handlers.cloud115 import ensure_rules

from .fake import FakeCloud115

if TYPE_CHECKING:
    from amane.db.repository import Repository

pytestmark = pytest.mark.asyncio(loop_scope="function")

A, B, C, D, E, F, G = (f"{c * 40}" for c in "ABCDEFG")


@pytest_asyncio.fixture(autouse=True)
async def _holds_ready(repo: Repository) -> None:
    """(fork) 暂停处理清单就绪 (没有要暂停的), 否则这类流程不执行."""
    await repo.initialize_processing_holds()


ALL_KINDS = set(Cloud115PlanKind)


def _messy() -> FakeCloud115:
    fake = FakeCloud115()
    fake.add("/下载/[色花堂]SSIS-001-C/[色花堂]SSIS-001-C.mp4", size=100, sha1=A)
    fake.add("/下载/[色花堂]SSIS-001-C/最新地址.url", size=1, sha1=B)
    fake.add("/下载/[色花堂]SSIS-001-C/SSIS-001.srt", size=2, sha1=C)
    fake.add("/备份/SSIS-001(1).mp4", size=100, sha1=A)
    fake.add("/杂/abp-123/1.mp4", size=50, sha1=D)
    fake.add("/杂/MIDE-500-cd1.mp4", size=60, sha1=E)
    fake.add("/杂/MIDE-500-cd2.mp4", size=61, sha1=F)
    fake.add("/杂/IPX-777.mp4", size=70, sha1="1" * 40)
    fake.add("/杂/IPX-777 4K.mp4", size=71, sha1="2" * 40)
    fake.add("/原档/SSNI/SSNI-100/SSNI-100.mp4", size=80, sha1=G)
    fake.add("/我的接收/广告.url", size=1)
    fake.add("/空/")
    return fake


def _cfg(**changes: object) -> Cloud115Config:
    return Cloud115Config.model_validate({"exclude_paths": ["/我的接收"], **changes})


async def _scan(fake: FakeCloud115, repo: Repository, cfg: Cloud115Config | None = None, *, page_size: int = 2):
    cfg = cfg or _cfg()
    return await Scanner(fake, repo, Classifier.from_config(cfg), excluded=cfg.exclude_paths, page_size=page_size).run()


async def _apply(
    fake: FakeCloud115, repo: Repository, kinds: set[Cloud115PlanKind], *, batch: int = 7, limit: int = 300
) -> Applier:
    cfg = _cfg()
    classifier = Classifier.from_config(cfg)
    latest = await repo.cloud115_latest_scan(finished=True)
    assert latest is not None and latest.id is not None
    plan = build_plan(
        await repo.cloud115_files(),
        classifier,
        archive_root=cfg.archive_root,
        library_keys=set(await repo.cloud115_library_films()),
    )
    applier = Applier(
        fake,
        repo,
        classifier,
        batch=batch,
        scan_id=latest.id,
        archive_root=cfg.archive_root,
        step_limit=limit,
        page_size=2,
        excluded=cfg.exclude_paths,
    )
    deletes, moves = plan.selected(kinds)
    await applier.run(deletes, moves)
    return applier


async def test_scan_indexes_whole_drive_skips_excluded_and_resumes(repo: Repository) -> None:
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
    again = await Scanner(fake, repo, Classifier.from_config(_cfg()), excluded=["/我的接收"], page_size=500).run(
        restart=True
    )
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


async def test_plan_lists_junk_copies_moves_and_multi_sources(repo: Repository) -> None:
    fake = _messy()
    await _scan(fake, repo)
    await repo.upsert_metadata("SSIS-001")
    plan = build_plan(
        await repo.cloud115_files(),
        Classifier.from_config(_cfg()),
        archive_root="原档",
        library_keys=set(await repo.cloud115_library_films()),
    )
    assert [(s.kind, s.file.path) for s in plan.deletes] == [
        (Cloud115PlanKind.JUNK, "/下载/[色花堂]SSIS-001-C/最新地址.url"),
        (Cloud115PlanKind.IDENTICAL, "/备份/SSIS-001(1).mp4"),
    ]
    assert plan.deletes[1].keeper is not None and plan.deletes[1].keeper.name == "[色花堂]SSIS-001-C.mp4"
    assert sorted((s.kind, s.file.path, s.target_path) for s in plan.moves) == [
        (
            Cloud115PlanKind.ORGANIZE_LIBRARY,
            "/下载/[色花堂]SSIS-001-C/[色花堂]SSIS-001-C.mp4",
            "/原档/SSIS/SSIS-001/SSIS-001.mp4",
        ),
        (Cloud115PlanKind.ORGANIZE_OTHER, "/杂/MIDE-500-cd1.mp4", "/原档/MIDE/MIDE-500/MIDE-500-CD1.mp4"),
        (Cloud115PlanKind.ORGANIZE_OTHER, "/杂/MIDE-500-cd2.mp4", "/原档/MIDE/MIDE-500/MIDE-500-CD2.mp4"),
        (Cloud115PlanKind.ORGANIZE_OTHER, "/杂/abp-123/1.mp4", "/原档/ABP/ABP-123/ABP-123.mp4"),
    ]
    assert [(m.number, len(m.files)) for m in plan.multi] == [("IPX-777", 2)]
    assert plan.in_place == 1 and plan.blocked == []


async def test_identical_keeper_prefers_archive_then_plain_name(repo: Repository) -> None:
    fake = FakeCloud115()
    fake.add("/a/SSIS-002 (1).mp4", size=9, sha1=A)
    fake.add("/b/SSIS-002.mp4", size=9, sha1=A)
    fake.add("/原档/SSIS/SSIS-002/SSIS-002.mp4", size=9, sha1=A)
    fake.add("/c/SSIS-003 (2).mp4", size=8, sha1=B)
    fake.add("/d/SSIS-003.mp4", size=8, sha1=B)
    await _scan(fake, repo)
    plan = build_plan(await repo.cloud115_files(), Classifier.from_config(_cfg()), archive_root="原档", library_keys=())
    kept = {s.file.path: s.keeper.path for s in plan.deletes if s.keeper is not None}
    assert kept == {
        "/a/SSIS-002 (1).mp4": "/原档/SSIS/SSIS-002/SSIS-002.mp4",
        "/b/SSIS-002.mp4": "/原档/SSIS/SSIS-002/SSIS-002.mp4",
        "/c/SSIS-003 (2).mp4": "/d/SSIS-003.mp4",
    }
    assert [s.file.path for s in plan.moves] == ["/d/SSIS-003.mp4"]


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
        "/原档/SSIS/SSIS-001/SSIS-001.mp4",
        "/原档/MIDE/MIDE-500/MIDE-500-CD1.mp4",
        "/原档/MIDE/MIDE-500/MIDE-500-CD2.mp4",
        "/原档/ABP/ABP-123/ABP-123.mp4",
        "/原档/SSNI/SSNI-100/SSNI-100.mp4",
        "/杂/IPX-777.mp4",
        "/杂/IPX-777 4K.mp4",
        "/下载/[色花堂]SSIS-001-C/SSIS-001.srt",
    } <= set(after)
    assert "/备份/SSIS-001(1).mp4" not in after and "/下载/[色花堂]SSIS-001-C/最新地址.url" not in after
    # 整理腾空的文件夹删到回收站; 原来就空的文件夹不动, 还有字幕的文件夹留着.
    assert "/备份" not in fake.dirs() and "/杂/abp-123" not in fake.dirs()
    assert {"/空", "/下载/[色花堂]SSIS-001-C"} <= fake.dirs()
    assert (report.deleted, report.dirs_removed) == (2, 2)
    # 索引跟着改了: 不用重新盘点就能看到新位置.
    paths = {row.path for row in await repo.cloud115_files()}
    assert "/原档/ABP/ABP-123/ABP-123.mp4" in paths and "/杂/abp-123/1.mp4" not in paths
    batches = await repo.cloud115_batches()
    assert [b.batch for b in batches] == [7] and batches[0].done == report.steps

    undo = Applier(
        fake,
        repo,
        Classifier.from_config(_cfg()),
        batch=8,
        scan_id=1,
        archive_root="原档",
        step_limit=1,
        page_size=2,
    )
    undone = await undo.undo(7)
    assert undone.stopped is None and (undone.skipped, undone.failed) == (0, 0)
    assert fake.tree() == before_files and fake.dirs() == before_dirs
    # 撤销时删掉的是本批新建的空文件夹 (115 上同样进回收站).
    assert {node.name for _, node, _ in fake.recycle} == {"SSIS", "SSIS-001", "MIDE", "MIDE-500", "ABP", "ABP-123"}
    assert {op.status for op in await repo.cloud115_ops(7)} == {"undone"}
    paths = {row.path for row in await repo.cloud115_files()}
    assert "/备份/SSIS-001(1).mp4" in paths and "/杂/abp-123/1.mp4" in paths


@pytest.mark.parametrize("occupant", ["ABP-123.mp4", "abp-123.MP4"])
async def test_apply_never_overwrites_and_skips_files_changed_since_scan(repo: Repository, occupant: str) -> None:
    fake = _messy()
    await _scan(fake, repo)
    # 盘点之后: 归档位置被别的文件占了 (索引里没有; 只差大小写的也算), 另一个文件被换了内容.
    fake.add(f"/原档/ABP/ABP-123/{occupant}", size=1, sha1="9" * 40)
    changed = next(node for node in fake.nodes.values() if node.name == "MIDE-500-cd1.mp4")
    changed.size = 999

    report = (await _apply(fake, repo, {Cloud115PlanKind.ORGANIZE_OTHER})).report
    assert fake.overwritten == []
    assert (report.skipped, report.failed, report.moved) == (2, 0, 2)
    assert any("已有同名文件" in text for text in report.problems)
    assert any("不一样了" in text for text in report.problems)
    assert fake.tree()[f"/原档/ABP/ABP-123/{occupant}"] == (1, "9" * 40)
    assert "/杂/abp-123/1.mp4" in fake.tree()


async def test_identical_copy_kept_when_keeper_disappeared(repo: Repository) -> None:
    fake = _messy()
    await _scan(fake, repo)
    keeper = next(node for node in fake.nodes.values() if node.name == "[色花堂]SSIS-001-C.mp4")
    del fake.nodes[keeper.id]
    report = (await _apply(fake, repo, {Cloud115PlanKind.IDENTICAL})).report
    assert (report.deleted, report.skipped) == (0, 1)
    assert "/备份/SSIS-001(1).mp4" in fake.tree()


async def test_apply_stops_on_account_errors_and_after_repeated_rejections(repo: Repository) -> None:
    fake = _messy()
    await _scan(fake, repo)
    fake.fail_always["delete"] = LoginLost("请重新登录", code=99)
    report = (await _apply(fake, repo, {Cloud115PlanKind.JUNK, Cloud115PlanKind.IDENTICAL})).report
    assert report.stopped is StopReason.LOGIN_LOST and report.deleted == 0 and report.remaining == 2
    assert await repo.cloud115_ops(7) == []

    many = FakeCloud115()
    for index in range(MAX_CONSECUTIVE_REJECTED + 3):
        many.add(f"/x/{index}.url", size=1)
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
    assert "/原档/ABP/ABP-123/ABP-123.mp4" in fake.tree() and fake.overwritten == []


async def test_undo_reports_what_it_could_not_put_back(repo: Repository) -> None:
    fake = _messy()
    await _scan(fake, repo)
    await _apply(fake, repo, {Cloud115PlanKind.JUNK, Cloud115PlanKind.ORGANIZE_OTHER})
    # 撤销前: 回收站被清空、原文件夹里出现了同名文件.
    fake.recycle.clear()
    fake.add("/杂/MIDE-500-CD1.mp4", size=3)
    report = await Applier(
        fake, repo, Classifier.from_config(_cfg()), batch=8, scan_id=1, archive_root="原档", step_limit=300, page_size=2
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
    plan = build_plan(await repo.cloud115_files(), Classifier.from_config(_cfg()), archive_root="原档", library_keys=())
    targets = {s.file.path: s.target_path for s in plan.moves}
    assert targets["/杂/IPX-777 4K.mp4"] == "/原档/IPX/IPX-778/IPX-778.mp4"
    assert targets["/杂/IPX-777.mp4"] == "/原档/IPX/IPX-777/IPX-777.mp4"
    assert "/杂/abp-123/1.mp4" not in targets and "/杂/MIDE-500-cd1.mp4" not in targets
    assert targets["/杂/MIDE-500-cd2.mp4"] == "/原档/MIDE/MIDE-500/MIDE-500-CD2.mp4"
    cleared = await repo.cloud115_annotate(rows["/杂/abp-123/1.mp4"].id, clear_manual=True)
    assert cleared is not None and cleared.effective_number == "ABP-123"
    assert await repo.cloud115_annotate("missing", hold=True) is None


async def test_rules_change_reclassifies_without_rescan(repo: Repository) -> None:
    fake = FakeCloud115()
    fake.add("/a/加群看更多.mp4", size=10)
    fake.add("/a/加群看更多 完整版.mp4", size=500 * 1024 * 1024)
    fake.add("/a/readme.html", size=1)
    await _scan(fake, repo)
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
        ({"page_size": 500}, True, 11, "/原档/ABP/ABP-123/ABP-123.mp4"),
        (
            {"page_size": 32, "exclude_paths": ["/我的接收"], "archive_root": "115原档"},
            False,
            12,
            "/115原档/ABP/ABP-123/ABP-123.mp4",
        ),
    ],
)
async def test_scan_and_plan_follow_settings(
    repo: Repository, changes: dict[str, object], listed_ads: bool, list_calls: int, target: str
) -> None:
    fake = _messy()
    for index in range(70):
        fake.add(f"/杂/abp-123/预览{index}.jpg", size=1)
    cfg = Cloud115Config.model_validate(changes)
    await _scan(fake, repo, cfg, page_size=cfg.page_size)
    paths = {row.path for row in await repo.cloud115_files()}
    assert ("/我的接收/广告.url" in paths) is listed_ads
    # 11 个目录; 70 多项的那个目录每页 32 项要列三页, 500 项一页; 被排除的目录不列.
    assert fake.calls.count("list_page") == list_calls
    plan = build_plan(
        await repo.cloud115_files(), Classifier.from_config(cfg), archive_root=cfg.archive_root, library_keys=()
    )
    assert target in {step.target_path for step in plan.moves}

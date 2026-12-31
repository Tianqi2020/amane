"""更新模式: 扫描发现已整理影片的中字生效值变了, 自动排「更新文件标记」任务 (FILE_MARKS), 执行时复用手动更新文件标记.

入库模式 (刚入库、没整理) 不在这里; 开关关闭时扫描与原来完全一样.
"""

from __future__ import annotations

import os
import time
from pathlib import Path
from typing import TYPE_CHECKING, Any

import pytest

import tests.api.test_file_marks as fm
from amane.db.models import TaskStatus, TaskType
from amane.handlers import FileMarksHandler, FileMarksPayload, RefreshHandler, RefreshPayload, ScanMode
from amane.handlers.refresh import chinese_subtitle_files, subtitle_still_settling
from amane.library import TRASH_DIRNAME
from amane.library.journal import ChangeJournal
from amane.media.watermarks import user_watermark_dir
from tests.api.test_file_marks import NFO, OLD, POSTER_URL, THUMB_URL, ZH_SRT, FakeClient, _expected
from tests.helpers import tree_snapshot, wait_until

if TYPE_CHECKING:
    from collections.abc import Callable

    from amane.app.runtime import AppRuntime
    from amane.db.repository import Repository
    from amane.handlers.protocol import FollowupTask

# 复用手动更新文件标记用例的夹具 (已整理好的视频、假下载、水印总开关打开的应用).
app = fm.app
runtime = fm.runtime
fake_client = fm.fake_client
probe = fm.probe
make_case = fm.make_case

JA_SRT = "1\n00:00:01,000 --> 00:00:03,000\n今日は天気がいいから、公園へ散歩に行きましょう。\n\n2\n00:00:04,000 --> 00:00:06,000\nはい、すぐに行きますので、少し待ってください。\n"


def _enable(runtime: AppRuntime, *, settle: int = 0, auto: bool = True, **watermark: Any) -> None:
    runtime.config.update({"file_marks": {"auto_update": auto, "settle_seconds": settle}})
    if watermark:
        runtime.config.update({"watermark": watermark})


async def _scan_result(repo: Repository, runtime: AppRuntime, library_id: int, root: Path) -> Any:
    handler = RefreshHandler(repo, file_marks=runtime.config.hot.file_marks)
    result = await handler.handle(
        RefreshPayload(library_id=library_id, path=str(root), scan={ScanMode.add}, scrape=set())
    )
    assert result.success is True
    return result


async def _scan(repo: Repository, runtime: AppRuntime, library_id: int, root: Path) -> list[FollowupTask]:
    """库扫描一次 (只扫描, 不派刮削), 返回其中的 FILE_MARKS 后继."""
    result = await _scan_result(repo, runtime, library_id, root)
    return [f for f in result.followups if f.task_type is TaskType.FILE_MARKS]


def _fail_reading_subtitles(monkeypatch: pytest.MonkeyPatch) -> None:
    """让读 .srt 文件一律抛 OSError (网络盘抖动)."""
    real_open = Path.open

    def flaky(self: Path, *args: Any, **kwargs: Any) -> Any:
        if self.suffix.lower() == ".srt":
            raise OSError("simulated read failure")
        return real_open(self, *args, **kwargs)

    monkeypatch.setattr(Path, "open", flaky)


def _touch(path: Path) -> None:
    stat = path.stat()
    os.utime(path, ns=(stat.st_atime_ns, stat.st_mtime_ns + 7_000_000_000))  # 让缓存的判定记录失效, 强制重读


def _handler(runtime: AppRuntime, repo: Repository) -> FileMarksHandler:
    return FileMarksHandler(
        repo,
        runtime.config.hot,
        runtime.resource_store,
        runtime.web_client,
        safe_dirs=runtime.safe_dirs,
        watermark_dir=user_watermark_dir(runtime.config.cold.data_dir),
        library_locks=runtime.library_locks,
    )


async def _run_task(runtime: AppRuntime, repo: Repository, followup: FollowupTask) -> Any:
    result = await _handler(runtime, repo).handle(FileMarksPayload.model_validate(followup.payload))
    assert result.result is not None
    return result


async def _effective(repo: Repository, media_id: int) -> bool:
    media = await repo.get_media_file(media_id)
    assert media is not None
    return media.has_subtitle


# ---------------------------------------------------------------- 触发: 值变了才排


@pytest.mark.asyncio(loop_scope="function")
async def test_subtitle_added_queues_one_task(
    runtime: AppRuntime, make_case: Callable[..., Any], seed_library: Repository, stop_worker: None
) -> None:
    """无 → 有: 扫描排一个任务, 载荷写明旧值 → 新值与字幕文件; 这时才写库, 再扫描不重复排."""
    _enable(runtime)
    case = await make_case()
    assert await _scan(seed_library, runtime, case.library_id, case.library_root) == []

    (case.folder / "ABC-123.srt").write_text(ZH_SRT, encoding="utf-8")
    (task,) = await _scan(seed_library, runtime, case.library_id, case.library_root)

    assert task.key == f"file_marks:{case.media_id}"
    payload = FileMarksPayload.model_validate(task.payload)
    assert (payload.media_file_id, payload.previous, payload.current) == (case.media_id, False, True)
    assert [Path(p).name for p in payload.subtitle_files] == ["ABC-123.srt"]
    assert "无中字 → 有中字" in payload.reason and "ABC-123.srt" in payload.reason
    assert await _effective(seed_library, case.media_id) is True
    await _run_task(runtime, seed_library, task)
    assert await _scan(seed_library, runtime, case.library_id, case.library_root) == []


@pytest.mark.asyncio(loop_scope="function")
async def test_subtitle_removed_queues_one_task(
    runtime: AppRuntime, make_case: Callable[..., Any], seed_library: Repository, stop_worker: None
) -> None:
    """有 → 无: 同样排一个, 依据取删除前判为中文的那份字幕."""
    _enable(runtime)
    case = await make_case("ABC-123-C.mp4")  # 同目录有中文 srt
    assert await _scan(seed_library, runtime, case.library_id, case.library_root) == []  # 生效值仍是有, 不触发

    (case.folder / "ABC-123-C.srt").unlink()
    (task,) = await _scan(seed_library, runtime, case.library_id, case.library_root)
    payload = FileMarksPayload.model_validate(task.payload)
    assert (payload.previous, payload.current) == (True, False)
    assert [Path(p).name for p in payload.subtitle_files] == ["ABC-123-C.srt"]
    assert "有中字 → 无中字" in payload.reason


@pytest.mark.asyncio(loop_scope="function")
async def test_unchanged_effective_value_does_not_queue(
    runtime: AppRuntime, make_case: Callable[..., Any], seed_library: Repository, stop_worker: None
) -> None:
    """字幕文件 mtime / 内容变了但判定结果没变 (仍中文; 日文字幕加进来仍无中字), 不排."""
    _enable(runtime)
    case = await make_case("ABC-123-C.mp4")
    await _scan(seed_library, runtime, case.library_id, case.library_root)
    srt = case.folder / "ABC-123-C.srt"
    before = (await seed_library.get_media_file(case.media_id)).subtitle_judgement  # type: ignore[union-attr]
    os.utime(srt, ns=(srt.stat().st_atime_ns, srt.stat().st_mtime_ns + 5_000_000_000))
    assert await _scan(seed_library, runtime, case.library_id, case.library_root) == []
    after = (await seed_library.get_media_file(case.media_id)).subtitle_judgement  # type: ignore[union-attr]
    assert after != before  # 记录照常刷新 (mtime 变了), 只是生效值没变

    srt.unlink()
    (task,) = await _scan(seed_library, runtime, case.library_id, case.library_root)  # 有 → 无, 触发一次 (见上一个用例)
    await _run_task(runtime, seed_library, task)
    (case.folder / "ABC-123-C.srt").write_text(JA_SRT, encoding="utf-8")  # 无 → 日文字幕: 生效值仍是无
    assert await _scan(seed_library, runtime, case.library_id, case.library_root) == []
    assert await _effective(seed_library, case.media_id) is False


@pytest.mark.asyncio(loop_scope="function")
@pytest.mark.parametrize("scenario", ["source_library", "unbound", "no_nfo", "setting_off", "link_template"])
async def test_ineligible_or_disabled_does_not_queue(
    scenario: str,
    runtime: AppRuntime,
    make_case: Callable[..., Any],
    seed_library: Repository,
    stop_worker: None,
    tmp_path: Path,
) -> None:
    """还没整理 (源库 / 未绑定条目)、库里没有 NFO、设置关闭: 字幕变了也不排, 但库里的中字值照常更新."""
    _enable(runtime, auto=scenario != "setting_off")
    kwargs: dict[str, Any] = {}
    if scenario == "source_library":
        target = tmp_path / "target"
        target.mkdir()
        kwargs["organize_target_id"] = (await seed_library.create_library(name="dest", path=str(target))).id
    elif scenario == "unbound":
        kwargs["bound"] = False
    elif scenario == "no_nfo":
        kwargs["nfo"] = False
    elif scenario == "link_template":
        kwargs["link_template"] = str(tmp_path / "links" / "{number}.strm")
    case = await make_case(**kwargs)
    await _scan(seed_library, runtime, case.library_id, case.library_root)
    (case.folder / "ABC-123.srt").write_text(ZH_SRT, encoding="utf-8")

    assert await _scan(seed_library, runtime, case.library_id, case.library_root) == []
    assert await _effective(seed_library, case.media_id) is True  # 不影响原有的扫描更新


@pytest.mark.asyncio(loop_scope="function")
async def test_unreadable_subtitle_defers_and_keeps_marks(
    runtime: AppRuntime,
    make_case: Callable[..., Any],
    seed_library: Repository,
    stop_worker: None,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """M1: 读字幕偶发失败 (有 → 读不出) 不排任务、不记录这次变化; 恢复后下一次扫描不会误触发, 也不留下「读不出」缓存."""
    _enable(runtime)
    case = await make_case("ABC-123-C.mp4")
    await _scan(seed_library, runtime, case.library_id, case.library_root)
    srt = case.folder / "ABC-123-C.srt"
    _touch(srt)
    with monkeypatch.context() as patch:
        _fail_reading_subtitles(patch)
        result = await _scan_result(seed_library, runtime, case.library_id, case.library_root)
    assert [f for f in result.followups if f.task_type is TaskType.FILE_MARKS] == []
    assert (result.result.file_marks, result.result.file_marks_deferred) == (0, 1)
    media = await seed_library.get_media_file(case.media_id)
    assert media is not None and media.has_subtitle is True  # 没记录「读不出」, 生效值仍是有
    assert (media.subtitle_judgement or {}).get("outcome") != "unreadable"

    # 读失败的记录即使被缓存 (旧版本留下的) 也不沿用: 恢复读取后重新判定, 值没变所以不排.
    result = await _scan_result(seed_library, runtime, case.library_id, case.library_root)
    assert result.result.file_marks == 0 and result.result.file_marks_deferred == 0
    media = await seed_library.get_media_file(case.media_id)
    assert media is not None and media.has_subtitle is True and (media.subtitle_judgement or {})["outcome"] == "chinese"


@pytest.mark.asyncio(loop_scope="function")
async def test_disabled_subtitle_detection_does_not_queue(
    runtime: AppRuntime, make_case: Callable[..., Any], seed_library: Repository, stop_worker: None
) -> None:
    """M1: 库的字幕扩展名清空 (关闭字幕发现) 后, 生效值照常变无 (角标熄灭), 但不自动去掉 NAS 上的标记."""
    _enable(runtime)
    case = await make_case("ABC-123-C.mp4")
    await _scan(seed_library, runtime, case.library_id, case.library_root)
    await seed_library.update_library(case.library_id, subtitle_extensions=[])
    result = await _scan_result(seed_library, runtime, case.library_id, case.library_root)
    assert [f for f in result.followups if f.task_type is TaskType.FILE_MARKS] == []
    assert result.result.file_marks == 0
    assert await _effective(seed_library, case.media_id) is False


@pytest.mark.asyncio(loop_scope="function")
async def test_task_skips_when_subtitle_unreadable_at_execution(
    runtime: AppRuntime,
    make_case: Callable[..., Any],
    seed_library: Repository,
    stop_worker: None,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """M1: 执行时重新检测出读不出 (或库关了字幕发现), 任务跳过并写明原因, NFO 与图片一字不改."""
    _enable(runtime)
    case = await make_case("ABC-123-C.mp4", poster_urls=[POSTER_URL])
    await _scan(seed_library, runtime, case.library_id, case.library_root)
    before = tree_snapshot(case.library_root)
    payload = FileMarksPayload(media_file_id=case.media_id, previous=True, current=False, reason="测试")

    _touch(case.folder / "ABC-123-C.srt")
    with monkeypatch.context() as patch:
        _fail_reading_subtitles(patch)
        done = await _handler(runtime, seed_library).handle(payload)
    assert done.success and done.result is not None and "字幕读不出" in (done.result.skipped or "")
    assert tree_snapshot(case.library_root) == before

    await seed_library.update_library(case.library_id, subtitle_extensions=[])
    done = await _handler(runtime, seed_library).handle(payload)
    assert done.result is not None and "关闭字幕发现" in (done.result.skipped or "")
    assert tree_snapshot(case.library_root) == before


@pytest.mark.asyncio(loop_scope="function")
async def test_task_waits_for_library_lock(
    runtime: AppRuntime, make_case: Callable[..., Any], seed_library: Repository, stop_worker: None
) -> None:
    """任务与整理 / 删除共用库锁: 锁被占着时不动文件, 放开后才执行."""
    import asyncio

    _enable(runtime)
    case = await make_case(poster_urls=[POSTER_URL])
    (case.folder / "ABC-123.srt").write_text(ZH_SRT, encoding="utf-8")
    lock = await runtime.library_locks.get(case.library_id)
    async with lock:
        running = asyncio.create_task(
            _handler(runtime, seed_library).handle(FileMarksPayload(media_file_id=case.media_id))
        )
        await asyncio.sleep(0.3)
        assert not running.done()
        assert "<tag>中文字幕</tag>" not in case.nfo.read_text(encoding="utf-8")
    done = await asyncio.wait_for(running, 30)
    assert done.success is True
    assert "<tag>中文字幕</tag>" in case.nfo.read_text(encoding="utf-8")


def test_gpu_guard_does_not_treat_file_marks_as_llm_task() -> None:
    from amane.sr.gpu_guard import llm_task_types

    assert TaskType.FILE_MARKS not in llm_task_types()


@pytest.mark.asyncio(loop_scope="function")
async def test_library_without_auto_setting_scans_exactly_as_before(
    runtime: AppRuntime, make_case: Callable[..., Any], seed_library: Repository, stop_worker: None
) -> None:
    """默认设置 (关): 不传配置的处理器与传了关闭配置的行为一致, 结果里计数为 0."""
    assert runtime.config.hot.file_marks.auto_update is False
    case = await make_case()
    (case.folder / "ABC-123.srt").write_text(ZH_SRT, encoding="utf-8")
    result = await RefreshHandler(seed_library).handle(
        RefreshPayload(library_id=case.library_id, path=str(case.library_root), scrape=set())
    )
    assert result.result is not None and result.result.file_marks == 0
    assert [f for f in result.followups if f.task_type is TaskType.FILE_MARKS] == []


# ---------------------------------------------------------------- 稳定后再触发


@pytest.mark.asyncio(loop_scope="function")
async def test_settling_subtitle_is_deferred_then_triggers(
    runtime: AppRuntime, make_case: Callable[..., Any], seed_library: Repository, stop_worker: None
) -> None:
    """字幕刚改过 (可能在复制): 本次不记录变化也不排; 稳定后下一次扫描记录并排任务."""
    _enable(runtime, settle=600)
    case = await make_case()
    await _scan(seed_library, runtime, case.library_id, case.library_root)
    srt = case.folder / "ABC-123.srt"
    srt.write_text(ZH_SRT, encoding="utf-8")  # mtime = 现在

    result = await _scan_result(seed_library, runtime, case.library_id, case.library_root)
    assert [f for f in result.followups if f.task_type is TaskType.FILE_MARKS] == []
    assert (result.result.file_marks, result.result.file_marks_deferred) == (0, 1)  # 推迟的有计数, 界面据此提示
    media = await seed_library.get_media_file(case.media_id)
    assert media is not None and media.has_external_subtitle is False  # 没记下, 下次还能发现变化

    old = time.time_ns() - 3600 * 1_000_000_000
    os.utime(srt, ns=(old, old))
    (task,) = await _scan(seed_library, runtime, case.library_id, case.library_root)
    assert FileMarksPayload.model_validate(task.payload).current is True


def test_settling_rule_edges() -> None:
    now = 1_000_000_000_000
    record = {"files": [{"path": "a.srt", "mtime_ns": now - 5_000_000_000}]}
    assert subtitle_still_settling(record, 30, now_ns=now) is True
    assert subtitle_still_settling(record, 5, now_ns=now) is False  # 刚好满窗口算稳定
    assert subtitle_still_settling(record, 0, now_ns=now) is False  # 0 = 不等待
    future = {"files": [{"path": "a.srt", "mtime_ns": now + 10_000_000_000}]}
    assert subtitle_still_settling(future, 30, now_ns=now) is False  # 时钟不一致不能永远等
    assert subtitle_still_settling({"files": []}, 30, now_ns=now) is False
    # size 稳定: 库里上次记录的 size 一致且过了 2 秒下限就不再等; size 对不上 (在长大) 或没有记录仍按 mtime 等
    previous = {"files": [{"path": "a.srt", "size": 100}]}
    grown = {"files": [{"path": "a.srt", "size": 100, "mtime_ns": now - 5_000_000_000}]}
    assert subtitle_still_settling(grown, 30, previous=previous, now_ns=now) is False
    fresh = {"files": [{"path": "a.srt", "size": 100, "mtime_ns": now - 1_000_000_000}]}
    assert subtitle_still_settling(fresh, 30, previous=previous, now_ns=now) is True  # 不到下限
    bigger = {"files": [{"path": "a.srt", "size": 200, "mtime_ns": now - 5_000_000_000}]}
    assert subtitle_still_settling(bigger, 30, previous=previous, now_ns=now) is True
    assert subtitle_still_settling(grown, 30, previous=None, now_ns=now) is True
    assert chinese_subtitle_files(
        {"files": [{"path": "a", "verdict": "chinese"}, {"path": "b", "verdict": "other"}]}
    ) == ["a"]
    assert chinese_subtitle_files(None) == []


# ---------------------------------------------------------------- 去重


@pytest.mark.asyncio(loop_scope="function")
async def test_same_video_queued_once(seed_library: Repository, stop_worker: None) -> None:
    """同一部片排了多次 (同一次扫描的重复键、不同次扫描) 只留一个排队任务."""
    repo = seed_library

    def mark(media_id: int, key: str) -> tuple[str, TaskType, dict[str, object], int]:
        return key, TaskType.FILE_MARKS, FileMarksPayload(media_file_id=media_id).model_dump(mode="json"), 0

    async def parent() -> int:
        task = await repo.create_task(TaskType.REFRESH, {})
        claimed = await repo.claim_next_task(exclude_types=[TaskType.FILE_MARKS])
        assert claimed is not None and claimed.id == task.id
        return task.id  # type: ignore[return-value]

    first = await parent()
    children = await repo.complete_task_with_followups(
        first, {}, [mark(7, "file_marks:7"), mark(7, "dup:7"), mark(8, "file_marks:8")]
    )
    second = await parent()
    again = await repo.complete_task_with_followups(second, {}, [mark(7, "file_marks:7")])

    queued = [
        t for t in await repo.list_tasks(task_types=[TaskType.FILE_MARKS], limit=100) if t.status is TaskStatus.QUEUED
    ]
    assert sorted((t.payload or {})["media_file_id"] for t in queued) == [7, 8]
    assert {c.id for c in children if (c.payload or {})["media_file_id"] == 7} == {again[0].id}


# ---------------------------------------------------------------- 端到端


@pytest.mark.asyncio(loop_scope="function")
async def test_end_to_end_add_then_remove_subtitle(
    runtime: AppRuntime,
    make_case: Callable[..., Any],
    seed_library: Repository,
    stop_worker: None,
    tmp_path: Path,
    fake_client: FakeClient,
) -> None:
    """放入中文 srt → 扫描 → 任务: NFO 补标签、poster 打角标 (默认只打 poster, thumb 保持干净, fanart 不动); 删掉 srt 后再来一遍全部撤掉."""
    _enable(runtime, targets=["poster"])
    case = await make_case(poster_urls=[POSTER_URL])
    fanart = (case.folder / "fanart.jpg").read_bytes()
    await _scan(seed_library, runtime, case.library_id, case.library_root)

    srt = case.folder / "ABC-123.srt"
    srt.write_text(ZH_SRT, encoding="utf-8")
    (task,) = await _scan(seed_library, runtime, case.library_id, case.library_root)
    done = await _run_task(runtime, seed_library, task)

    assert done.success is True
    result = done.result
    assert (result.has_subtitle, result.nfo.value, result.images.value) == (True, "changed", "updated")
    assert (result.poster.value, result.thumb.value) == ("updated", "updated")  # thumb 被换成无水印原图
    assert result.nfo_added == ["中文字幕"] and "无中字 → 有中字" in result.trigger
    assert "<tag>中文字幕</tag>" in case.nfo.read_text(encoding="utf-8")
    assert case.poster.read_bytes() == await _expected(runtime, POSTER_URL, tmp_path, subtitle=True)
    assert case.thumb.read_bytes() == await _expected(runtime, THUMB_URL, tmp_path)  # 干净原图, 没有角标
    assert (case.folder / "fanart.jpg").read_bytes() == fanart

    srt.unlink()
    (task,) = await _scan(seed_library, runtime, case.library_id, case.library_root)
    done = await _run_task(runtime, seed_library, task)
    result = done.result
    assert (result.has_subtitle, result.nfo.value, result.nfo_removed) == (False, "changed", ["中文字幕"])
    assert (result.poster.value, result.thumb.value) == ("updated", "unchanged")
    assert case.nfo.read_text(encoding="utf-8") == NFO
    assert case.poster.read_bytes() == await _expected(runtime, POSTER_URL, tmp_path)
    assert (case.folder / "fanart.jpg").read_bytes() == fanart


@pytest.mark.asyncio(loop_scope="function")
async def test_task_results_when_nothing_to_do_or_not_applicable(
    runtime: AppRuntime, make_case: Callable[..., Any], seed_library: Repository, stop_worker: None
) -> None:
    """执行时重新核对: 视频没了 / 设置已关 / 已不满足条件 -> 成功但写明跳过原因, 什么都不写."""
    _enable(runtime)
    case = await make_case(poster_urls=[POSTER_URL])
    before = tree_snapshot(case.library_root)
    payload = FileMarksPayload(media_file_id=case.media_id, previous=False, current=True, reason="测试")
    handler = _handler(runtime, seed_library)

    missing = await handler.handle(FileMarksPayload(media_file_id=999_999))
    assert missing.success and missing.result is not None and missing.result.skipped == "视频已不在库里"

    case.nfo.unlink()
    no_nfo = await handler.handle(payload)
    assert no_nfo.result is not None and "没有这个视频的 NFO" in (no_nfo.result.skipped or "")

    case.nfo.write_text(NFO, encoding="utf-8")
    _enable(runtime, auto=False)
    off = await _handler(runtime, seed_library).handle(payload)
    assert off.result is not None and off.result.skipped == "自动更新文件标记已关闭"
    assert tree_snapshot(case.library_root) == before


@pytest.mark.asyncio(loop_scope="function")
async def test_failed_item_fails_task_so_it_can_be_retried(
    runtime: AppRuntime, make_case: Callable[..., Any], seed_library: Repository, stop_worker: None
) -> None:
    """NFO 写不了 (不是 UTF-8) -> 任务失败并带结果, 任务页可按同一载荷重试."""
    _enable(runtime)
    case = await make_case(poster_urls=[POSTER_URL])
    case.nfo.write_bytes(b"\xff\xfe not utf8")
    (case.folder / "ABC-123.srt").write_text(ZH_SRT, encoding="utf-8")
    done = await _handler(runtime, seed_library).handle(FileMarksPayload(media_file_id=case.media_id))
    assert done.success is False and "UTF-8" in (done.error or "")
    assert done.result is not None and done.result.nfo is not None and done.result.nfo.value == "failed"


@pytest.mark.asyncio(loop_scope="function")
async def test_trash_batch_restorable_in_test_mode(
    runtime: AppRuntime,
    make_case: Callable[..., Any],
    seed_library: Repository,
    stop_worker: None,
    test_mode_journal: ChangeJournal,
) -> None:
    """测试模式下自动任务的写盘记账: 一键撤回后整棵目录树逐字节回到原样 (旧图也回来)."""
    from amane.handlers import LibraryTaskLocks, TestModeUndoHandler, TestModeUndoPayload

    _enable(runtime)
    case = await make_case(poster_urls=[POSTER_URL])
    await _scan(seed_library, runtime, case.library_id, case.library_root)
    before = tree_snapshot(case.library_root)
    srt = case.folder / "ABC-123.srt"
    srt.write_text(ZH_SRT, encoding="utf-8")
    (task,) = await _scan(seed_library, runtime, case.library_id, case.library_root)
    done = await _run_task(runtime, seed_library, task)
    assert done.success is True and done.result.nfo.value == "changed"
    assert test_mode_journal.effective_entries()
    assert (case.library_root / TRASH_DIRNAME).exists()  # 旧图进了回收批次
    assert tree_snapshot(case.library_root) != before

    srt.unlink()  # 撤回只管 amane 的改动, 字幕是用户的文件
    undo = await TestModeUndoHandler(seed_library, library_locks=LibraryTaskLocks()).handle(TestModeUndoPayload())
    assert undo.success is True and undo.result is not None and (undo.result.skipped, undo.result.failed) == (0, 0)
    assert tree_snapshot(case.library_root) == before
    assert (case.folder / "poster.jpg").read_bytes() == OLD


@pytest.mark.asyncio(loop_scope="function")
async def test_task_writes_are_recorded_in_outputs_manifest(
    runtime: AppRuntime,
    make_case: Callable[..., Any],
    seed_library: Repository,
    stop_worker: None,
    tmp_path: Path,
    fake_client: FakeClient,
) -> None:
    """自动任务改的 NFO、poster、thumb 都进成果清单 (outputs.db), 归属是这部片; 旧图经回收批次, 不直接覆盖."""
    from amane.library.outputs import OutputQuery, OutputsStore, set_outputs

    store = OutputsStore(tmp_path / "_data" / "outputs.db")
    store.version_source = lambda: "test-version"
    previous = set_outputs(store)
    try:
        _enable(runtime, targets=["poster", "thumb"])
        case = await make_case(poster_urls=[POSTER_URL])
        await _scan(seed_library, runtime, case.library_id, case.library_root)
        (case.folder / "ABC-123.srt").write_text(ZH_SRT, encoding="utf-8")
        (task,) = await _scan(seed_library, runtime, case.library_id, case.library_root)
        done = await _run_task(runtime, seed_library, task)
        assert done.success is True and done.result.nfo.value == "changed"
        assert (done.result.poster.value, done.result.thumb.value) == ("updated", "updated")

        rows, _ = store.list_rows(OutputQuery(), limit=100)
        by_path = {Path(r["path"]).name: r for r in rows if r["action"] in {"create", "replace"}}
        for name, kind in (("ABC-123.nfo", "nfo"), ("poster.jpg", "poster"), ("thumb.jpg", "thumb")):
            row = by_path[name]
            assert row["kind"] == kind, name
            assert row["media_file_id"] == case.media_id, name
            assert row["library_id"] == case.library_id, name
    finally:
        set_outputs(previous)
        store.close()


@pytest.mark.asyncio(loop_scope="function")
async def test_task_rereads_library_after_getting_lock(
    runtime: AppRuntime, make_case: Callable[..., Any], seed_library: Repository, stop_worker: None, tmp_path: Path
) -> None:
    """等锁期间库被设了链接模板: 拿到锁后重读库, 不再满足条件, 什么都不写."""
    import asyncio

    _enable(runtime)
    case = await make_case(poster_urls=[POSTER_URL])
    (case.folder / "ABC-123.srt").write_text(ZH_SRT, encoding="utf-8")
    lock = await runtime.library_locks.get(case.library_id)
    async with lock:
        running = asyncio.create_task(
            _handler(runtime, seed_library).handle(FileMarksPayload(media_file_id=case.media_id))
        )
        await wait_until(lambda: lock._waiters)  # 处理器读过一次库, 排在锁上了
        await seed_library.update_library(case.library_id, link_template=str(tmp_path / "links" / "{number}.strm"))
    done = await asyncio.wait_for(running, 30)
    assert done.result is not None and "链接模板" in (done.result.skipped or "")
    assert "<tag>中文字幕</tag>" not in case.nfo.read_text(encoding="utf-8")


def test_only_read_error_records_are_not_reused() -> None:
    """偶发读失败 (OSError) 的判定记录不沿用 (否则被缓存成长期结论); 空文件 / 二进制这类确定结论照常沿用."""
    from amane.library.subtitle_judgement import SUBTITLE_RULE_VERSION, SubtitleFile, SubtitleOutcome, can_reuse

    item = SubtitleFile(path=Path("a.srt"), size=1, mtime_ns=2)
    base = {
        "rule_version": SUBTITLE_RULE_VERSION,
        "outcome": SubtitleOutcome.OTHER,
        "extensions": [".srt"],
        "files": [{"path": "a.srt", "size": 1, "mtime_ns": 2, "verdict": "other"}],
    }
    assert can_reuse(base, [item], enabled=True, extensions=["srt"]) is True
    permanent = {**base, "files": [{**base["files"][0], "verdict": "unreadable", "read_error": False}]}
    assert can_reuse(permanent, [item], enabled=True, extensions=["srt"]) is True
    flaky = {**base, "files": [{**base["files"][0], "verdict": "unreadable", "read_error": True}]}
    assert can_reuse(flaky, [item], enabled=True, extensions=["srt"]) is False
    # 扩展名集合变了 (或旧记录没有这个键) 不沿用, 记录里的扩展名才始终是当时用的那组.
    assert can_reuse(base, [item], enabled=True, extensions=["srt", "ass"]) is False
    assert (
        can_reuse({k: v for k, v in base.items() if k != "extensions"}, [item], enabled=True, extensions=["srt"])
        is False
    )


BINARY_SUB = bytes(range(32)) * 8 + b"\x00\x01VobSub"


@pytest.mark.asyncio(loop_scope="function")
async def test_permanent_unreadable_does_not_block_chinese_added(
    runtime: AppRuntime, make_case: Callable[..., Any], seed_library: Repository, stop_worker: None
) -> None:
    """M-1: 二进制 .sub 与中文 .srt 并存: 无 → 有照常排任务、库里记成有, 连扫几次结果一致."""
    _enable(runtime)
    case = await make_case(subtitle_extensions=["srt", "sub"])
    await _scan(seed_library, runtime, case.library_id, case.library_root)
    (case.folder / "ABC-123.sub").write_bytes(BINARY_SUB)
    (case.folder / "ABC-123.srt").write_text(ZH_SRT, encoding="utf-8")
    (task,) = await _scan(seed_library, runtime, case.library_id, case.library_root)
    assert FileMarksPayload.model_validate(task.payload).current is True
    assert await _effective(seed_library, case.media_id) is True
    await _run_task(runtime, seed_library, task)
    for _ in range(2):
        result = await _scan_result(seed_library, runtime, case.library_id, case.library_root)
        assert (result.result.file_marks, result.result.file_marks_deferred) == (0, 0)
        assert await _effective(seed_library, case.media_id) is True


@pytest.mark.asyncio(loop_scope="function")
async def test_only_binary_sub_left_removes_marks(
    runtime: AppRuntime, make_case: Callable[..., Any], seed_library: Repository, stop_worker: None
) -> None:
    """M-1: 原有中文字幕没了、只剩二进制 .sub (确定读不出): 有 → 无照常排任务, 不推迟."""
    _enable(runtime)
    case = await make_case("ABC-123-C.mp4", subtitle_extensions=["srt", "sub"])
    await _scan(seed_library, runtime, case.library_id, case.library_root)
    (case.folder / "ABC-123-C.srt").unlink()
    (case.folder / "ABC-123-C.sub").write_bytes(BINARY_SUB)
    (task,) = await _scan(seed_library, runtime, case.library_id, case.library_root)
    payload = FileMarksPayload.model_validate(task.payload)
    assert (payload.previous, payload.current) == (True, False)
    assert await _effective(seed_library, case.media_id) is False


@pytest.mark.asyncio(loop_scope="function")
async def test_permanent_unreadable_is_reused_not_reread(
    runtime: AppRuntime,
    make_case: Callable[..., Any],
    seed_library: Repository,
    stop_worker: None,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """M-1 / L-1: 二进制 .sub 的判定记录第二次扫描沿用, 不重读、不重写 (开关关着也一样)."""
    case = await make_case(subtitle_extensions=["srt", "sub"])
    (case.folder / "ABC-123.sub").write_bytes(BINARY_SUB)
    await _scan(seed_library, runtime, case.library_id, case.library_root)  # 默认开关关
    media = await seed_library.get_media_file(case.media_id)
    assert media is not None and (media.subtitle_judgement or {})["outcome"] == "unreadable"
    first = media.subtitle_judgement

    opened: list[str] = []
    real_open = Path.open

    def spy(self: Path, *args: Any, **kwargs: Any) -> Any:
        opened.append(self.name)
        return real_open(self, *args, **kwargs)

    monkeypatch.setattr(Path, "open", spy)
    await _scan(seed_library, runtime, case.library_id, case.library_root)
    assert "ABC-123.sub" not in opened
    media = await seed_library.get_media_file(case.media_id)
    assert media is not None and media.subtitle_judgement == first


@pytest.mark.asyncio(loop_scope="function")
async def test_unreadable_never_chinese_file_does_not_defer_removal(
    runtime: AppRuntime,
    make_case: Callable[..., Any],
    seed_library: Repository,
    stop_worker: None,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """M-1: 偶发读失败的是别的文件 (上次不是中文那份) 时, 不推迟: 中文字幕文件删除照常去标记."""
    _enable(runtime)
    case = await make_case("ABC-123-C.mp4", subtitle_extensions=["srt", "ass"])
    (case.folder / "ABC-123-C.ass").write_text(JA_SRT, encoding="utf-8")
    await _scan(seed_library, runtime, case.library_id, case.library_root)
    (case.folder / "ABC-123-C.srt").unlink()
    real_open = Path.open

    def flaky(self: Path, *args: Any, **kwargs: Any) -> Any:
        if self.suffix.lower() == ".ass":
            raise OSError("simulated read failure")
        return real_open(self, *args, **kwargs)

    monkeypatch.setattr(Path, "open", flaky)
    (task,) = await _scan(seed_library, runtime, case.library_id, case.library_root)
    assert FileMarksPayload.model_validate(task.payload).current is False


@pytest.mark.asyncio(loop_scope="function")
async def test_task_skips_only_when_chinese_file_read_error_at_execution(
    runtime: AppRuntime,
    make_case: Callable[..., Any],
    seed_library: Repository,
    stop_worker: None,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """M-1: 执行时复检同一口径: 原中文字幕偶发读不出才跳过; 换成二进制 .sub (确定结论) 照常去标记."""
    _enable(runtime)
    case = await make_case("ABC-123-C.mp4", subtitle_extensions=["srt", "sub"])
    await _scan(seed_library, runtime, case.library_id, case.library_root)
    srt = case.folder / "ABC-123-C.srt"
    payload = FileMarksPayload(media_file_id=case.media_id, previous=True, current=False, subtitle_files=[str(srt)])
    (case.folder / "ABC-123-C.sub").write_bytes(BINARY_SUB)
    _touch(srt)
    with monkeypatch.context() as patch:
        _fail_reading_subtitles(patch)
        done = await _handler(runtime, seed_library).handle(payload)
    assert done.result is not None and "读不出" in (done.result.skipped or "")
    srt.unlink()
    done = await _handler(runtime, seed_library).handle(payload)
    assert done.result is not None and not done.result.skipped


# ---------------------------------------------------------------- M-2: 规则变了只改库不排任务


async def _no_task_scan(repo: Repository, runtime: AppRuntime, case: Any) -> None:
    result = await _scan_result(repo, runtime, case.library_id, case.library_root)
    assert [f for f in result.followups if f.task_type is TaskType.FILE_MARKS] == []
    assert (result.result.file_marks, result.result.file_marks_deferred) == (0, 0)


@pytest.mark.asyncio(loop_scope="function")
async def test_reenabling_detection_updates_db_without_task(
    runtime: AppRuntime, make_case: Callable[..., Any], seed_library: Repository, stop_worker: None
) -> None:
    """M-2: 先关闭字幕发现再恢复: 库里的值回到「有」, 但不排任务 (NAS 上的文件没变过)."""
    _enable(runtime)
    case = await make_case("ABC-123-C.mp4")
    await _scan(seed_library, runtime, case.library_id, case.library_root)
    library = await seed_library.get_library(case.library_id)
    assert library is not None
    extensions = list(library.subtitle_extensions)
    await seed_library.update_library(case.library_id, subtitle_extensions=[])
    await _no_task_scan(seed_library, runtime, case)
    assert await _effective(seed_library, case.media_id) is False
    await seed_library.update_library(case.library_id, subtitle_extensions=extensions)
    await _no_task_scan(seed_library, runtime, case)
    assert await _effective(seed_library, case.media_id) is True


@pytest.mark.asyncio(loop_scope="function")
async def test_extension_change_updates_db_without_task(
    runtime: AppRuntime, make_case: Callable[..., Any], seed_library: Repository, stop_worker: None
) -> None:
    """M-2: 改字幕扩展名列表 (规则变了, 不是文件变了) 只改库不排任务; 之后真正的字幕文件变化仍然排任务."""
    _enable(runtime)
    case = await make_case("ABC-123-C.mp4", subtitle_extensions=["srt", "ass"])
    await _scan(seed_library, runtime, case.library_id, case.library_root)
    await seed_library.update_library(case.library_id, subtitle_extensions=["ass"])
    await _no_task_scan(seed_library, runtime, case)
    assert await _effective(seed_library, case.media_id) is False
    await seed_library.update_library(case.library_id, subtitle_extensions=["srt", "ass"])
    await _no_task_scan(seed_library, runtime, case)
    assert await _effective(seed_library, case.media_id) is True
    (case.folder / "ABC-123-C.srt").unlink()
    (task,) = await _scan(seed_library, runtime, case.library_id, case.library_root)
    assert FileMarksPayload.model_validate(task.payload).current is False


@pytest.mark.asyncio(loop_scope="function")
async def test_rule_version_change_updates_db_without_task(
    runtime: AppRuntime,
    make_case: Callable[..., Any],
    seed_library: Repository,
    stop_worker: None,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """M-2: 判定规则版本变了导致重判: 生效值变化只改库不排任务."""
    _enable(runtime)
    case = await make_case("ABC-123-C.mp4")
    (case.folder / "ABC-123-C.srt").write_text(JA_SRT, encoding="utf-8")  # 现规则判日文, 生效值假
    for queued in await _scan(seed_library, runtime, case.library_id, case.library_root):
        await _run_task(runtime, seed_library, queued)
    assert await _effective(seed_library, case.media_id) is False
    import amane.library.subtitle_judgement as sj

    monkeypatch.setattr(sj, "SUBTITLE_RULE_VERSION", sj.SUBTITLE_RULE_VERSION + 1)
    (case.folder / "ABC-123-C.srt").write_text(ZH_SRT, encoding="utf-8")  # 文件也变了: 仍按规则变处理
    await _no_task_scan(seed_library, runtime, case)
    assert await _effective(seed_library, case.media_id) is True


@pytest.mark.asyncio(loop_scope="function")
@pytest.mark.parametrize("how", ["failed", "never_ran"])
async def test_next_scan_queues_again_until_the_task_succeeds(
    how: str,
    runtime: AppRuntime,
    make_case: Callable[..., Any],
    seed_library: Repository,
    stop_worker: None,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """(Q556④) 库里的中字值排任务时就写了: 任务失败、或没跑成 (扫描中强杀 / 取消) 时, 下次扫描要补排, 做成了才不再排."""
    _enable(runtime)
    case = await make_case()
    await _scan(seed_library, runtime, case.library_id, case.library_root)
    (case.folder / "ABC-123.srt").write_text(ZH_SRT, encoding="utf-8")
    (task,) = await _scan(seed_library, runtime, case.library_id, case.library_root)

    if how == "failed":
        with monkeypatch.context() as patch:

            def refuse(*_: object, **__: object) -> None:
                raise PermissionError("read only")

            patch.setattr("amane.handlers.file_marks.patch_nfo_file_marks", refuse)
            assert (await _run_task(runtime, seed_library, task)).success is False
        assert [a for a in runtime.alerts.items() if a.key.endswith(":file_marks")]

    (again,) = await _scan(seed_library, runtime, case.library_id, case.library_root)
    payload = FileMarksPayload.model_validate(again.payload)
    assert (again.key, payload.previous, payload.current) == (task.key, False, True)

    assert (await _run_task(runtime, seed_library, again)).success is True
    assert not [a for a in runtime.alerts.items() if a.key.endswith(":file_marks")]
    assert await _scan(seed_library, runtime, case.library_id, case.library_root) == []

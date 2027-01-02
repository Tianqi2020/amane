"""整理进程被强杀 (不走 asyncio 取消, 没有任何收尾) 后的重启对账 (台账 Q85 / Q86).

子进程跑真实的 ``OrganizeHandler``, 在视频已挪、NFO / 字幕还没写时持着 SQLite 写锁 ``os._exit``;
重启 app 后这部片只能是两种结果之一: 整理做完整 (视频、字幕、NFO 到位且库记录一致), 或明确标成未完成并重新排队.
启动询问的三条分支 (继续 / 重新开始 / 丢弃) 各验一遍; 丢弃后仍须留有可见的未完成标记.
"""

import asyncio
import subprocess
import sys
import textwrap
from pathlib import Path

import pytest

from amane.app.resume import discard_all, restart_unfinished, snapshot_unfinished
from amane.config import HotSettings
from amane.db.models import INTENT_SIDECARS_PENDING, TaskStatus, TaskType
from amane.handlers.file import reconcile_organize_intents
from tests.api.conftest import make_app

_CRASH_SCRIPT = textwrap.dedent(
    """
    import asyncio, os, sqlite3, sys
    from pathlib import Path

    from amane.config import HotSettings
    from amane.db.engine import create_async_engine_from_path
    from amane.db.models import MediaFileStatus
    from amane.db.repository import Repository
    from amane.handlers import OrganizeHandler, OrganizePayload
    from amane.media import ResourceStore

    DB, LIB_ROOT, CRASH_POINT, LINK_TEMPLATE = sys.argv[1], sys.argv[2], sys.argv[3], sys.argv[4]

    def die():
        # 视频已挪; 路径提交到一半时另一连接持着写锁, 进程被杀
        raw = sqlite3.connect(DB)
        raw.execute("BEGIN IMMEDIATE")
        os._exit(9)

    async def die_before(*_a, **_k):
        die()

    async def main() -> None:
        engine = await create_async_engine_from_path(DB)
        repo = Repository(engine)
        root = Path(LIB_ROOT)
        src = root / "incoming" / "NSFS-039.mp4"
        src.parent.mkdir(parents=True)
        src.write_bytes(b"video")
        (src.parent / "NSFS-039.srt").write_text("subtitle")
        lib = await repo.create_library(
            name="t", path=LIB_ROOT, write_nfo=True, link_template=LINK_TEMPLATE or None, auto_organize=True
        )
        meta = await repo.upsert_metadata(number="NSFS-039", studio="Studio", title="T")
        await repo.create_media_file(
            lib.id, path=str(src), number="NSFS-039", status=MediaFileStatus.SCRAPED, metadata_id=meta.id
        )
        import amane.handlers.file as handler_file

        if CRASH_POINT == "after_link":
            real = handler_file.create_video_link

            async def link_then_die(*a, **k):
                result = await real(*a, **k)
                die()
                return result

            handler_file.create_video_link = link_then_die
        else:
            setattr(handler_file, CRASH_POINT, die_before)
        store = ResourceStore(engine, root.parent / "resources")
        await OrganizeHandler(repo, HotSettings(), store, None, [root.parent]).handle(OrganizePayload(library_id=lib.id, path=LIB_ROOT))
        print("NOT CRASHED", flush=True)

    asyncio.run(main())
    """
)


async def _settle(repo, media_id: int) -> None:
    """等补排的整理跑完 (最多 30 秒)."""
    for _ in range(300):
        row = await repo.get_media_file(media_id)
        tasks = await repo.list_tasks(task_types=[TaskType.ORGANIZE])
        busy = [t for t in tasks if t.status in (TaskStatus.QUEUED, TaskStatus.RUNNING)]
        if row is not None and not busy:
            return
        await asyncio.sleep(0.1)


def _worklog_text(lib_root: Path) -> str:
    return "".join(p.read_text(encoding="utf-8-sig") for p in lib_root.glob("_amane*"))


def _queued_organize(tasks: list, media_id: int) -> list:
    return [
        t
        for t in tasks
        if t.type is TaskType.ORGANIZE
        and t.status is TaskStatus.QUEUED
        and media_id in (t.payload or {}).get("media_file_ids", [])
    ]


@pytest.mark.asyncio(loop_scope="function")
@pytest.mark.parametrize("branch", ["continue", "restart", "discard"])
@pytest.mark.parametrize("crash_point", ["write_nfo_file", "after_link", "place_subtitles"])
async def test_killed_after_video_move_ends_complete_or_marked_unfinished(
    tmp_path: Path, crash_point: str, branch: str
) -> None:
    data_dir = tmp_path / "data"
    files_dir = tmp_path / "files"
    hot = HotSettings()
    hot.worker.resume_on_start = "ask"  # (Q617) 默认已是直接接着做, 本测试要停下来看补排的整理
    app = make_app(hot, data_dir, tmp_path / "logs", files_dir)  # 建好空库与配置, 尚未启动
    lib_root = files_dir / "lib"
    lib_root.mkdir()
    link_template = str(files_dir / "links" / "{number}.strm") if crash_point == "after_link" else ""

    proc = subprocess.run(
        [sys.executable, "-c", _CRASH_SCRIPT, str(data_dir / "amane.db"), str(lib_root), crash_point, link_template],
        capture_output=True,
        text=True,
        timeout=120,
        check=False,
        creationflags=getattr(subprocess, "CREATE_NO_WINDOW", 0),
    )
    assert proc.returncode == 9, proc.stdout + proc.stderr
    dest_dir = lib_root / "Studio" / "NSFS-039"
    dest = dest_dir / "NSFS-039.mp4"
    assert dest.exists(), "子进程应在视频挪完后被杀"
    assert (dest_dir / "NSFS-039.nfo").exists() == (crash_point == "place_subtitles")  # 无链接时 NFO 在视频旁
    assert not (dest_dir / "NSFS-039.srt").exists(), "崩溃点之前字幕不应已挪"

    ctx = app.router.lifespan_context(app)
    await ctx.__aenter__()
    try:
        runtime = app.state.runtime
        repo = runtime.repo
        media_id = 1
        row = await repo.get_media_file(media_id)
        assert row is not None and Path(row.path) == dest, "对账应把库记录补到新位置"
        # 此刻只补了路径: 意图记录保留为「附属文件待补」, 补排的整理在等用户决定, 工作文件留一行.
        intents = await repo.list_organize_intents()
        assert [(i.media_file_id, i.phase) for i in intents] == [(media_id, INTENT_SIDECARS_PENDING)]
        assert _queued_organize(await repo.list_tasks(task_types=[TaskType.ORGANIZE]), media_id), (
            "半成品没有重新排队整理"
        )
        assert "整理被打断" in _worklog_text(lib_root)

        scope = await snapshot_unfinished(repo)
        if branch == "discard":
            await discard_all(repo, scope)
            # 丢弃补排的整理: 片子仍有可见的未完成标记 (意图记录与工作文件), 下次启动再排.
            assert [i.phase for i in await repo.list_organize_intents()] == [INTENT_SIDECARS_PENDING]
            assert not _queued_organize(await repo.list_tasks(task_types=[TaskType.ORGANIZE]), media_id)
            assert "整理被打断" in _worklog_text(lib_root)
            await reconcile_organize_intents(repo)  # 模拟下一次启动
            assert _queued_organize(await repo.list_tasks(task_types=[TaskType.ORGANIZE]), media_id)
        else:
            if branch == "restart":
                await restart_unfinished(repo, scope)
            runtime.worker.set_paused(False)  # 用户选择继续 / 重新开始: 补排的整理补齐 NFO、字幕, 且不再挪视频
            await _settle(repo, media_id)
            nfo_dir = files_dir / "links" if crash_point == "after_link" else dest_dir  # 有链接时 NFO 跟着链接放
            assert (nfo_dir / "NSFS-039.nfo").exists(), "NFO 未补写"
            assert (nfo_dir / "NSFS-039.srt").exists(), "字幕未跟到去向目录 (有链接时落在链接旁)"
            assert not (lib_root / "incoming" / "NSFS-039.srt").exists()
            if crash_point == "after_link":
                assert (files_dir / "links" / "NSFS-039.strm").exists(), "链接未补建"
            assert await repo.list_organize_intents() == [], "整理成功落盘后意图记录应清除"
        await repo.create_library(name="after", path=str(tmp_path / "other"))  # 没有遗留写锁
    finally:
        await ctx.__aexit__(None, None, None)


@pytest.mark.asyncio(loop_scope="function")
async def test_default_policy_leaves_held_organize_queued(tmp_path: Path) -> None:
    """(Q617) 默认直接接着做时, 整理被设成暂不执行的, 对账补排的整理仍停在队列里."""
    data_dir = tmp_path / "data"
    files_dir = tmp_path / "files"
    hot = HotSettings()
    hot.worker.held_types = [TaskType.ORGANIZE]
    app = make_app(hot, data_dir, tmp_path / "logs", files_dir)
    lib_root = files_dir / "lib"
    lib_root.mkdir()
    proc = subprocess.run(
        [sys.executable, "-c", _CRASH_SCRIPT, str(data_dir / "amane.db"), str(lib_root), "write_nfo_file", ""],
        capture_output=True,
        text=True,
        timeout=120,
        check=False,
        creationflags=getattr(subprocess, "CREATE_NO_WINDOW", 0),
    )
    assert proc.returncode == 9, proc.stdout + proc.stderr
    async with app.router.lifespan_context(app):
        runtime = app.state.runtime
        assert runtime.worker.is_paused is False
        await asyncio.sleep(1)
        assert _queued_organize(await runtime.repo.list_tasks(task_types=[TaskType.ORGANIZE]), 1)
        assert not (lib_root / "Studio" / "NSFS-039" / "NSFS-039.nfo").exists()  # 补写 NFO 的那个任务没跑

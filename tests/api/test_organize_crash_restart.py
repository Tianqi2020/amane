"""整理进程被强杀 (不走 asyncio 取消, 没有任何收尾) 后的重启对账 (台账 Q85 / Q86).

子进程跑真实的 ``OrganizeHandler``, 在视频已挪、NFO / 字幕还没写时持着 SQLite 写锁 ``os._exit``;
重启 app 后这部片只能是两种结果之一: 整理做完整 (视频、字幕、NFO 到位且库记录一致), 或明确标成未完成并重新排队.
"""

import asyncio
import subprocess
import sys
import textwrap
from pathlib import Path

import pytest

from amane.config import HotSettings
from amane.db.models import TaskStatus, TaskType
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

    DB, LIB_ROOT, CRASH_POINT = sys.argv[1], sys.argv[2], sys.argv[3]

    async def die(*_a, **_k):
        # 视频已挪; 路径提交到一半时另一连接持着写锁, 进程被杀
        raw = sqlite3.connect(DB)
        raw.execute("BEGIN IMMEDIATE")
        os._exit(9)

    async def main() -> None:
        engine = await create_async_engine_from_path(DB)
        repo = Repository(engine)
        root = Path(LIB_ROOT)
        src = root / "incoming" / "NSFS-039.mp4"
        src.parent.mkdir(parents=True)
        src.write_bytes(b"video")
        (src.parent / "NSFS-039.srt").write_text("subtitle")
        lib = await repo.create_library(name="t", path=LIB_ROOT, write_nfo=True)
        meta = await repo.upsert_metadata(number="NSFS-039", studio="Studio", title="T")
        media = await repo.create_media_file(
            lib.id, path=str(src), number="NSFS-039", status=MediaFileStatus.SCRAPED, metadata_id=meta.id
        )
        import amane.handlers.file as handler_file
        setattr(handler_file, CRASH_POINT, die)
        store = ResourceStore(engine, root.parent / "resources")
        await OrganizeHandler(repo, HotSettings(), store).handle(OrganizePayload(library_id=lib.id, path=LIB_ROOT))
        print("NOT CRASHED", flush=True)

    asyncio.run(main())
    """
)


async def _settle(repo, media_id: int) -> None:
    """等重启后补排的整理跑完 (最多 30 秒)."""
    for _ in range(300):
        row = await repo.get_media_file(media_id)
        tasks = await repo.list_tasks(task_types=[TaskType.ORGANIZE])
        busy = [t for t in tasks if t.status in (TaskStatus.QUEUED, TaskStatus.RUNNING)]
        if row is not None and not busy:
            return
        await asyncio.sleep(0.1)


@pytest.mark.asyncio(loop_scope="function")
@pytest.mark.parametrize("crash_point", ["write_nfo_file", "place_subtitles"])
async def test_killed_after_video_move_ends_complete_or_requeued(tmp_path: Path, crash_point: str) -> None:
    data_dir = tmp_path / "data"
    files_dir = tmp_path / "files"
    app = make_app(HotSettings(), data_dir, tmp_path / "logs", files_dir)  # 建好空库与配置, 尚未启动
    lib_root = files_dir / "lib"
    lib_root.mkdir()

    proc = subprocess.run(
        [sys.executable, "-c", _CRASH_SCRIPT, str(data_dir / "amane.db"), str(lib_root), crash_point],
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
    assert (dest_dir / "NSFS-039.nfo").exists() == (crash_point == "place_subtitles")
    assert not (dest_dir / "NSFS-039.srt").exists(), "崩溃点之前字幕不应已挪"

    ctx = app.router.lifespan_context(app)
    await ctx.__aenter__()
    try:
        repo = app.state.runtime.repo
        media_id = (await repo.list_media_files())[0].id if hasattr(repo, "list_media_files") else 1
        row = await repo.get_media_file(media_id)
        assert row is not None and Path(row.path) == dest, "对账应把库记录补到新位置"
        assert await repo.list_organize_intents() == []
        # 此刻只改了路径: 必须明确标成未完成 (补排的整理任务在等用户决定继续), 不能留成看似完成的半成品.
        queued = [
            t
            for t in await repo.list_tasks(task_types=[TaskType.ORGANIZE])
            if t.status is TaskStatus.QUEUED and media_id in (t.payload or {}).get("media_file_ids", [])
        ]
        assert queued, "半成品没有重新排队整理"
        # 用户选择继续: 补排的整理把 NFO、字幕补齐, 且不再挪视频.
        app.state.runtime.worker.set_paused(False)
        await _settle(repo, media_id)
        assert (dest_dir / "NSFS-039.nfo").exists(), "NFO 未补写"
        assert (dest_dir / "NSFS-039.srt").exists(), "字幕未跟到去向目录"
        assert not (lib_root / "incoming" / "NSFS-039.srt").exists()
        await repo.create_library(name="after", path=str(tmp_path / "other"))  # 没有遗留写锁
    finally:
        await ctx.__aexit__(None, None, None)

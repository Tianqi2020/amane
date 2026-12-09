"""整理进程被强杀 (不走 asyncio 取消, 没有任何收尾) 后的重启对账 (台账 Q85).

子进程在「文件已挪、路径未提交」时持着 SQLite 写锁 ``os._exit``; 重启 app 后路径补到新位置, 意图清空, 库可写.
"""

import subprocess
import sys
import textwrap
from pathlib import Path

import pytest

from amane.config import HotSettings
from tests.api.conftest import _quiesce_worker, make_app

_CRASH_SCRIPT = textwrap.dedent(
    """
    import asyncio, os, sqlite3, sys
    from pathlib import Path

    from amane.db.engine import create_async_engine_from_path
    from amane.db.models import MediaFileStatus
    from amane.db.repository import Repository

    async def main(db: str, lib_root: str) -> None:
        engine = await create_async_engine_from_path(db)
        repo = Repository(engine)
        root = Path(lib_root)
        src = root / "incoming" / "NSFS-039.mp4"
        src.parent.mkdir(parents=True)
        src.write_bytes(b"video")
        lib = await repo.create_library(name="t", path=lib_root, write_nfo=False)
        meta = await repo.upsert_metadata(number="NSFS-039", studio="Studio")
        media = await repo.create_media_file(
            lib.id, path=str(src), number="NSFS-039", status=MediaFileStatus.SCRAPED, metadata_id=meta.id
        )
        dest = root / "Studio" / "NSFS-039" / "NSFS-039.mp4"
        await repo.begin_organize_intent(
            media.id, source_path=str(src), dest_path=str(dest), library_root=lib_root, dest_library_id=None
        )
        dest.parent.mkdir(parents=True)
        os.replace(src, dest)
        # 路径提交到一半: 另一连接持着写锁时进程被杀
        raw = sqlite3.connect(db)
        raw.execute("BEGIN IMMEDIATE")
        print(media.id, flush=True)
        os._exit(9)

    asyncio.run(main(sys.argv[1], sys.argv[2]))
    """
)


@pytest.mark.asyncio(loop_scope="function")
async def test_killed_after_move_is_reconciled_on_restart(tmp_path: Path) -> None:
    data_dir = tmp_path / "data"
    files_dir = tmp_path / "files"
    app = make_app(HotSettings(), data_dir, tmp_path / "logs", files_dir)  # 建好空库与配置, 尚未启动
    lib_root = files_dir / "lib"
    lib_root.mkdir()

    proc = subprocess.run(
        [sys.executable, "-c", _CRASH_SCRIPT, str(data_dir / "amane.db"), str(lib_root)],
        capture_output=True,
        text=True,
        timeout=120,
        check=False,
    )
    assert proc.returncode == 9, proc.stderr
    media_id = int(proc.stdout.strip().splitlines()[-1])
    dest = lib_root / "Studio" / "NSFS-039" / "NSFS-039.mp4"
    assert dest.exists() and not (lib_root / "incoming" / "NSFS-039.mp4").exists()

    ctx = app.router.lifespan_context(app)
    await ctx.__aenter__()
    try:
        repo = app.state.runtime.repo
        row = await repo.get_media_file(media_id)
        assert row is not None and Path(row.path) == dest, "重启对账应把路径补到新位置"
        assert await repo.list_organize_intents() == []
        await repo.create_library(name="after", path=str(tmp_path / "other"))  # 没有遗留写锁
    finally:
        await _quiesce_worker(app)
        await ctx.__aexit__(None, None, None)

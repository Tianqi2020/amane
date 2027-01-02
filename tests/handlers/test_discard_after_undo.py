"""(fork, Q610) 测试模式撤回后的弃置片收尾: 没接管时除了任务提示还要留日志 (任务取消时提示进不了结果)."""

from pathlib import Path
from types import SimpleNamespace
from typing import Any, cast

import pytest
from structlog.testing import capture_logs

from amane.handlers.discard import DiscardRestoreHandler
from amane.utils.path import path_key


@pytest.mark.asyncio
async def test_row_owned_by_another_movie_is_logged(tmp_path: Path) -> None:
    video = tmp_path / "V.mp4"
    video.write_bytes(b"v")
    archive = {"library_id": 1, "archive_path": str(tmp_path / "V.rar"), "video": {"path": str(video), "size": 1}}

    class Repo:
        async def list_libraries(self) -> list[Any]:
            return [SimpleNamespace(id=1)]

        async def list_discarded_ids(self) -> list[int]:
            return [5]

        async def get_metadata(self, _metadata_id: int) -> Any:
            return SimpleNamespace(number="AAA-001", discard={"archives": [archive]})

        async def get_media_file_by_path(self, _path: str) -> Any:
            return SimpleNamespace(metadata_id=9)

    handler = DiscardRestoreHandler.__new__(DiscardRestoreHandler)
    handler._repo = cast("Any", Repo())
    with capture_logs() as logs:
        await handler.after_test_undo({path_key(video)})

    assert [e["event"] for e in logs] == ["discard state not cleared: row owned by another movie"]

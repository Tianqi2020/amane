"""挑原档: 认番号与分集, 沿用取回时的记录, 跳过不是视频的和输出文件夹里的."""

from __future__ import annotations

from typing import TYPE_CHECKING

import pytest

from amane.config import HotSettings
from amane.db.cloud115_models import Cloud115Job, Cloud115JobKind, Cloud115JobStatus
from amane.db.transcode_models import TranscodeOrigin
from amane.transcode.sources import find_originals

if TYPE_CHECKING:
    from pathlib import Path

    from amane.db.repository import Repository

pytestmark = pytest.mark.asyncio(loop_scope="function")


async def test_finds_videos_with_what_was_recorded(repo: Repository, tmp_path: Path) -> None:
    names = ("ABC-123.mp4", "ABC-123.srt", "a/DEF-456-cd2.MKV", "a/holiday.mp4", "out/ABC-123.mp4", "GHI-789.mp4")
    for name in names:
        path = tmp_path / name
        path.parent.mkdir(exist_ok=True)
        path.write_bytes(b"12345")
    fetched = tmp_path / "GHI-789.mp4"
    changed = tmp_path / "ABC-123.mp4"
    files = [
        {"name": path.name, "size": size, "sha1": "AB" * 20, "local_path": str(path)}
        for path, size in ((fetched, 5), (changed, 999))
    ]
    plan: dict[str, object] = {"files": files, "version": "DMM", "transcoded": True}
    row = await repo.cloud115_add_job(
        Cloud115Job(kind=Cloud115JobKind.FETCH, number="GHI-789", variant="2020", match_key="ghi789", plan=plan)
    )
    await repo.cloud115_change_job(row.id or 0, status=Cloud115JobStatus.DONE)
    hot = HotSettings.model_validate({"transcode": {"output_folder": str(tmp_path / "out")}})

    found = {item.path.relative_to(tmp_path).as_posix(): item for item in await find_originals(repo, hot, [tmp_path])}

    assert set(found) == {"ABC-123.mp4", "a/DEF-456-cd2.MKV", "a/holiday.mp4", "GHI-789.mp4"}
    assert (found["a/DEF-456-cd2.MKV"].number, found["a/DEF-456-cd2.MKV"].cd) == ("DEF-456", 2)
    assert found["a/holiday.mp4"].number is None
    assert found["ABC-123.mp4"].fetched is None, "大小不同, 不是取回的那一个"
    record = found["GHI-789.mp4"].fetched
    assert record is not None and record.transcoded
    job = found["GHI-789.mp4"].job(TranscodeOrigin.PICKED)
    assert (job.number, job.variant, job.source_sha1, job.version) == ("GHI-789", "2020", "AB" * 20, "DMM")


async def test_says_which_path_is_missing(repo: Repository, tmp_path: Path) -> None:
    with pytest.raises(FileNotFoundError, match="nowhere"):
        await find_originals(repo, HotSettings(), [tmp_path / "nowhere"])
    single = tmp_path / "ABC-123.mp4"
    single.write_bytes(b"1")
    assert [item.path for item in await find_originals(repo, HotSettings(), [single])] == [single]

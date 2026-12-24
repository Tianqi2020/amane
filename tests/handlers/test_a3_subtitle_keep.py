"""(fork) 字幕目录读不出: 中字结论保持原样."""

from __future__ import annotations

from pathlib import Path
from typing import TYPE_CHECKING

import pytest

from amane.handlers._common import refresh_external_subtitle, register_media_file

if TYPE_CHECKING:
    from amane.db.repository import Repository


@pytest.mark.asyncio
async def test_unreadable_directory_keeps_stored_subtitle_flags(
    repo: Repository, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    library = await repo.create_library(name="t", path=str(tmp_path))
    assert library.id is not None
    video = tmp_path / "TEST-001.mp4"
    video.write_bytes(b"v")
    (tmp_path / "TEST-001.srt").write_text("1\n00:00:01,000 --> 00:00:02,000\n这是一段中文字幕内容\n", encoding="utf-8")
    media = await register_media_file(repo, library.id, video, library=library)
    assert media.has_external_subtitle

    def offline(_path: object) -> object:
        raise PermissionError("offline")

    monkeypatch.setattr("amane.library.subtitle_judgement.os.scandir", offline)
    await refresh_external_subtitle(repo, media, library)
    assert media.id is not None
    kept = await repo.get_media_file(media.id)
    assert kept is not None
    assert kept.has_external_subtitle

    monkeypatch.undo()
    (tmp_path / "TEST-001.srt").unlink()
    await refresh_external_subtitle(repo, kept, library)  # 读得到且确实没有了: 照常清掉
    gone = await repo.get_media_file(media.id)
    assert gone is not None
    assert not gone.has_external_subtitle

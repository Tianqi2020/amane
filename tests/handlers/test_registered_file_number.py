"""(fork) 扫描登记的文件带番号; 以前登记时没写的, 下次扫描补上."""

from pathlib import Path

import pytest

from amane.db import Repository
from amane.handlers._common import register_media_file
from amane.handlers.refresh import path_number_fill


@pytest.mark.asyncio(loop_scope="function")
async def test_registered_file_carries_its_number(repo: Repository, tmp_path: Path) -> None:
    library = await repo.create_library("lib", str(tmp_path))
    assert library.id is not None
    video = tmp_path / "ZZN-021.mp4"
    video.write_bytes(b"x")

    media = await register_media_file(repo, library.id, video, library=library)

    assert media.number == "ZZN-021"
    assert path_number_fill(media, video) == {}
    media.number = None
    assert path_number_fill(media, video) == {"number": "ZZN-021"}

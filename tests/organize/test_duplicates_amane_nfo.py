"""查重只认 Amane 自己写的 NFO (用户 2026-12-19 定: 旧 NFO、``.nfo.bak`` 不是可信来源, 不参与版本标记与内容比对)."""

from __future__ import annotations

from collections.abc import Iterator
from pathlib import Path

import pytest

from amane.db.models import MediaFile
from amane.library.outputs import OutputsStore, record_write, set_outputs
from amane.organize.duplicates import (
    DuplicateVersion,
    FileVersion,
    VersionSource,
    are_duplicates,
    file_version,
    is_amane_nfo,
    nfo_version,
    own_nfo_summary,
)
from amane.parsing import ContentType
from amane.utils.path import path_key

_BODY = "<movie><title>t</title><premiered>2021-03-04</premiered><tag>流出</tag></movie>"


@pytest.fixture
def store(tmp_path: Path) -> Iterator[OutputsStore]:
    created = OutputsStore(tmp_path / "_data" / "outputs.db")
    created.version_source = lambda: "test-version"
    previous = set_outputs(created)
    yield created
    set_outputs(previous)
    created.close()


def _video(tmp_path: Path, name: str = "ABC-123.mp4") -> Path:
    video = tmp_path / name
    video.write_bytes(b"v")
    return video


def test_old_nfo_and_backup_are_not_read(tmp_path: Path, store: OutputsStore) -> None:
    video = _video(tmp_path)
    video.with_suffix(".nfo").write_text(_BODY, encoding="utf-8")  # 没记在成果清单里 = 刮削之前的旧 NFO
    (tmp_path / "ABC-123.nfo.bak").write_text(_BODY, encoding="utf-8")
    assert not is_amane_nfo(video.with_suffix(".nfo"))
    assert not is_amane_nfo(tmp_path / "ABC-123.nfo.bak")
    assert nfo_version(video) is None
    assert (
        own_nfo_summary(MediaFile(id=1, path=str(video), path_key=path_key(video), library_id=1, metadata_id=1)) is None
    )
    media = MediaFile(id=1, path=str(video), path_key=path_key(video), library_id=1, metadata_id=1)
    assert file_version(media, ContentType.CENSORED) == FileVersion(DuplicateVersion.NORMAL, VersionSource.NONE)


def test_mirror_marked_movie_nfo_counts_as_amane_written(tmp_path: Path, store: OutputsStore) -> None:
    folder = tmp_path / "ABC-123"
    folder.mkdir()
    video = _video(folder)
    (folder / "movie.nfo").write_text(f'<!-- amane-movie-nfo source="ABC-123.nfo" -->\n{_BODY}', encoding="utf-8")
    assert nfo_version(video) is DuplicateVersion.LEAKED


def test_old_nfo_does_not_hold_back_a_same_version_pair(tmp_path: Path, store: OutputsStore) -> None:
    left, right = _video(tmp_path, "ABC-123.mp4"), _video(tmp_path, "ABC-123 b.mp4")
    left.with_suffix(".nfo").write_text(_BODY, encoding="utf-8")  # 旧 NFO 标「流出」也不算版本
    a = MediaFile(id=1, path=str(left), path_key=path_key(left), library_id=1, metadata_id=1)
    b = MediaFile(id=2, path=str(right), path_key=path_key(right), library_id=1, metadata_id=1)
    assert are_duplicates(a, b, ContentType.CENSORED)  # 两边都按普通版: 同版本 = 重复


def test_nfo_recorded_in_the_output_list_counts_and_a_changed_file_does_not(
    tmp_path: Path, store: OutputsStore
) -> None:
    video = _video(tmp_path)
    nfo = video.with_suffix(".nfo")
    nfo.write_text(_BODY, encoding="utf-8")
    record_write(nfo, kind="nfo", library_root=tmp_path)  # Amane 写出来的
    assert is_amane_nfo(nfo)
    assert nfo_version(video) is DuplicateVersion.LEAKED
    media = MediaFile(id=1, path=str(video), path_key=path_key(video), library_id=1, metadata_id=1)
    assert file_version(media, ContentType.CENSORED) == FileVersion(DuplicateVersion.LEAKED, VersionSource.NFO)
    summary = own_nfo_summary(media)
    assert summary is not None and summary.year == 2021
    # 之后被别人改过 (内容哈希对不上): 不再算 Amane 写的
    nfo.write_text(_BODY.replace("流出", "破解"), encoding="utf-8")
    assert not is_amane_nfo(nfo)
    assert nfo_version(video) is None

"""(fork) 登记位置上没有包时, 在当前等待上传文件夹下按文件名找 (从 115 取回的包可能放在别的子文件夹里)."""

from __future__ import annotations

import hashlib
import threading
from typing import TYPE_CHECKING

import pytest

from amane.db.discard import PackFile
from amane.library.discard import ArchiveState, RootProbe, check_archive
from amane.library.discard_pack import measure_pack
from amane.library.pack_locate import PackNotFound, locate_pack

if TYPE_CHECKING:
    from pathlib import Path


def _put(path: Path, data: bytes = b"pack") -> Path:
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_bytes(data)
    return path


def test_registered_place_wins_without_checking(tmp_path: Path) -> None:
    here = _put(tmp_path / "up" / "A.rar")
    _put(tmp_path / "up" / "sub" / "A.rar")

    assert locate_pack(str(here), str(tmp_path / "up"), size=99, accept=lambda _p: False) == here


def test_finds_the_only_match_by_name_size_and_content(tmp_path: Path) -> None:
    root = tmp_path / "new"
    gone = str(tmp_path / "old" / "A.rar")
    good = _put(root / "from115" / "deep" / "a.RAR")
    _put(root / "other" / "A.rar", b"different size")
    wrong = _put(root / "wrong" / "A.rar", b"kcap")
    _put(root / "A.rar.txt")

    assert locate_pack(gone, str(root), size=4, accept=lambda p: p != wrong) == good


@pytest.mark.parametrize(
    ("files", "accept", "words"),
    [
        ([], True, ["A.rar", "没有同名文件"]),
        (["x/A.rar"], False, ["A.rar", "1 个同名文件"]),
        (["x/A.rar", "y/A.rar"], True, ["A.rar", "2 个"]),
    ],
)
def test_reports_which_pack_is_missing(tmp_path: Path, files: list[str], accept: bool, words: list[str]) -> None:
    root = tmp_path / "up"
    root.mkdir()
    for name in files:
        _put(root / name)

    with pytest.raises(PackNotFound) as caught:
        locate_pack(str(root / "A.rar"), str(root), size=None, accept=lambda _p: accept)

    assert all(word in str(caught.value) for word in words)


def test_archive_check_sees_a_pack_brought_back_elsewhere(tmp_path: Path) -> None:
    root = tmp_path / "new"
    root.mkdir()
    gone = str(tmp_path / "old" / "A.rar")
    assert check_archive(gone, str(root)).state is ArchiveState.RELOCATED
    back = _put(root / "sub" / "A.rar")

    check = check_archive(gone, str(root), RootProbe(), size=4)

    assert (check.state, check.path) == (ArchiveState.PRESENT, str(back))
    assert check_archive(gone, str(root), RootProbe(), size=5).state is ArchiveState.RELOCATED


def test_one_probe_lists_the_folder_once(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    calls = 0
    from amane.library import pack_locate

    original = pack_locate.list_files

    def counting(root: Path) -> dict[str, list[Path]]:
        nonlocal calls
        calls += 1
        return original(root)

    monkeypatch.setattr(pack_locate, "list_files", counting)
    probe = RootProbe()
    for index in range(5):
        check_archive(str(tmp_path / f"{index}.rar"), str(tmp_path), probe)
    assert calls == 1


def test_measure_is_upper_case_sha1_like_the_115_index(tmp_path: Path) -> None:
    data = b"x" * 5_000_000
    path = _put(tmp_path / "a.rar", data)

    assert measure_pack(path) == PackFile(len(data), hashlib.sha1(data).hexdigest().upper())
    assert measure_pack(tmp_path / "gone.rar") == PackFile(None, None)
    stopped = threading.Event()
    stopped.set()
    assert measure_pack(path, stopped) == PackFile(len(data), None)

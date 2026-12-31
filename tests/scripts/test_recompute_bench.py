"""(fork) scripts/recompute_bench.py 只许指向副本: 配置给应用的、正被开着的数据目录拒绝."""

import sqlite3
from contextlib import closing
from pathlib import Path

import pytest

from scripts import recompute_bench as bench

from ..schema_template import copy_schema


@pytest.fixture(autouse=True)
def _no_real_desktop(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setenv("LOCALAPPDATA", str(tmp_path / "local"))
    monkeypatch.setenv("HOME", str(tmp_path / "home"))
    monkeypatch.delenv("AMANE_DATA_DIR", raising=False)


def _data_dir(path: Path) -> Path:
    path.mkdir(parents=True)
    copy_schema(path / "amane.db")
    with closing(sqlite3.connect(path / "amane.db")) as con:
        con.execute("PRAGMA journal_mode=WAL")
    (path / bench.COPY_MARKER).touch()
    return path


def test_refuses_an_unmarked_data_dir(tmp_path: Path) -> None:
    """启动方式任意、当时没开着的在用目录: 没有标记就不跑."""
    data = _data_dir(tmp_path / "live")
    (data / bench.COPY_MARKER).unlink()
    with pytest.raises(SystemExit, match="标记文件"):
        bench.check_data_dir(data)


def test_accepts_an_idle_copy(tmp_path: Path) -> None:
    bench.check_data_dir(_data_dir(tmp_path / "copy"))


def test_refuses_the_configured_data_dir(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    live = _data_dir(tmp_path / "live")
    monkeypatch.setenv("AMANE_DATA_DIR", str(live))
    with pytest.raises(SystemExit, match="配置的数据目录"):
        bench.check_data_dir(live)


def test_refuses_the_desktop_data_dirs(tmp_path: Path) -> None:
    default = bench.desktop_data_dirs()[0]
    release = _data_dir(tmp_path / "release")
    _data_dir(default)
    (default / "desktop.env").write_text(f'# AMANE_DATA_DIR=/unused\nAMANE_DATA_DIR="{release}"\n', encoding="utf-8")
    for live in (default, release):
        with pytest.raises(SystemExit, match="配置的数据目录"):
            bench.check_data_dir(live)


def test_refuses_a_database_that_is_open(tmp_path: Path) -> None:
    data = _data_dir(tmp_path / "busy")
    with closing(sqlite3.connect(data / "amane.db")) as holder:
        holder.execute("SELECT count(*) FROM actors").fetchone()
        with pytest.raises(SystemExit, match="开着"):
            bench.check_data_dir(data)


def test_refuses_a_directory_without_a_database(tmp_path: Path) -> None:
    (tmp_path / bench.COPY_MARKER).touch()
    with pytest.raises(SystemExit, match=r"没有 amane\.db"):
        bench.check_data_dir(tmp_path)

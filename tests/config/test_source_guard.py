"""数据目录不能放在源码仓库里 (Q126)."""

import os
from pathlib import Path
from unittest.mock import patch

import pytest

from amane.config import ColdSettings, ConfigManager
from amane.config.source_guard import (
    DataDirInSourceTreeError,
    ensure_outside_source_checkout,
    source_checkout_root,
)
from amane.db.sqlite_migrate import upgrade_sqlite_database


def _fake_checkout(tmp_path: Path) -> Path:
    root = tmp_path / "repo"
    root.mkdir()
    (root / "pyproject.toml").write_text("[project]\nname='x'\n", encoding="utf-8")
    (root / ".git").mkdir()
    return root


@pytest.mark.parametrize("rel", [".", "data", "data/amane.db", "a/b/c"])
def test_inside_checkout_refused(tmp_path: Path, rel: str) -> None:
    root = _fake_checkout(tmp_path)
    with pytest.raises(DataDirInSourceTreeError):
        ensure_outside_source_checkout(root / rel, root=root)


def test_outside_checkout_allowed(tmp_path: Path) -> None:
    root = _fake_checkout(tmp_path)
    ensure_outside_source_checkout(tmp_path / "elsewhere" / "data", root=root)
    ensure_outside_source_checkout(tmp_path / "repo-sibling", root=root)  # 名字以仓库名开头但不在仓库里


def test_relative_default_resolved_against_cwd(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    """没设 AMANE_DATA_DIR 时的 ``./data`` 按当前目录算: 在仓库目录里跑就拒绝."""
    root = _fake_checkout(tmp_path)
    monkeypatch.chdir(root)
    with pytest.raises(DataDirInSourceTreeError):
        ensure_outside_source_checkout(Path("data"), root=root)


def test_current_checkout_detected() -> None:
    """测试本身就是从源码检出跑的: 能认出仓库根, 仓库里的 data 被拒绝, 且不建任何文件."""
    root = source_checkout_root()
    assert root is not None
    target = root / "data-guard-probe"
    with pytest.raises(DataDirInSourceTreeError):
        ensure_outside_source_checkout(target)
    assert not target.exists()


def test_config_manager_refuses_repo_data_dir_without_creating_files() -> None:
    root = source_checkout_root()
    assert root is not None
    target = root / "data-guard-probe"
    with patch.dict(os.environ, {"AMANE_DATA_DIR": str(target)}, clear=False):
        cold = ColdSettings()
    with pytest.raises(DataDirInSourceTreeError):
        ConfigManager.with_cold(cold)
    assert not target.exists()


def test_upgrade_refuses_repo_db_without_creating_files() -> None:
    root = source_checkout_root()
    assert root is not None
    target = root / "data-guard-probe"
    with pytest.raises(DataDirInSourceTreeError):
        upgrade_sqlite_database(target / "amane.db", backup=False)
    assert not target.exists()

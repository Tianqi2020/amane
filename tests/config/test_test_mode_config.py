"""HotSettings.test_mode: 默认值随 AMANE_DEV, 持久化只写与默认值不同的取值."""

import os
import tomllib
from pathlib import Path
from unittest.mock import patch

import pytest

from amane.config import ColdSettings, ConfigManager, HotSettings


def _manager(tmp_path: Path, dev: str | None) -> ConfigManager:
    env = {"AMANE_DATA_DIR": str(tmp_path)}
    if dev is not None:
        env["AMANE_DEV"] = dev
    with patch.dict(os.environ, env, clear=False):
        if dev is None:
            os.environ.pop("AMANE_DEV", None)
        return ConfigManager.with_cold(ColdSettings())


def _toml(tmp_path: Path) -> dict:
    return tomllib.loads((tmp_path / "config.toml").read_text(encoding="utf-8"))


@pytest.mark.parametrize(
    ("dev", "expected"),
    [(None, False), ("0", False), ("", False), ("1", True), ("true", False)],
)
def test_default_follows_amane_dev(dev: str | None, expected: bool) -> None:
    env = {} if dev is None else {"AMANE_DEV": dev}
    with patch.dict(os.environ, env, clear=False):
        if dev is None:
            os.environ.pop("AMANE_DEV", None)
        assert HotSettings().test_mode.enabled is expected


def test_dev_build_user_turned_off_stays_off_after_restart(tmp_path: Path) -> None:
    mgr = _manager(tmp_path, "1")
    assert mgr.hot.test_mode.enabled is True
    assert "test_mode" not in _toml(tmp_path)  # 与默认值相同: 不写入

    with patch.dict(os.environ, {"AMANE_DEV": "1"}):  # 进程环境在整个运行期不变
        mgr.update({"test_mode": {"enabled": False}})

    assert _toml(tmp_path)["test_mode"] == {"enabled": False}
    assert _manager(tmp_path, "1").hot.test_mode.enabled is False


def test_release_build_user_turned_on_stays_on_after_restart(tmp_path: Path) -> None:
    mgr = _manager(tmp_path, None)
    assert mgr.hot.test_mode.enabled is False

    mgr.update({"test_mode": {"enabled": True}})

    assert _toml(tmp_path)["test_mode"] == {"enabled": True}
    assert _manager(tmp_path, None).hot.test_mode.enabled is True


def test_untouched_setting_follows_the_environment_of_each_start(tmp_path: Path) -> None:
    _manager(tmp_path, None)
    assert "test_mode" not in _toml(tmp_path)
    assert _manager(tmp_path, "1").hot.test_mode.enabled is True


def test_rejects_unknown_test_mode_field() -> None:
    with pytest.raises(ValueError, match=r"enabled|extra"):
        HotSettings.model_validate({"test_mode": {"enabled": "maybe"}})

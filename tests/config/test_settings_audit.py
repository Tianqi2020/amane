"""设置改动审计 (``settings changed``): 只记改了哪些字段的路径, 任何值 (密钥、cookie、地址) 都不进日志."""

from __future__ import annotations

import logging
from pathlib import Path

from structlog.testing import capture_logs

from amane.config import ColdSettings, ConfigManager
from amane.config.audit import MAX_PATHS, changed_paths
from amane.observability.logging import apply_debug_modules


def _config(tmp_path: Path) -> ConfigManager:
    return ConfigManager.with_cold(ColdSettings(data_dir=tmp_path / "data", log_dir=tmp_path / "logs"))


def test_changed_paths_are_leaf_paths() -> None:
    old = {"a": {"x": 1, "y": [1, 2]}, "b": 1, "c": {"k": 1}}
    new = {"a": {"x": 2, "y": [1, 2, 3]}, "b": 1, "c": {"k": 1, "z": 2}}
    assert changed_paths(old, new) == ["a.x", "a.y", "c.z"]
    assert changed_paths(old, old) == []


def test_update_logs_changed_paths_without_values(tmp_path: Path) -> None:
    config = _config(tmp_path)
    secret = "sk-test-VALUE-that-must-not-leak"
    with capture_logs() as logs:
        config.update({"llm": {"api_key": secret, "model": "some-model-name"}, "logging": {"level": "DEBUG"}})
    (line,) = [r for r in logs if r["event"] == "settings changed"]
    assert line["paths"] == ["llm.api_key", "llm.model", "logging.level"]
    assert line["log_level"] == "info" and line["count"] == 3
    dumped = repr(line)
    assert secret not in dumped and "some-model-name" not in dumped


def test_update_without_effective_change_logs_nothing(tmp_path: Path) -> None:
    config = _config(tmp_path)
    config.update({"logging": {"level": "DEBUG"}})
    with capture_logs() as logs:
        config.update({"logging": {"level": "DEBUG"}})
    assert [r for r in logs if r["event"] == "settings changed"] == []


def test_path_list_is_capped() -> None:
    from amane.config.audit import log_settings_change

    old = {f"k{i}": 0 for i in range(MAX_PATHS + 5)}
    new = {f"k{i}": 1 for i in range(MAX_PATHS + 5)}
    with capture_logs() as logs:
        log_settings_change(old, new)
    (line,) = logs
    assert len(line["paths"]) == MAX_PATHS and line["truncated"] is True and line["count"] == MAX_PATHS + 5


def test_debug_modules_switch_loggers_and_restore() -> None:
    name = "amane.aggregate.engine"
    target = logging.getLogger(name)
    try:
        apply_debug_modules([name])
        assert target.level == logging.DEBUG
        apply_debug_modules([])
        assert target.level == logging.NOTSET
    finally:
        apply_debug_modules([])


def test_debug_modules_names_are_validated(tmp_path: Path) -> None:
    import pytest
    from pydantic import ValidationError

    config = _config(tmp_path)
    config.update({"logging": {"debug_modules": [" amane.net.http ", "amane.net.http", ""]}})
    assert config.hot.logging.debug_modules == ["amane.net.http"]
    for bad in ("httpx", "amane..x", "amane.x y", "../x"):
        with pytest.raises((ValidationError, ValueError)):
            config.update({"logging": {"debug_modules": [bad]}})

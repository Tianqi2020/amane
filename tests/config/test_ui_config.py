"""(fork) ``ui`` 设置: 隐藏哪些上游功能的入口. 默认空 (全部显示), 未知值被拒, 旧文件照常读取."""

import tomllib
from pathlib import Path

import pytest
from pydantic import ValidationError

from amane.config.manager import ColdSettings, ConfigManager, HotSettings, UiConfig, UiFeature


def test_default_is_empty_and_old_files_without_ui_load() -> None:
    assert UiConfig().hidden_features == []
    assert HotSettings.load_lenient({"sources": {"auto_purge": True}}).ui.hidden_features == []


def test_trailers_start_muted_unless_turned_off() -> None:
    assert UiConfig().trailer_muted is True
    # 升级前的配置文件没有这一项, 也按默认静音
    assert HotSettings.load_lenient({"ui": {"hidden_features": ["manual"]}}).ui.trailer_muted is True
    assert HotSettings.load_lenient({"ui": {"trailer_muted": False}}).ui.trailer_muted is False


def test_features_are_the_documented_set() -> None:
    assert {f.value for f in UiFeature} == {"agent", "feeds", "saved_queries", "manual", "comments", "playback"}


def test_unknown_value_is_rejected() -> None:
    with pytest.raises(ValidationError):
        UiConfig(hidden_features=["plugins"])  # type: ignore[list-item]


def test_duplicates_are_collapsed_keeping_order() -> None:
    cfg = UiConfig(hidden_features=["manual", "agent", "manual"])  # type: ignore[list-item]
    assert cfg.hidden_features == [UiFeature.MANUAL, UiFeature.AGENT]


def test_unknown_value_in_file_is_dropped_on_load() -> None:
    """配置文件里有本版不认识的取值 (如降级后): 剔除该项, 其余保留, 不让应用起不来."""
    hot = HotSettings.load_lenient({"ui": {"hidden_features": ["manual", "from_the_future"]}})
    assert hot.ui.hidden_features == [UiFeature.MANUAL]


def test_patch_round_trip_through_config_file(tmp_path: Path) -> None:
    cold = ColdSettings(data_dir=tmp_path)
    cold.config_path.parent.mkdir(parents=True, exist_ok=True)
    config = ConfigManager.with_cold(cold)
    assert config.hot.ui.hidden_features == []
    config.update({"ui": {"hidden_features": ["agent", "playback"]}})
    with open(cold.config_path, "rb") as f:
        assert tomllib.load(f)["ui"]["hidden_features"] == ["agent", "playback"]
    reloaded = ConfigManager.with_cold(cold)
    assert reloaded.hot.ui.hidden_features == [UiFeature.AGENT, UiFeature.PLAYBACK]
    with pytest.raises(ValidationError):
        config.update({"ui": {"hidden_features": ["bogus"]}})

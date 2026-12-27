"""(fork) 转码的画质档位: 缺省值、旧键、校验、删改后保存再读回."""

from __future__ import annotations

import tomllib
from typing import TYPE_CHECKING, Any

import pytest
from pydantic import ValidationError

from amane.config import ColdSettings, ConfigManager, HotSettings

if TYPE_CHECKING:
    from pathlib import Path


def _manager(tmp_path: Path) -> ConfigManager:
    return ConfigManager(cold=ColdSettings(data_dir=tmp_path), hot=HotSettings())


def _reload(config: ConfigManager) -> HotSettings:
    with open(config.cold.config_path, "rb") as f:
        return HotSettings.load_lenient(tomllib.load(f))


def test_defaults() -> None:
    config = HotSettings().transcode
    assert (config.profile, list(config.profiles)) == ("小", ["小", "大"])
    chosen = config.chosen
    assert (chosen.max_loss, chosen.max_loss_worst, chosen.good_enough, chosen.beat_library) == (2, 5, 91, True)


@pytest.mark.parametrize("load", [HotSettings.model_validate, HotSettings.load_lenient])
def test_saved_settings_with_the_removed_keys_still_load(load: Any) -> None:
    config = load({"transcode": {"max_loss": 2, "max_loss_worst": 4, "good_enough": 95, "min_saving_percent": 30}})
    assert config.transcode.remind_size_percent == 80 and config.transcode.chosen.good_enough == 91
    assert not hasattr(config.transcode, "min_saving_percent")


@pytest.mark.parametrize(
    ("patch", "where", "says"),
    [
        ({"profiles": {}}, ("profiles",), "至少要有一个"),
        ({"profiles": {"  ": {}, "小": {}}}, ("profiles",), "名字不能是空的"),
        ({"profile": "中"}, ("profile",), "没有叫「中」的画质档位"),
        ({"profiles": {"大": {}}}, ("profile",), "没有叫「小」的画质档位"),
        ({"profiles": {"小": {"max_loss": 5, "max_loss_worst": 3}}}, ("profiles", "小"), "不能比平均的少"),
    ],
)
def test_refused(patch: dict[str, Any], where: tuple[str, ...], says: str) -> None:
    with pytest.raises(ValidationError) as caught:
        HotSettings.model_validate({"transcode": patch})
    [error] = caught.value.errors()
    assert error["loc"] == ("transcode", *where) and says in error["msg"]


def test_add_rename_and_remove_survive_a_reload(tmp_path: Path) -> None:
    config = _manager(tmp_path)
    config.update({"transcode": {"profiles": {"中": {"good_enough": 93}}, "profile": "中"}})
    assert list(_reload(config).transcode.profiles) == ["小", "大", "中"]
    # 改名 = 旧名给 None, 新名带整条内容
    config.update({"transcode": {"profiles": {"中": None, "适中": {"good_enough": 93}}, "profile": "适中"}})
    config.update({"transcode": {"profiles": {"大": None}}})
    saved = _reload(config).transcode
    assert (saved.profile, list(saved.profiles), saved.chosen.good_enough) == ("适中", ["小", "适中"], 93)


@pytest.mark.parametrize(
    ("section", "used"),
    [
        ({"profile": "中"}, "小"),
        ({"profiles": {"甲": {}, "乙": {}}}, "甲"),
        ({"profile": "中", "profiles": {"乙": {}}}, "乙"),
    ],
)
def test_a_saved_file_naming_a_missing_profile_still_loads(section: dict[str, Any], used: str) -> None:
    assert HotSettings.load_lenient({"transcode": section}).transcode.profile == used
    with pytest.raises(ValidationError):
        HotSettings.model_validate({"transcode": section})


@pytest.mark.parametrize("patch", [{"profiles": {"小": None}}, {"profiles": {"小": None, "大": None}}])
def test_the_profile_in_use_cannot_be_removed_alone(tmp_path: Path, patch: dict[str, Any]) -> None:
    config = _manager(tmp_path)
    with pytest.raises(ValidationError):
        config.update({"transcode": patch})
    assert list(config.hot.transcode.profiles) == ["小", "大"]

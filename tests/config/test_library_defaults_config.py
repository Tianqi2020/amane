"""HotSettings.library_defaults: 默认全为 None, 经 PATCH 存取并在重启后保留."""

import os
import tomllib
from pathlib import Path
from unittest.mock import patch

import pytest

from amane.config import ColdSettings, ConfigManager, HotSettings
from amane.config.manager import LibraryDefaultsConfig

FIELDS = list(LibraryDefaultsConfig.model_fields)


def _manager(tmp_path: Path) -> ConfigManager:
    with patch.dict(os.environ, {"AMANE_DATA_DIR": str(tmp_path)}, clear=False):
        return ConfigManager.with_cold(ColdSettings())


def test_defaults_are_all_none() -> None:
    defaults = HotSettings().library_defaults
    assert FIELDS == [
        "video_template",
        "thumb_template",
        "poster_template",
        "fanart_template",
        "extrafanart_template",
        "extrafanart_name_template",
        "nfo_template",
        "trailer_template",
        "subtitle_template",
    ]
    assert all(getattr(defaults, name) is None for name in FIELDS)


def test_persist_and_reload(tmp_path: Path) -> None:
    mgr = _manager(tmp_path)
    mgr.update({"library_defaults": {"video_template": "{number}/{number}.{ext}", "nfo_template": "x.nfo"}})

    saved = tomllib.loads((tmp_path / "config.toml").read_text(encoding="utf-8"))["library_defaults"]
    assert saved == {"video_template": "{number}/{number}.{ext}", "nfo_template": "x.nfo"}

    reloaded = _manager(tmp_path).hot.library_defaults
    assert reloaded.video_template == "{number}/{number}.{ext}"
    assert reloaded.nfo_template == "x.nfo"
    assert reloaded.thumb_template is None


def test_patch_null_clears_one_field_only(tmp_path: Path) -> None:
    mgr = _manager(tmp_path)
    mgr.update({"library_defaults": {"video_template": "a", "nfo_template": "b"}})
    mgr.update({"library_defaults": {"nfo_template": None}})

    reloaded = _manager(tmp_path).hot.library_defaults
    assert reloaded.video_template == "a"
    assert reloaded.nfo_template is None


@pytest.mark.parametrize("bad", [{"video_template": 1}, {"thumb_template": ["a"]}])
def test_invalid_payload_rejected(tmp_path: Path, bad: dict) -> None:
    mgr = _manager(tmp_path)
    with pytest.raises(ValueError, match="validation error"):
        mgr.update({"library_defaults": bad})


def test_legacy_default_subtitle_template_is_replaced(tmp_path: Path) -> None:
    """加载时只替换恰为旧默认的字幕模板; 自定义值与其它字段不动."""
    old = "{link_dir}/{raw_srt_name}.{ext}"
    new = "{link_dir}/{video_name}{srt_suffix}.{ext}"
    assert LibraryDefaultsConfig.model_validate({"subtitle_template": old}).subtitle_template == new
    custom = "{link_dir}/{raw_srt_name}.x.{ext}"
    assert LibraryDefaultsConfig.model_validate({"subtitle_template": custom}).subtitle_template == custom
    assert LibraryDefaultsConfig.model_validate({"nfo_template": old}).nfo_template == old
    assert LibraryDefaultsConfig.model_validate({}).subtitle_template is None

    (tmp_path / "config.toml").write_text(f'[library_defaults]\nsubtitle_template = "{old}"\n', encoding="utf-8")
    assert _manager(tmp_path).hot.library_defaults.subtitle_template == new

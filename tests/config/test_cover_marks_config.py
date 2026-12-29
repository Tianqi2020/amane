"""(fork) ``ui.cover_marks``: 封面标记只存改过的项; 非法取值被拒并说明是哪一项, 旧文件与别的版本写的文件照常读取."""

import tomllib
from pathlib import Path
from typing import Any

import pytest
from pydantic import ValidationError

from amane.config.cover_marks import CoverMarkPosition
from amane.config.manager import ColdSettings, ConfigManager, HotSettings, UiConfig


def _manager(tmp_path: Path) -> ConfigManager:
    cold = ColdSettings(data_dir=tmp_path)
    cold.config_path.parent.mkdir(parents=True, exist_ok=True)
    return ConfigManager.with_cold(cold)


def test_only_changed_items_are_written_and_removed_items_go_back_to_default(tmp_path: Path) -> None:
    config = _manager(tmp_path)
    assert config.hot.ui.cover_marks == []
    marks: list[dict[str, Any]] = [
        {"id": "movie.censored", "visible": False},
        {
            "id": "actor.age",
            "position": "top_left",
            "order": 12.5,
            "size": 20,
            "text_color": "#FFD43B",
            "slot": "gender",
        },
    ]
    config.update({"ui": {"cover_marks": marks}})
    with open(config.cold.config_path, "rb") as f:
        assert tomllib.load(f)["ui"]["cover_marks"] == [marks[0], {**marks[1], "text_color": "#ffd43b"}]
    # 还原一个 = 提交时不再带它; 列表整体替换, 不会把旧的并回来
    config.update({"ui": {"cover_marks": marks[1:]}})
    reloaded = ConfigManager.with_cold(config.cold).hot.ui.cover_marks
    assert [mark.id for mark in reloaded] == ["actor.age"]
    assert reloaded[0].position is CoverMarkPosition.TOP_LEFT
    # 全部还原后文件里不留这一项, 同段别的设置不受影响
    config.update({"ui": {"trailer_muted": False}})
    config.update({"ui": {"cover_marks": []}})
    with open(config.cold.config_path, "rb") as f:
        assert tomllib.load(f)["ui"] == {"trailer_muted": False}


@pytest.mark.parametrize(
    ("mark", "field"),
    [
        ({"id": "censored"}, "id"),
        ({"id": "movie.有码"}, "id"),
        ({"id": "movie.censored", "size": 7}, "size"),
        ({"id": "movie.censored", "size": 29}, "size"),
        ({"id": "movie.censored", "opacity": 101}, "opacity"),
        ({"id": "movie.censored", "order": float("nan")}, "order"),
        ({"id": "movie.censored", "text_color": "red"}, "text_color"),
        ({"id": "movie.censored", "background": "#fff;}body{display:none"}, "background"),
        ({"id": "movie.censored", "position": "middle"}, "position"),
        ({"id": "movie.censored", "font": "Comic Sans"}, "font"),
        ({"id": "movie.censored", "url": "x"}, "url"),
        ({"id": "movie.censored", "slot": "Row 1"}, "slot"),
    ],
)
def test_invalid_values_are_rejected_naming_the_field(tmp_path: Path, mark: dict[str, Any], field: str) -> None:
    config = _manager(tmp_path)
    with pytest.raises(ValidationError) as caught:
        config.update({"ui": {"cover_marks": [mark]}})
    assert [error["loc"][-1] for error in caught.value.errors()] == [field]
    assert config.hot.ui.cover_marks == []


def test_repeated_mark_keeps_the_last_value() -> None:
    ui = UiConfig.model_validate(
        {
            "cover_marks": [
                {"id": "movie.vr", "size": 10},
                {"id": "movie.score", "size": 9},
                {"id": "movie.vr", "size": 20},
            ]
        }
    )
    assert [(mark.id, mark.size) for mark in ui.cover_marks] == [("movie.vr", 20), ("movie.score", 9)]


def test_marks_unknown_to_this_version_survive_and_bad_ones_do_not_block_startup() -> None:
    hot = HotSettings.load_lenient(
        {
            "ui": {
                "trailer_muted": False,
                "cover_marks": [
                    {"id": "movie.from_the_future", "size": 14},
                    {"id": "movie.vr", "font": "from_the_future", "size": 16},
                    {"id": "写错了", "size": 16},
                    {"id": "movie.score", "size": 99, "text_color": "red", "bold": False},
                ],
            }
        }
    )
    assert hot.ui.trailer_muted is False
    assert [mark.model_dump(exclude_none=True) for mark in hot.ui.cover_marks] == [
        {"id": "movie.from_the_future", "size": 14},
        {"id": "movie.vr", "size": 16},
        {"id": "movie.score", "bold": False},
    ]

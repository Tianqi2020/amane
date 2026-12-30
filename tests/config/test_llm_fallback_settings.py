"""(fork) 大模型备用型号与按任务覆盖的设置字段: 默认值、校验、旧配置读取、落盘与部分更新."""

import tomllib
from pathlib import Path

import pytest
from pydantic import ValidationError

from amane.config import ColdSettings, ConfigManager, HotSettings
from amane.config.manager import LlmTask, NfoLlmProvider, TaskModel
from amane.observability.provenance import snapshots

_OLD_CONFIG = """
[llm]
model = "sakura"

[nfo_import]
provider = "claude_cli"
model = "claude-opus-5-5"
"""


def _manager(tmp_path: Path, text: str | None = None) -> ConfigManager:
    cold = ColdSettings(data_dir=tmp_path / "data")
    if text is not None:
        cold.config_path.parent.mkdir(parents=True, exist_ok=True)
        cold.config_path.write_text(text, encoding="utf-8")
    return ConfigManager.with_cold(cold)


def _saved(manager: ConfigManager) -> dict:
    return tomllib.loads(manager.cold.config_path.read_text(encoding="utf-8"))


def test_defaults() -> None:
    hot = HotSettings()
    assert hot.llm.fallback_model == "auto"
    assert hot.nfo_import.fallback_model == "auto"
    assert hot.nfo_import.fallback_skip_minutes == 30
    assert hot.nfo_import.task_models == {}
    assert TaskModel() == TaskModel(provider=None, model="", fallback_model=None)


def test_old_config_keeps_saved_models(tmp_path: Path) -> None:
    manager = _manager(tmp_path, _OLD_CONFIG)

    hot = manager.hot
    assert hot.nfo_import.model == "claude-opus-5-5"
    assert hot.nfo_import.provider is NfoLlmProvider.CLAUDE_CLI
    assert hot.llm.model == "sakura"
    assert (hot.llm.fallback_model, hot.nfo_import.fallback_model) == ("auto", "auto")
    assert hot.nfo_import.task_models == {}

    manager.update({"nfo_import": {"fallback_skip_minutes": 0}})
    saved = _saved(manager)["nfo_import"]
    assert saved["model"] == "claude-opus-5-5"
    assert "fallback_model" not in saved


@pytest.mark.parametrize(
    ("raw", "stored"),
    [(" AUTO ", "auto"), ("", ""), ("  ", ""), (" claude-opus-5-5 ", "claude-opus-5-5")],
)
def test_fallback_model_is_normalized(raw: str, stored: str) -> None:
    hot = HotSettings.model_validate(
        {
            "llm": {"fallback_model": raw},
            "nfo_import": {"fallback_model": raw, "task_models": {"genre": {"fallback_model": raw}}},
        }
    )
    assert hot.llm.fallback_model == stored
    assert hot.nfo_import.fallback_model == stored
    assert hot.nfo_import.task_models[LlmTask.GENRE].fallback_model == stored


def test_same_as_primary_is_accepted() -> None:
    """备用写得和主用一样: 照常保存, 运行时不换."""
    section = {"model": "claude-opus-5-6", "fallback_model": "claude-opus-5-6"}
    assert HotSettings.model_validate({"nfo_import": section}).nfo_import.fallback_model == "claude-opus-5-6"


@pytest.mark.parametrize(
    "section",
    [
        {"fallback_skip_minutes": -1},
        {"fallback_skip_minutes": 1441},
        {"task_models": {"agent": {}}},
        {"task_models": {"genre": {"api_key": "x"}}},
        {"task_models": {"genre": {"provider": "grok"}}},
    ],
)
def test_invalid_values_are_rejected(section: dict) -> None:
    with pytest.raises(ValidationError):
        HotSettings.model_validate({"nfo_import": section})


def test_unknown_task_on_disk_is_dropped(tmp_path: Path) -> None:
    text = '[nfo_import.task_models.nope]\nmodel = "a"\n[nfo_import.task_models.genre]\nmodel = "b"\nextra = 1\n'
    models = _manager(tmp_path, text).hot.nfo_import.task_models
    assert list(models) == [LlmTask.GENRE]
    assert models[LlmTask.GENRE].model == "b"


def test_task_models_patch_and_round_trip(tmp_path: Path) -> None:
    manager = _manager(tmp_path)
    manager.update(
        {
            "nfo_import": {
                "task_models": {
                    "genre": {"provider": "claude_cli", "model": "claude-sonnet-latest"},
                    "unmask": {"fallback_model": ""},
                }
            }
        }
    )
    manager.update({"nfo_import": {"task_models": {"genre": {"fallback_model": "claude-sonnet-previous"}}}})

    reloaded = ConfigManager.with_cold(manager.cold).hot.nfo_import.task_models
    assert reloaded[LlmTask.GENRE] == TaskModel(
        provider=NfoLlmProvider.CLAUDE_CLI, model="claude-sonnet-latest", fallback_model="claude-sonnet-previous"
    )
    assert reloaded[LlmTask.UNMASK] == TaskModel(fallback_model="")  # 空串 (不用备用) 与缺省 (跟随) 分得开

    manager.update({"nfo_import": {"task_models": {"genre": {"provider": None}, "unmask": None}}})
    reloaded = ConfigManager.with_cold(manager.cold).hot.nfo_import.task_models
    assert list(reloaded) == [LlmTask.GENRE]
    assert reloaded[LlmTask.GENRE].provider is None
    assert reloaded[LlmTask.GENRE].model == "claude-sonnet-latest"


def test_no_fallback_survives_reload(tmp_path: Path) -> None:
    manager = _manager(tmp_path)
    manager.update({"llm": {"fallback_model": ""}, "nfo_import": {"fallback_model": ""}})
    hot = ConfigManager.with_cold(manager.cold).hot
    assert (hot.llm.fallback_model, hot.nfo_import.fallback_model) == ("", "")


def test_fallback_settings_do_not_change_provenance() -> None:
    changed = HotSettings.model_validate(
        {
            "llm": {"fallback_model": ""},
            "nfo_import": {
                "fallback_model": "",
                "fallback_skip_minutes": 5,
                "task_models": {"genre": {"model": "x"}},
            },
        }
    )
    before = {stage: snap.fingerprint for stage, snap in snapshots(HotSettings()).items()}
    assert {stage: snap.fingerprint for stage, snap in snapshots(changed).items()} == before

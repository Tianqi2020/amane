"""已落盘的兜底路由并入新增的默认站, 用户删过的站不加回 (``scraping.rescue_routes_seen``)."""

from __future__ import annotations

import tomllib
from pathlib import Path

import pytest

from amane.config import manager as config_manager
from amane.config.manager import ColdSettings, ConfigManager, HotSettings
from amane.enums import SiteName
from amane.parsing import ContentType

_CENSORED = "censored"


def _censored(hot: HotSettings) -> list[str]:
    return [str(s) for s in hot.scraping.rescue_routes[ContentType.CENSORED]]


def _legacy_file_routes() -> list[str]:
    """MGS 兜底站加入之前落盘的有码兜底路由 (用户把 minnano_film 挪到了末尾)."""
    return [str(s) for s in config_manager._LEGACY_SEEN_RESCUE_ROUTES[ContentType.CENSORED]]


def test_legacy_saved_routes_get_the_new_default_site_after_its_predecessor() -> None:
    saved = _legacy_file_routes()
    hot = HotSettings.load_lenient({"scraping": {"rescue_routes": {_CENSORED: saved}}})
    routes = _censored(hot)
    assert routes[routes.index("wayback_official") + 1] == "wayback_mgstage"
    assert [s for s in routes if s not in ("wayback_mgstage", "javten", "avwikidb")] == saved
    assert routes[routes.index("jptt") + 1] == "javten"  # (fork) 旧文件没见过的新站照样并入
    assert routes[-1] == "avwikidb"


def test_legacy_routes_the_user_trimmed_keep_their_order_and_omissions() -> None:
    saved = ["wayback_dmm", "avbase", "avwiki"]
    hot = HotSettings.load_lenient({"scraping": {"rescue_routes": {_CENSORED: saved}}})
    routes = _censored(hot)
    # 前一个默认站 (wayback_official) 不在路由里: 接在它之前最近的 wayback_dmm 后面
    assert routes == ["wayback_dmm", "wayback_mgstage", "avbase", "avwiki", "javten", "avwikidb"]


def test_a_site_the_user_removed_is_not_added_back() -> None:
    routes = _legacy_file_routes()
    seen = [str(s) for s in config_manager._DEFAULT_RESCUE_ROUTES[ContentType.CENSORED]]
    hot = HotSettings.load_lenient(
        {"scraping": {"rescue_routes": {_CENSORED: routes}, "rescue_routes_seen": {_CENSORED: seen}}}
    )
    assert "wayback_mgstage" not in _censored(hot)


def test_default_routes_stay_unrecorded_when_not_saved() -> None:
    hot = HotSettings()
    assert "rescue_routes" not in hot.model_dump(mode="json", exclude_defaults=True).get("scraping", {})
    assert "wayback_mgstage" in _censored(hot)


def test_removal_survives_save_reload_and_a_later_new_default(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    cold = ColdSettings(data_dir=tmp_path)
    manager = ConfigManager.with_cold(cold)
    defaults = [str(s) for s in config_manager._DEFAULT_RESCUE_ROUTES[ContentType.CENSORED]]
    trimmed = [s for s in defaults if s != "avwiki"]
    manager.update({"scraping": {"rescue_routes": {_CENSORED: trimmed}}})

    on_disk = tomllib.loads(cold.config_path.read_text(encoding="utf-8"))["scraping"]
    assert on_disk["rescue_routes"][_CENSORED] == trimmed
    assert on_disk["rescue_routes_seen"][_CENSORED] == defaults  # 等于当时的默认也要落盘

    # 之后代码又新增一个默认站 (接在默认链末尾): 并入; 用户删掉的 avwiki 不回来
    extended = {**config_manager._DEFAULT_RESCUE_ROUTES}
    extended[ContentType.CENSORED] = [*extended[ContentType.CENSORED], SiteName.JAVBUS]
    monkeypatch.setattr(config_manager, "_DEFAULT_RESCUE_ROUTES", extended)
    reloaded = ConfigManager.with_cold(cold).hot
    assert _censored(reloaded) == [*trimmed, "javbus"]

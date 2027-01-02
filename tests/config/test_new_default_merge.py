"""已落盘的列表并入此后新增的默认项, 用户删过的不加回; 生日档次表读取时与默认表合并 (审核修补 PR 308)."""

from __future__ import annotations

import tomllib
from pathlib import Path

import pytest

from amane.config import manager as config_manager
from amane.config.manager import ColdSettings, ConfigManager, HotSettings
from amane.enums import SiteName, TaskType
from amane.parsing import ContentType


def test_old_saved_profile_sites_get_new_default_sites_once() -> None:
    hot = HotSettings.load_lenient({"actor_scraping": {"profile_sites": ["minnano", "javdb"]}})
    sites = [str(s) for s in hot.actor_scraping.profile_sites]
    assert "av_league" in sites and "wikidata" in sites and "xslist" in sites and sites[:1] == ["minnano"]
    # 已见过的默认站用户删掉后不再加回
    seen = [str(s) for s in hot.actor_scraping.profile_sites_seen]
    again = HotSettings.load_lenient(
        {"actor_scraping": {"profile_sites": ["minnano", "javdb"], "profile_sites_seen": seen}}
    )
    assert [str(s) for s in again.actor_scraping.profile_sites] == ["minnano", "javdb"]


@pytest.mark.parametrize(
    ("content_type", "merged"),
    [(ContentType.CENSORED, ["dmm", "javdb", "sod_select"]), (ContentType.AMATEUR, ["dmm", "r18dev", "javdb"])],
)
def test_old_saved_content_routes_get_new_sites_but_removal_sticks(
    content_type: ContentType, merged: list[str]
) -> None:
    saved = {str(content_type): ["dmm", "javdb"]}
    hot = HotSettings.load_lenient({"scraping": {"content_routes": saved}})
    assert [str(s) for s in hot.scraping.content_routes[content_type]] == merged
    seen = hot.scraping.content_routes_seen
    again = HotSettings.load_lenient({"scraping": {"content_routes": saved, "content_routes_seen": seen}})
    assert [str(s) for s in again.scraping.content_routes[content_type]] == ["dmm", "javdb"]


def test_old_saved_llm_auto_merge_kinds_get_director_and_series_once() -> None:
    hot = HotSettings.load_lenient({"facet_dedup": {"llm_auto_merge_kinds": ["studio", "publisher", "actor"]}})
    assert hot.facet_dedup.llm_auto_merge_kinds == ["studio", "publisher", "actor", "director", "series"]
    again = HotSettings.load_lenient(
        {
            "facet_dedup": {
                "llm_auto_merge_kinds": ["studio", "publisher", "actor"],
                "llm_auto_merge_kinds_seen": hot.facet_dedup.llm_auto_merge_kinds_seen,
            }
        }
    )
    assert again.facet_dedup.llm_auto_merge_kinds == ["studio", "publisher", "actor"]


def test_removal_survives_save_and_reload(tmp_path: Path) -> None:
    cold = ColdSettings(data_dir=tmp_path)
    manager = ConfigManager.with_cold(cold)
    kinds = ["studio", "publisher", "actor"]
    manager.update({"facet_dedup": {"llm_auto_merge_kinds": kinds}})
    on_disk = tomllib.loads(cold.config_path.read_text(encoding="utf-8"))["facet_dedup"]
    assert on_disk["llm_auto_merge_kinds"] == kinds and "director" in on_disk["llm_auto_merge_kinds_seen"]
    assert ConfigManager.with_cold(cold).hot.facet_dedup.llm_auto_merge_kinds == kinds


def test_removed_compilation_groups_stay_removed_after_reload(tmp_path: Path) -> None:
    cold = ColdSettings(data_dir=tmp_path)
    manager = ConfigManager.with_cold(cold)
    groups = [g.model_dump(mode="json") for g in manager.hot.cloud115.archive_groups]
    assert [g["folder"] for g in groups[:4]] == ["待弃置/系列", "待弃置/单集", "总集编/系列", "总集编/单集"]
    manager.update({"cloud115": {"archive_groups": groups[4:]}})
    assert ConfigManager.with_cold(cold).hot.cloud115.archive_groups == manager.hot.cloud115.archive_groups
    assert len(manager.hot.cloud115.archive_groups) == len(groups) - 4


def test_birthday_tiers_merge_with_defaults_and_ignore_unknown_keys() -> None:
    hot = HotSettings.load_lenient(
        {"actor_scraping": {"birthday_source_tiers": {"minnano": "official", "nope": "low"}}}
    )
    tiers = hot.actor_scraping.birthday_source_tiers
    assert tiers["minnano"] == "official" and tiers["avbase"] == "low"  # 保存的覆盖默认, 其余取默认
    assert "nope" not in tiers
    assert set(config_manager.DEFAULT_BIRTHDAY_TIERS) <= {str(s) for s in SiteName}


def test_category_keys_and_studio_sites_in_saved_tiers_do_not_warn_and_unknown_warns_once() -> None:
    import structlog.testing

    config_manager._WARNED_TIER_SITES.clear()
    saved = {"official": "official", "wayback_official": "official", "mgstage": "official", "minnano": "high"}
    with structlog.testing.capture_logs() as logs:
        for _ in range(3):
            hot = HotSettings.load_lenient({"actor_scraping": {"birthday_source_tiers": saved}})
    assert [e for e in logs if "birthday_source_tiers" in e["event"]] == []
    assert hot.actor_scraping.birthday_source_tiers["official"] == "official"
    with structlog.testing.capture_logs() as logs:
        for _ in range(3):
            HotSettings.load_lenient({"actor_scraping": {"birthday_source_tiers": {"nope": "low"}}})
    assert len([e for e in logs if "birthday_source_tiers" in e["event"]]) == 1
    with structlog.testing.capture_logs() as logs:
        HotSettings.load_lenient({"actor_scraping": {"birthday_source_tiers": {"nope": "low", "nope2": "low"}}})
    assert [e["site"] for e in logs if "birthday_source_tiers" in e["event"]] == ["nope2"]


def test_xslist_defaults_to_solver_backend_and_old_entries_get_it() -> None:  # (fork)
    assert [str(b) for b in HotSettings().scraping.site_config["xslist"].browser_backend] == ["solver"]
    old = HotSettings.load_lenient({"scraping": {"site_config": {"xslist": {"rate_limit": 1.0}}}})
    entry = old.scraping.site_config["xslist"]
    assert [str(b) for b in entry.browser_backend] == ["solver"] and entry.rate_limit == 1.0


def test_new_install_holds_organize_and_searches_forum_at_local_4am(tmp_path: Path) -> None:
    """D-01 / Q583 ④: 只对新装; 已有的配置文件照旧."""
    cold = ColdSettings(data_dir=tmp_path / "new", log_dir=tmp_path / "logs")
    for hot in (ConfigManager.with_cold(cold).hot, ConfigManager.with_cold(cold).hot):  # 首次写入与之后读回一致
        assert hot.worker.held_types == [TaskType.ORGANIZE]
        assert (hot.forum.cron, hot.forum.cron_local) == ("0 4 * * *", True)


@pytest.mark.parametrize(
    ("stored", "held"),
    [
        pytest.param("", [], id="default-omitted"),
        pytest.param('[worker]\nheld_types = ["scrape"]\n', [TaskType.SCRAPE], id="stored-list"),
        pytest.param("[worker]\nheld_types = []\n", [], id="released"),
    ],
)
def test_existing_config_keeps_its_own_values(tmp_path: Path, stored: str, held: list[TaskType]) -> None:
    cold = ColdSettings(data_dir=tmp_path / "old", log_dir=tmp_path / "logs")
    cold.config_path.parent.mkdir(parents=True)
    cold.config_path.write_text(stored, encoding="utf-8")
    hot = ConfigManager.with_cold(cold).hot
    assert hot.worker.held_types == held
    assert (hot.forum.cron, hot.forum.cron_local) == ("10 16 * * *", False)

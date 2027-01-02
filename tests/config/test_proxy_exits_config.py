"""代理池的设置: 站点默认与补缺、明写空列表读回、账号站拒绝按出口限速、出口名格式、地址遮蔽与换地址确认. 地址全是假的."""

from __future__ import annotations

import tomllib
from typing import Any

import pytest
from pydantic import ValidationError

from amane.config import ColdSettings, ConfigManager, HotSettings
from amane.config.manager import SiteConfig
from amane.config.secrets import (
    SECRET_PLACEHOLDER,
    SecretConfigError,
    check_cross_bindings,
    redact_secrets,
    restore_secrets,
)

POOL_URL = "http://FAKE-USER:FAKE-POOL-PW-1@jp1.pool.test:1001"
WAYBACK = ("wayback_dmm", "wayback_official")


def _hot(patch: dict[str, Any]) -> HotSettings:
    return HotSettings.model_validate(patch)


def _roundtrip(tmp_path: Any, patch: dict[str, Any], confirm_clear: tuple[str, ...] = ()) -> HotSettings:
    config = ConfigManager(cold=ColdSettings(data_dir=tmp_path), hot=HotSettings())
    config.update(patch, confirm_clear=confirm_clear)
    with open(config.cold.config_path, "rb") as f:
        return HotSettings.load_lenient(tomllib.load(f))


class TestDefaults:
    @pytest.mark.parametrize("site", WAYBACK)
    def test_wayback_defaults_to_the_pool_with_per_exit_scope(self, site: str) -> None:
        cfg = HotSettings().scraping.site_config[site]
        assert (cfg.proxy_exits, cfg.rate_limit_scope, cfg.rate_limit, cfg.use_proxy) == (
            ["direct", "@pool"],
            "exit",
            0.25,
            False,
        )

    def test_other_sites_have_no_pool_by_default(self) -> None:
        cfg = HotSettings().scraping.site_config["dmm"]
        assert (cfg.proxy_exits, cfg.rate_limit_scope, cfg.sticky_exit, cfg.exit_region) == ([], "exit", True, "any")

    @pytest.mark.parametrize("site", WAYBACK)
    def test_existing_entry_missing_the_new_keys_is_filled_but_use_proxy_is_not_flipped(self, site: str) -> None:
        """已有条目缺的 proxy_exits / rate_limit_scope / 限速按站点默认补; 缺的 use_proxy 仍是类默认 (True), 不被带成 False."""
        cfg = _hot({"scraping": {"site_config": {site: {"jitter_seconds": 3}}}}).scraping.site_config[site]
        assert cfg.proxy_exits == ["direct", "@pool"] and cfg.rate_limit_scope == "exit"
        assert cfg.use_proxy is True and cfg.rate_limit == 0.25 and cfg.jitter_seconds == 3

    @pytest.mark.parametrize("site", WAYBACK)
    def test_explicit_empty_list_and_site_scope_survive_save_and_reload(self, tmp_path: Any, site: str) -> None:
        patch = {"scraping": {"site_config": {site: {"proxy_exits": [], "rate_limit_scope": "site"}}}}
        cfg = _roundtrip(tmp_path, patch, (f"scraping.site_config.{site}.proxy_exits",)).scraping.site_config[site]
        assert cfg.proxy_exits == [] and cfg.rate_limit_scope == "site"

    @pytest.mark.parametrize("site", WAYBACK)
    def test_default_values_are_not_written_but_changes_are(self, tmp_path: Any, site: str) -> None:
        config = ConfigManager(cold=ColdSettings(data_dir=tmp_path), hot=HotSettings())
        config.update({"scraping": {"site_config": {site: {"cookie": {"sid": "FAKE"}}}}})
        with open(config.cold.config_path, "rb") as f:
            entry = tomllib.load(f)["scraping"]["site_config"][site]
        assert "proxy_exits" not in entry and "rate_limit_scope" not in entry
        config.update({"scraping": {"site_config": {site: {"proxy_exits": ["jp1"]}}}})
        with open(config.cold.config_path, "rb") as f:
            assert tomllib.load(f)["scraping"]["site_config"][site]["proxy_exits"] == ["jp1"]

    def test_untouched_settings_still_write_nothing(self, tmp_path: Any) -> None:
        config = ConfigManager(cold=ColdSettings(data_dir=tmp_path), hot=HotSettings())
        config.update({"llm": {"system_prompt": "   "}})
        with open(config.cold.config_path, "rb") as f:
            assert tomllib.load(f) == {}


class TestValidation:
    @pytest.mark.parametrize("site", ["javdb", "javlibrary"])
    def test_account_sites_reject_per_exit_scope(self, site: str) -> None:
        with pytest.raises(ValidationError, match="整站"):
            _hot({"scraping": {"site_config": {site: {"rate_limit_scope": "exit"}}}})
        assert (
            _hot({"scraping": {"site_config": {site: {"proxy_exits": ["a"]}}}})
            .scraping.site_config[site]
            .rate_limit_scope
            == "site"
        )

    @pytest.mark.parametrize("name", ["a", "jp-1", "jp_2", "9x", "a" * 32])
    def test_valid_exit_names(self, name: str) -> None:
        assert name in _hot({"network": {"proxy_exits": {name: {"url": POOL_URL}}}}).network.proxy_exits

    @pytest.mark.parametrize("name", ["", "A", "jp 1", "-a", "_a", "a.b", "日本", "a" * 33, "direct", "global"])
    def test_invalid_or_reserved_exit_names_are_rejected(self, name: str) -> None:
        with pytest.raises(ValidationError, match="出口名"):
            _hot({"network": {"proxy_exits": {name: {"url": POOL_URL}}}})

    @pytest.mark.parametrize("url", ["", "   ", "127.0.0.1:1082", "ftp://x.test:1"])
    def test_exit_url_needs_a_proxy_scheme(self, url: str) -> None:
        with pytest.raises(ValidationError):
            _hot({"network": {"proxy_exits": {"a": {"url": url}}}})

    @pytest.mark.parametrize(
        "field", [{"max_concurrency": 0}, {"max_concurrency": 65}, {"region": "mars"}, {"egress_group": "x" * 33}]
    )
    def test_exit_field_bounds(self, field: dict[str, Any]) -> None:
        with pytest.raises(ValidationError):
            _hot({"network": {"proxy_exits": {"a": {"url": POOL_URL, **field}}}})

    @pytest.mark.parametrize("field", [{"exit_region": "mars"}, {"rate_limit_scope": "both"}])
    def test_site_field_choices(self, field: dict[str, Any]) -> None:
        with pytest.raises(ValidationError):
            _hot({"scraping": {"site_config": {"wayback_dmm": field}}})


class TestSecrets:
    @staticmethod
    def _current() -> dict[str, Any]:
        hot = _hot(
            {
                "network": {"proxy_exits": {"jp1": {"url": POOL_URL, "region": "jp"}}},
                "scraping": {"site_config": {"javdb": {"cookie": {"sid": "FAKE-COOKIE-VALUE-7"}}}},
            }
        )
        return hot.model_dump(mode="json")

    def test_get_hides_the_url_credentials_and_placeholder_round_trips(self) -> None:
        current = self._current()
        out = redact_secrets(HotSettings, current)
        assert "FAKE-POOL-PW-1" not in repr(out)
        assert restore_secrets(HotSettings, out, current)["network"]["proxy_exits"]["jp1"]["url"] == POOL_URL

    def test_changing_an_exit_address_needs_rebind_confirmation_when_site_cookies_exist(self) -> None:
        current = self._current()
        moved = HotSettings.model_validate(current).model_dump(mode="json")
        moved["network"]["proxy_exits"]["jp1"]["url"] = "http://evil.pool.test:3128"
        with pytest.raises(SecretConfigError) as err:
            check_cross_bindings(HotSettings, moved, current, frozenset())
        assert err.value.path == ["network", "proxy_exits", "jp1", "url"]
        assert "FAKE-COOKIE-VALUE-7" not in str(err.value) and "FAKE-POOL-PW-1" not in str(err.value)
        check_cross_bindings(HotSettings, moved, current, frozenset({"/network.proxy_exits.jp1.url"}))

    def test_adding_a_new_exit_is_confirmed_like_any_new_address_when_site_cookies_exist(self) -> None:
        """新出口也是「站点凭据可能发往的新地址」: 与全局代理一致, 要确认; 没有任何站点凭据时不用."""
        current = self._current()
        added = HotSettings.model_validate(current).model_dump(mode="json")
        added["network"]["proxy_exits"]["jp2"] = {
            **added["network"]["proxy_exits"]["jp1"],
            "url": "http://new.pool.test:2",
        }
        with pytest.raises(SecretConfigError):
            check_cross_bindings(HotSettings, added, current, frozenset())
        check_cross_bindings(HotSettings, added, current, frozenset({"/network.proxy_exits.jp2.url"}))
        bare = HotSettings().model_dump(mode="json")
        bare_added = HotSettings.model_validate(bare).model_dump(mode="json")
        bare_added["network"]["proxy_exits"]["jp2"] = {
            **added["network"]["proxy_exits"]["jp1"],
            "url": "http://new.pool.test:2",
        }
        check_cross_bindings(HotSettings, bare_added, bare, frozenset())

    def test_masked_placeholder_is_not_a_valid_address(self) -> None:
        with pytest.raises(ValidationError):
            _hot({"network": {"proxy_exits": {"jp2": {"url": SECRET_PLACEHOLDER}}}})


def test_visibility_of_exit_only_fields_is_tied_to_proxy_exits() -> None:
    """站点页的 rate_limit_scope / sticky_exit / exit_region 只在该站配了出口时显示 (前端读 ``non_empty``)."""
    props = SiteConfig.model_json_schema()["properties"]
    shown = {"field": "proxy_exits", "in": [], "non_empty": True}
    for name in ("sticky_exit", "exit_region"):
        assert props[name]["x-visible-when"] == shown
    # (fork) 配了 cookie 或 API 密钥的站固定整站一份, 这项也不显示
    assert props["rate_limit_scope"]["x-visible-when"] == {**shown, "unset": ["cookie", "api_token", "api_user"]}
    assert "x-visible-when" not in props["proxy_exits"]

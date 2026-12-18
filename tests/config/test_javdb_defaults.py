"""javdb / javlibrary 的拟人默认值 (限速 + 抖动 + 并发 + 请求预算 + 按需抓取) 与旧设置的迁移约定;
其它带站点默认节奏的站点: 已有条目缺节奏类键时按站点默认补."""

from __future__ import annotations

import tomllib
from typing import Any

import pytest

from amane.config import ColdSettings, ConfigManager, HotSettings, SiteConfig
from amane.net.http import RateLimiters, SpacedLimiter

DEFAULTS: dict[str, dict[str, Any]] = {
    "javdb": {
        "rate_limit": 0.1,
        "jitter_seconds": 20,
        "max_concurrency": 1,
        "hourly_limit": 240,
        "daily_limit": 2400,
        "on_demand": True,
    },
    "javlibrary": {
        "rate_limit": 0.1,
        "jitter_seconds": 10,
        "max_concurrency": 1,
        "hourly_limit": 200,
        "daily_limit": 2000,
        "on_demand": True,
    },
}
SITES = pytest.mark.parametrize("site", sorted(DEFAULTS))


def _values(cfg: SiteConfig, site: str) -> dict[str, Any]:
    return {key: getattr(cfg, key) for key in DEFAULTS[site]}


@SITES
def test_fresh_settings_use_human_pace_defaults(site: str) -> None:
    cfg = HotSettings().scraping.site_config[site]
    assert _values(cfg, site) == DEFAULTS[site]
    assert 1 / cfg.rate_limit == {"javdb": 10, "javlibrary": 10}[site]  # type: ignore[operator]  # 基础间隔 (秒)


def test_other_sites_have_no_budget_and_are_not_on_demand() -> None:
    cfg = HotSettings().scraping.site_config["dmm"]
    assert cfg.hourly_limit is None and cfg.daily_limit is None and cfg.on_demand is False and cfg.jitter_seconds == 0


def test_hmv_is_on_demand_by_default_without_budget() -> None:
    """用户 12-15 定: HMV 是最低优先级兜底, 默认按需抓取 (前面的来源缺字段才请求); 不设预算与拟人节奏, 每 2 秒一次."""
    cfg = HotSettings().scraping.site_config["hmv"]
    assert cfg.on_demand is True and cfg.rate_limit == 0.5
    assert cfg.hourly_limit is None and cfg.daily_limit is None and cfg.jitter_seconds == 0


@SITES
def test_existing_entry_without_keys_follows_new_default(site: str) -> None:
    """保存时与类默认值相同的字段被省略, 所以「缺键」: 迁移为新默认; 其它键 (cookie) 原样保留."""
    hot = HotSettings.model_validate({"scraping": {"site_config": {site: {"cookie": {"sid": "FAKE"}}}}})
    cfg = hot.scraping.site_config[site]
    assert cfg.cookie == {"sid": "FAKE"} and _values(cfg, site) == DEFAULTS[site]


@SITES
def test_explicit_values_are_kept(site: str) -> None:
    hot = HotSettings.model_validate(
        {
            "scraping": {
                "site_config": {site: {"rate_limit": 0.5, "max_concurrency": 3, "jitter_seconds": 1, "hourly_limit": 9}}
            }
        }
    )
    cfg = hot.scraping.site_config[site]
    assert (cfg.rate_limit, cfg.max_concurrency, cfg.jitter_seconds, cfg.hourly_limit) == (0.5, 3, 1, 9)
    assert cfg.daily_limit == DEFAULTS[site]["daily_limit"] and cfg.on_demand is True  # 没写的键仍是站点默认


def _roundtrip(tmp_path: Any, patch: dict) -> HotSettings:
    """用真实的 ConfigManager 保存 (写 config.toml) 再按文件重新加载."""
    config = ConfigManager(cold=ColdSettings(data_dir=tmp_path), hot=HotSettings())
    config.update(patch)
    with open(config.cold.config_path, "rb") as f:
        return HotSettings.load_lenient(tomllib.load(f))


@SITES
def test_explicit_old_default_survives_save_and_reload(tmp_path: Any, site: str) -> None:
    """用户明确填旧默认 (限速 2.0 / 不抖动 0 / 按需关): 等于类默认值但不等于站点默认, 要明写进 toml, 重载后不被补成新默认."""
    patch = {"rate_limit": 2.0, "max_concurrency": 4, "jitter_seconds": 0, "on_demand": False}
    reloaded = _roundtrip(tmp_path, {"scraping": {"site_config": {site: patch}}})
    cfg = reloaded.scraping.site_config[site]
    assert (cfg.rate_limit, cfg.max_concurrency, cfg.jitter_seconds, cfg.on_demand) == (2.0, 4, 0, False)


@SITES
def test_unlimited_is_zero_and_persists(tmp_path: Any, site: str) -> None:
    patch = {"max_concurrency": 0, "hourly_limit": 0, "daily_limit": 0}
    cfg = _roundtrip(tmp_path, {"scraping": {"site_config": {site: patch}}}).scraping.site_config[site]
    assert (cfg.max_concurrency, cfg.hourly_limit, cfg.daily_limit) == (0, 0, 0)


@SITES
def test_none_means_site_default_and_is_stable(tmp_path: Any, site: str) -> None:
    """显式 None 与缺键同义 (TOML 存不了 None): 按站点默认, 保存重载后不变."""
    nulls = {"rate_limit": None, "max_concurrency": None, "hourly_limit": None, "daily_limit": None}
    first = HotSettings.model_validate({"scraping": {"site_config": {site: nulls}}})
    assert _values(first.scraping.site_config[site], site) == DEFAULTS[site]
    reloaded = _roundtrip(tmp_path, {"scraping": {"site_config": {site: nulls}}})
    assert _values(reloaded.scraping.site_config[site], site) == DEFAULTS[site]


@SITES
def test_site_default_values_are_not_written_explicitly(tmp_path: Any, site: str) -> None:
    """等于站点默认的各键不写进 toml (会话 cookie 回写也不会把它们写进去); 不等的才写."""
    config = ConfigManager(cold=ColdSettings(data_dir=tmp_path), hot=HotSettings())
    config.update({"scraping": {"site_config": {site: {"cookie": {"sid": "FAKE"}}}}})
    with open(config.cold.config_path, "rb") as f:
        entry = tomllib.load(f)["scraping"]["site_config"][site]
    assert not set(DEFAULTS[site]) & set(entry) and entry["cookie"] == {"sid": "FAKE"}


def test_zero_concurrency_means_no_semaphore() -> None:
    limiters = RateLimiters.from_config(
        {}, {"jd": SiteConfig(max_concurrency=0)}, {"jd": ["https://jd.example.test"]}, default_rate=1000
    )
    assert limiters.slot("jd.example.test").__class__.__name__ == "nullcontext"


@SITES
def test_default_limiter_is_jittered_with_the_declared_gap(site: str) -> None:
    cfgs = HotSettings().scraping.site_config
    urls = {"javdb": "https://javdb.com", "javlibrary": "https://www.javlibrary.com"}
    limiters = RateLimiters.from_config({}, cfgs, {site: [urls[site]]})
    limiter = limiters.get(urls[site].split("//")[1])
    assert isinstance(limiter, SpacedLimiter)
    assert limiter.base_interval == pytest.approx(1 / DEFAULTS[site]["rate_limit"])
    assert limiter.jitter == DEFAULTS[site]["jitter_seconds"]


def test_hmv_explicit_off_survives_save_and_reload(tmp_path: Any) -> None:
    """HMV 的按需抓取默认开; 用户明确关掉 (等于类默认值, 不等于站点默认) 后保存再读回仍是关."""
    reloaded = _roundtrip(tmp_path, {"scraping": {"site_config": {"hmv": {"on_demand": False}}}})
    assert reloaded.scraping.site_config["hmv"].on_demand is False


def test_on_demand_late_is_on_for_javdb_only() -> None:
    """(fork) 第三段第二轮: javdb 默认开 (请求预算紧), 其它站默认关; 缺键按站点默认补, 明写 false 恢复同轮请求."""
    sites = HotSettings().scraping.site_config
    assert sites["javdb"].on_demand_late is True
    assert sites["javlibrary"].on_demand_late is False and sites["hmv"].on_demand_late is False
    legacy = HotSettings.model_validate({"scraping": {"site_config": {"javdb": {"on_demand": True}}}})
    assert legacy.scraping.site_config["javdb"].on_demand_late is True
    off = HotSettings.model_validate({"scraping": {"site_config": {"javdb": {"on_demand_late": False}}}})
    assert off.scraping.site_config["javdb"].on_demand_late is False


# (站点, 站点默认的节奏类字段)
_PACED: list[tuple[str, dict[str, Any]]] = [
    ("fc2ppvdb", {"rate_limit": 0.2}),
    ("sougouwiki", {"rate_limit": 0.33}),
    ("javstash", {"rate_limit": 40 / 60, "max_concurrency": 1}),
]
PACED = pytest.mark.parametrize(("site", "pace"), _PACED, ids=[s for s, _ in _PACED])


@PACED
def test_paced_site_entry_without_keys_keeps_site_pace(site: str, pace: dict[str, Any]) -> None:
    """只存了别的键 (如登录账号) 的条目: 节奏仍是站点默认, 不退回类默认 (每秒 2 次、不限并发)."""
    hot = HotSettings.model_validate({"scraping": {"site_config": {site: {"login_username": "user@example.test"}}}})
    cfg = hot.scraping.site_config[site]
    assert {key: getattr(cfg, key) for key in pace} == pace
    assert cfg.on_demand is False and cfg.hourly_limit is None  # 站点默认没有的键仍是类默认


@PACED
def test_paced_site_explicit_class_default_survives_save_and_reload(
    tmp_path: Any, site: str, pace: dict[str, Any]
) -> None:
    cfg = _roundtrip(tmp_path, {"scraping": {"site_config": {site: {"rate_limit": 2.0}}}}).scraping.site_config[site]
    assert cfg.rate_limit == 2.0


@PACED
def test_paced_site_default_is_not_written_and_none_reads_as_default(
    tmp_path: Any, site: str, pace: dict[str, Any]
) -> None:
    config = ConfigManager(cold=ColdSettings(data_dir=tmp_path), hot=HotSettings())
    config.update({"scraping": {"site_config": {site: {"login_username": "user@example.test", **pace}}}})
    with open(config.cold.config_path, "rb") as f:
        entry = tomllib.load(f)["scraping"]["site_config"][site]
    assert not set(pace) & set(entry)
    nulls = dict.fromkeys(pace)
    cfg = HotSettings.model_validate({"scraping": {"site_config": {site: nulls}}}).scraping.site_config[site]
    assert {key: getattr(cfg, key) for key in pace} == pace


def test_site_without_site_default_still_uses_class_default() -> None:
    cfg = HotSettings.model_validate(
        {"scraping": {"site_config": {"dmm": {"jitter_seconds": 1}}}}
    ).scraping.site_config["dmm"]
    assert cfg.rate_limit == 2 and cfg.max_concurrency is None

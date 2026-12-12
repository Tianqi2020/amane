"""javdb 的保守默认值 (每 5 秒一次、并发 1) 与旧设置的迁移约定."""

from amane.config import HotSettings


def test_fresh_settings_use_conservative_javdb_defaults() -> None:
    cfg = HotSettings().scraping.site_config["javdb"]
    assert cfg.rate_limit == 0.2 and cfg.max_concurrency == 1
    other = HotSettings().scraping.site_config["javlibrary"]
    assert other.rate_limit == 2 and other.max_concurrency is None


def test_existing_javdb_entry_without_rate_keys_follows_new_default() -> None:
    """保存时与类默认值相同的字段被省略, 旧默认 2.0 因此「缺键」: 迁移为新默认; 其它键 (cookie) 原样保留."""
    hot = HotSettings.model_validate({"scraping": {"site_config": {"javdb": {"cookie": {"sid": "FAKE"}}}}})
    cfg = hot.scraping.site_config["javdb"]
    assert cfg.cookie == {"sid": "FAKE"} and cfg.rate_limit == 0.2 and cfg.max_concurrency == 1


def test_explicit_javdb_values_are_kept() -> None:
    hot = HotSettings.model_validate(
        {"scraping": {"site_config": {"javdb": {"rate_limit": 0.5, "max_concurrency": 3}}}}
    )
    cfg = hot.scraping.site_config["javdb"]
    assert cfg.rate_limit == 0.5 and cfg.max_concurrency == 3


def test_other_sites_keep_class_default_when_key_missing() -> None:
    hot = HotSettings.model_validate({"scraping": {"site_config": {"javlibrary": {"cookie": {"a": "b"}}}}})
    assert hot.scraping.site_config["javlibrary"].rate_limit == 2


def _roundtrip(tmp_path, patch: dict) -> HotSettings:
    """用真实的 ConfigManager 保存 (写 config.toml) 再按文件重新加载."""
    import tomllib

    from amane.config import ColdSettings, ConfigManager

    config = ConfigManager(cold=ColdSettings(data_dir=tmp_path), hot=HotSettings())
    config.update(patch)
    with open(config.cold.config_path, "rb") as f:
        return HotSettings.load_lenient(tomllib.load(f))


def test_javdb_explicit_old_default_survives_save_and_reload(tmp_path) -> None:
    """用户明确填 2.0 (等于类默认值但不等于站点默认): 要明写进 toml, 重载后仍是 2.0, 不被当成缺键补成 0.2."""
    reloaded = _roundtrip(tmp_path, {"scraping": {"site_config": {"javdb": {"rate_limit": 2.0, "max_concurrency": 4}}}})
    cfg = reloaded.scraping.site_config["javdb"]
    assert cfg.rate_limit == 2.0 and cfg.max_concurrency == 4


def test_javdb_unlimited_concurrency_is_zero_and_persists(tmp_path) -> None:
    reloaded = _roundtrip(tmp_path, {"scraping": {"site_config": {"javdb": {"max_concurrency": 0}}}})
    assert reloaded.scraping.site_config["javdb"].max_concurrency == 0


def test_javdb_none_means_site_default_and_is_stable(tmp_path) -> None:
    """显式 None 与缺键同义 (TOML 存不了 None): 按站点默认, 保存重载后不变."""
    first = HotSettings.model_validate(
        {"scraping": {"site_config": {"javdb": {"rate_limit": None, "max_concurrency": None}}}}
    )
    cfg = first.scraping.site_config["javdb"]
    assert cfg.rate_limit == 0.2 and cfg.max_concurrency == 1
    reloaded = _roundtrip(tmp_path, {"scraping": {"site_config": {"javdb": {"rate_limit": None}}}})
    again = reloaded.scraping.site_config["javdb"]
    assert again.rate_limit == 0.2 and again.max_concurrency == 1


def test_site_default_values_are_not_written_explicitly(tmp_path) -> None:
    """等于站点默认的限速 / 并发 (0.2 / 1) 不写进 toml (会话 cookie 回写也不会把它们写进去); 不等的才写."""
    import tomllib

    from amane.config import ColdSettings, ConfigManager

    config = ConfigManager(cold=ColdSettings(data_dir=tmp_path), hot=HotSettings())
    config.update({"scraping": {"site_config": {"javdb": {"cookie": {"sid": "FAKE"}}}}})
    with open(config.cold.config_path, "rb") as f:
        entry = tomllib.load(f)["scraping"]["site_config"]["javdb"]
    assert "rate_limit" not in entry and "max_concurrency" not in entry and entry["cookie"] == {"sid": "FAKE"}


def test_zero_concurrency_means_no_semaphore() -> None:
    from amane.config import SiteConfig
    from amane.net.http import RateLimiters

    limiters = RateLimiters.from_config(
        {}, {"jd": SiteConfig(max_concurrency=0)}, {"jd": ["https://jd.example.test"]}, default_rate=1000
    )
    assert limiters.slot("jd.example.test").__class__.__name__ == "nullcontext"

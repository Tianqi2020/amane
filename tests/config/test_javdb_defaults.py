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

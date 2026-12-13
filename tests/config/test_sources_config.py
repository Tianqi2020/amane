"""``sources`` 设置: 保留期按天、旧键 ``retention_months`` 的迁移、范围与自动清理的默认值."""

import pytest
from pydantic import ValidationError

from amane.config.manager import HotSettings, SourcesConfig, SourcesPurgeScope


def test_defaults_follow_the_user_decision() -> None:
    cfg = SourcesConfig()
    assert (cfg.retention_days, cfg.purge_scope, cfg.auto_purge) == (180, SourcesPurgeScope.SUPERSEDED_ONLY, False)


@pytest.mark.parametrize(("months", "days"), [(1, 30), (6, 183), (12, 365), (3, 91), (120, 3650)])
def test_old_retention_months_is_converted_to_days_on_load(months: int, days: int) -> None:
    hot = HotSettings.load_lenient({"sources": {"retention_months": months}})
    assert hot.sources.retention_days == days
    assert "retention_months" not in hot.sources.model_dump()


def test_new_key_wins_over_old_key() -> None:
    hot = HotSettings.load_lenient({"sources": {"retention_months": 6, "retention_days": 45}})
    assert hot.sources.retention_days == 45


def test_old_key_keeps_the_other_fields() -> None:
    hot = HotSettings.load_lenient({"sources": {"retention_months": 2, "auto_purge": True, "purge_scope": "all"}})
    assert hot.sources.retention_days == 61
    assert hot.sources.auto_purge is True and hot.sources.purge_scope is SourcesPurgeScope.ALL


@pytest.mark.parametrize("days", [0, 3651, -5])
def test_retention_days_range_is_enforced(days: int) -> None:
    with pytest.raises(ValidationError):
        SourcesConfig(retention_days=days)


def test_purge_scope_is_a_visible_enum_with_both_values() -> None:
    props = SourcesConfig.model_json_schema()
    scope = props["$defs"]["SourcesPurgeScope"]
    assert scope["enum"] == ["superseded_only", "all"]
    for name in ("retention_days", "purge_scope", "auto_purge"):
        assert "x-hidden" not in props["properties"][name]

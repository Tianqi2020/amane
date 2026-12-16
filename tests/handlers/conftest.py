"""本目录公共夹具."""

import pytest


@pytest.fixture(autouse=True)
def _javdb_always_requested(javdb_always_requested: None) -> None:
    """本目录的测试不测按需抓取: javdb / javlibrary 照常当主来源请求 (按需抓取见 tests/aggregate/test_on_demand.py)."""


@pytest.fixture
def no_superset_rule(monkeypatch: pytest.MonkeyPatch) -> None:
    """关掉规则 1b (旧 NFO 被网上完整包含 -> 直接采用网上): 测「冲突交给大模型 / 留待审」之后各环节的测试用.
    规则 1b 自己的测试在 test_conflict_rules.py."""
    monkeypatch.setattr("amane.handlers.conflict_rules.online_superset_rule", lambda *args, **kwargs: None)

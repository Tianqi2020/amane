"""本目录公共夹具."""

import pytest


@pytest.fixture(autouse=True)
def _javdb_always_requested(javdb_always_requested: None) -> None:
    """本目录的测试不测按需抓取: javdb / javlibrary 照常当主来源请求 (按需抓取见 tests/aggregate/test_on_demand.py)."""

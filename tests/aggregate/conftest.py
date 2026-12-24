"""聚合测试的公共夹具."""

import pytest


@pytest.fixture
def no_minor_rule(monkeypatch: pytest.MonkeyPatch) -> None:
    """测别的机制 (出题、全库判定、换来源、人工判定) 时借「女子●生」当待审处: 关掉「涉及未成年的词没有明文就保留」."""
    monkeypatch.setattr("amane.aggregate.unmask._minor_unstated", lambda *args: False)

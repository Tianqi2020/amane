import pytest

from amane.crawlers import host_gate


@pytest.fixture(autouse=True)
def _no_waiting(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setattr(host_gate, "INTERVAL_SCALE", 0.0)

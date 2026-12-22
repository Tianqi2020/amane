from __future__ import annotations

import pytest

from tests.cloud115.fake import FakeHolds


@pytest.fixture(autouse=True)
def film_holds(monkeypatch: pytest.MonkeyPatch) -> FakeHolds:
    holds = FakeHolds()
    monkeypatch.setattr("amane.handlers.cloud115.film_holds", holds)
    return holds

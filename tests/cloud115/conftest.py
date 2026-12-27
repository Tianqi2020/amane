from __future__ import annotations

import pytest

from .fake_mihomo import Mihomo


@pytest.fixture
def mihomo() -> Mihomo:
    return Mihomo()

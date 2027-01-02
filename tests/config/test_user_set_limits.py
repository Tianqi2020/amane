"""(fork) Q486 / Q372: 新装默认的限速值等于用户定的数. 用户改了数就改这张表."""

from __future__ import annotations

import pytest

from amane.config import HotSettings
from amane.enums import SiteName


@pytest.mark.parametrize(
    ("path", "expected"),
    [
        (("site", SiteName.XSLIST, "rate_limit"), 0.34),  # 约 3 秒一次
        (("site", SiteName.XSLIST, "max_concurrency"), 1),
        (("site", SiteName.JAVLIBRARY, "rate_limit"), 0.2),  # 加抖动后约 5 到 7 秒
        (("site", SiteName.JAVLIBRARY, "jitter_seconds"), 2),
        (("worker", "start_interval"), 2),
        (("surfshark", "node_count"), 10),
        (("surfshark", "total_multiple"), 10),
    ],
)
def test_fresh_settings_use_the_numbers_the_user_set(path: tuple, expected: float) -> None:
    hot = HotSettings()
    if path[0] == "site":
        value = getattr(hot.scraping.site_config[path[1]], path[2])
    elif path[0] == "worker":
        value = getattr(hot.worker, path[1])
    else:
        value = getattr(hot.network.surfshark, path[1])
    assert value == pytest.approx(expected)

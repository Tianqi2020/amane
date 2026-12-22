"""演员资料来源的页面网址 (``api/support/actor_pages.py``)."""

import pytest

from amane.api.support.actor_pages import snapshot_page_url


@pytest.mark.parametrize(
    ("raw", "expected"),
    [
        ({"wikipedia": {"source_url": "https://example.com/wiki/A"}}, "https://example.com/wiki/A"),
        ({"wikipedia": {"source_url": " http://example.com/a "}}, "http://example.com/a"),
        ({"wikipedia": {"source_url": "javascript:alert(1)"}}, None),
        ({"wikipedia": {"source_url": "/actors/1"}}, None),
        ({"wikipedia": {"source_url": "https://"}}, None),
        ({"wikipedia": {"source_url": "http://[broken"}}, None),
        ({"wikipedia": {"source_url": 5}}, None),
        ({"wikipedia": {"name": "没存网址的旧快照"}}, None),
        ({"wikipedia": "坏快照"}, None),
        ({"minnano": {"source_url": "https://example.com/b"}}, None),
        ({}, None),
        (None, None),
    ],
)
def test_snapshot_page_url(raw: dict[str, object] | None, expected: str | None) -> None:
    assert snapshot_page_url(raw, "wikipedia") == expected

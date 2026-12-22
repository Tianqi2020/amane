"""演员资料来源的页面网址 (``api/support/actor_pages.py``)."""

import pytest

from amane.api.support.actor_pages import snapshot_page_url, used_page_urls
from amane.db.models import Actor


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


@pytest.mark.parametrize(
    ("snapshot", "expected"),
    [
        ({"name": "つぼみ"}, "https://seesaawiki.jp/w/sougouwiki/d/%a4%c4%a4%dc%a4%df"),  # 没存网址: 按页名拼
        ({"name": "つぼみ", "source_url": "https://example.com/t"}, "https://example.com/t"),
        ({"name": "😀"}, None),  # 该站编码写不出的名字
        ({"name": ""}, None),
        ({}, None),
    ],
)
def test_wiki_snapshot_without_url_falls_back_to_page_name(snapshot: dict[str, object], expected: str | None) -> None:
    url = snapshot_page_url({"sougouwiki": snapshot}, "sougouwiki")
    assert (url or "").lower() == (expected or "")


def test_used_page_urls_lists_only_adopted_sites() -> None:
    actor = Actor(
        name="甲",
        source_urls={
            "minnano": "https://example.com/m",
            "stashdb": "https://example.com/s",
            "javdb": "https://example.com/j",
        },
        raw={
            "gfriends": {"source_url": "https://example.com/g"},
            "wikidata": {"source_url": "https://example.com/w"},
        },
    )
    statuses = {"minnano": "accepted", "stashdb": "unused", "gfriends": "accepted", "wikidata": "held"}
    assert used_page_urls(actor, statuses) == {
        "minnano": "https://example.com/m",
        "javdb": "https://example.com/j",  # 没核对过的照旧列出
        "gfriends": "https://example.com/g",
    }
    assert used_page_urls(Actor(name="乙", source_urls={}, raw={}), {}) == {}

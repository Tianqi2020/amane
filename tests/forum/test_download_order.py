"""(Q608) 论坛候选帖的下载次序照 ``forum.post_order`` / ``quality_priority``."""

import pytest

from amane.config import ForumConfig
from amane.enums import ForumPostOrder
from amane.forum.executor import order_hits
from amane.forum.parse import SearchHit


def _hit(rid: str, title: str, board: str) -> SearchHit:
    return SearchHit(resource_id=rid, title=title, board_id="1", board_name=board)


@pytest.mark.parametrize(
    ("order", "expected"),
    [
        (ForumPostOrder.QUALITY_FIRST, ["4k-sub", "4k", "1080", "720-sub"]),
        (ForumPostOrder.SUBTITLE_FIRST, ["4k-sub", "720-sub", "4k", "1080"]),
    ],
)
def test_order_follows_settings(order: ForumPostOrder, expected: list[str]) -> None:
    hits = [
        _hit("720-sub", "ABC-001 720p", "外挂字幕"),
        _hit("1080", "ABC-001 1080p", "高清"),
        _hit("4k", "ABC-001 4K", "高清"),
        _hit("4k-sub", "ABC-001 4K", "外挂字幕"),
    ]

    assert [h.resource_id for h in order_hits(hits, ForumConfig(post_order=order))] == expected

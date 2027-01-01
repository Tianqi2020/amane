"""(fork, Q620) 只读的 POST 查询不进修改记录."""

import pytest

from amane.api.human_only import READ_ONLY_POSTS
from amane.api.middleware import _logged_path


@pytest.mark.parametrize("path", READ_ONLY_POSTS)
def test_read_only_posts_are_not_logged(path: str) -> None:
    assert not _logged_path("/api" + path.replace("{library_id}", "12"))


@pytest.mark.parametrize("path", ["/api/transcode", "/api/transcode/originals/move", "/api/libraries/12/cleanup"])
def test_writes_are_still_logged(path: str) -> None:
    assert _logged_path(path)

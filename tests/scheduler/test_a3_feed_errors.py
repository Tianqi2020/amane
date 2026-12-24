"""(fork) 订阅源失败记中文说明."""

from typing import TYPE_CHECKING

import pytest

from amane.net.errors import FailureKind, RequestError, RequestFailure
from amane.scheduler.feeds import FeedService

if TYPE_CHECKING:
    from amane.db.repository import Repository


@pytest.mark.parametrize(
    ("failure", "starts"),
    [
        (RequestFailure(kind=FailureKind.HTTP_STATUS, message="HTTP 429", status=429), "订阅源限流"),
        (RequestFailure(kind=FailureKind.CURL, message="curl: (7) refused"), "连不上订阅源"),
    ],
)
@pytest.mark.asyncio(loop_scope="function")
async def test_feed_errors_say_what_happened(repo: Repository, failure: RequestFailure, starts: str) -> None:
    class Web:
        async def request(self, method: str, url: str, **_kwargs: object) -> None:
            raise RequestError(url, failure)

    feed = await repo.create_feed(name="t", url="https://example.invalid/rss.xml")
    assert feed.id is not None
    await FeedService(repo, Web()).poll_one(feed.id)  # pyright: ignore[reportArgumentType]
    saved = await repo.get_feed(feed.id)
    assert saved is not None
    assert (saved.last_error or "").startswith(starts) and failure.message in (saved.last_error or "")

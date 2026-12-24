"""(fork) 订阅源失败记中文说明."""

from amane.net.errors import FailureKind, RequestError, RequestFailure
from amane.scheduler.feeds import feed_error_text


def test_feed_errors_say_what_happened() -> None:
    limited = RequestError("u", RequestFailure(kind=FailureKind.HTTP_STATUS, message="HTTP 429", status=429))
    offline = RequestError("u", RequestFailure(kind=FailureKind.CURL, message="curl: (7) refused"))
    assert feed_error_text(limited).startswith("订阅源限流") and "HTTP 429" in feed_error_text(limited)
    assert feed_error_text(offline).startswith("连不上订阅源")

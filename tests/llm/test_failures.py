"""翻译失败原因归类."""

import pytest

from amane.llm.failures import TranslationFailureKind as K
from amane.llm.failures import classify_exception


class APIConnectionError(Exception):
    pass


class APITimeoutError(APIConnectionError):
    pass


class ModelHTTPError(Exception):
    def __init__(self, status_code: int) -> None:
        super().__init__(f"status {status_code}")
        self.status_code = status_code


def _wrapped(inner: Exception) -> Exception:
    outer = RuntimeError("wrapped")
    outer.__cause__ = inner
    return outer


@pytest.mark.parametrize(
    ("exc", "expected"),
    [
        (APIConnectionError("Connection error."), (K.UNREACHABLE, None)),
        (APITimeoutError("Request timed out."), (K.TIMEOUT, None)),
        (ModelHTTPError(502), (K.HTTP_ERROR, 502)),
        (_wrapped(ModelHTTPError(503)), (K.HTTP_ERROR, 503)),
        (_wrapped(ConnectionRefusedError("no")), (K.UNREACHABLE, None)),
        (ValueError("boom"), (K.OTHER, None)),
    ],
)
def test_classify_exception(exc: Exception, expected: tuple[K, int | None]) -> None:
    assert classify_exception(exc) == expected

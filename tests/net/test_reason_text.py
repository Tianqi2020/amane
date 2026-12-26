"""(fork) 抓取失败给用户看的说法是中文, 不带英文代号."""

import re

import pytest

from amane.net.errors import FailureReason, SourceError
from amane.net.reason_text import describe_source_error


@pytest.mark.parametrize("reason", list(FailureReason))
def test_every_reason_has_chinese_text_without_codes(reason: FailureReason) -> None:
    text = describe_source_error(SourceError(reason))
    assert reason.value not in text
    assert re.search(r"[一-鿿]", text)


def test_status_is_kept() -> None:
    assert describe_source_error(SourceError(FailureReason.HTTP_ERROR, http_status=403)).endswith("(HTTP 403)")

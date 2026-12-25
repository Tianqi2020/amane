"""(fork) 来源拒绝访问 (403) 等不能总结成「未找到元数据」."""

import pytest

from amane.handlers import site_failures
from amane.net.errors import FailureReason
from amane.observability.models import SiteOutcomeKind, SiteOutcomeRecord

NOT_FOUND = "未找到 ABC-001 的元数据"


def _row(site: str, reason: FailureReason, status: int | None = None) -> SiteOutcomeRecord:
    return SiteOutcomeRecord(site=site, outcome=SiteOutcomeKind.FAILED, reason=reason, http_status=status)


def _message(*rows: SiteOutcomeRecord) -> str:
    return site_failures.scrape_message("ABC-001", site_failures.classify(rows), NOT_FOUND)


def test_refused_by_every_site_is_not_not_found() -> None:
    message = _message(_row("aaa", FailureReason.HTTP_ERROR, 403))
    assert "未找到" not in message and "aaa" in message and "拒绝" in message and "403" in message


def test_some_say_missing_some_refuse() -> None:
    message = _message(_row("aaa", FailureReason.NOT_FOUND), _row("bbb", FailureReason.HTTP_ERROR, 403))
    assert message.startswith(NOT_FOUND) and "bbb" in message and "403" in message and "aaa" not in message


@pytest.mark.parametrize("reason", [FailureReason.NOT_FOUND, FailureReason.NO_USABLE_METADATA])
def test_plain_miss_stays_not_found(reason: FailureReason) -> None:
    assert _message(_row("aaa", reason)) == NOT_FOUND

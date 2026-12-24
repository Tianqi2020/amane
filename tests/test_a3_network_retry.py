"""(fork) 网络类暂时失败的判别、按站重做、部分失败另排后继."""

import httpx
import pytest

from amane.db import Repository, TaskType
from amane.handlers import site_failures
from amane.handlers.models import ScrapePayload
from amane.net.errors import FailureReason, SourceError
from amane.observability.models import SiteOutcomeKind, SiteOutcomeRecord
from amane.parsing import ContentType
from amane.transient import network_reason


@pytest.mark.parametrize(
    "error",
    [
        httpx.ReadTimeout(""),
        httpx.ConnectError("refused"),
        TimeoutError(),
        SourceError(FailureReason.RATE_LIMITED),
        "curl: (7) Failed to connect",
        "[WinError 1225] 远程计算机拒绝网络连接",
    ],
)
def test_network_errors_are_recognised(error) -> None:
    assert network_reason(error)


@pytest.mark.parametrize(
    "error",
    [SourceError(FailureReason.LOGIN_REQUIRED), SourceError(FailureReason.NOT_FOUND), ValueError("参数错误"), "查无"],
)
def test_other_errors_are_not_retried(error) -> None:
    assert network_reason(error) is None


def _row(site: str, reason: FailureReason | None) -> SiteOutcomeRecord:
    kind = SiteOutcomeKind.OK if reason is None else SiteOutcomeKind.FAILED
    return SiteOutcomeRecord(site=site, outcome=kind, reason=reason)


def test_all_network_is_not_reported_as_not_found() -> None:
    found = site_failures.classify([_row("aaa", FailureReason.TIMEOUT), _row("bbb", FailureReason.NETWORK)])
    message = site_failures.scrape_message("ABC-001", found, "未找到 ABC-001 的元数据")
    assert "连不上" in message and "未找到" not in message


def test_partial_retry_only_asks_the_failed_sites() -> None:
    payload = ScrapePayload(number="ABC-001", content_type=ContentType.CENSORED, media_file_id=3)
    found = site_failures.classify([_row("aaa", None), _row("bbb", FailureReason.TIMEOUT)])
    plan = site_failures.scrape_retry(payload, found, partial=True)
    assert plan is not None and plan.payload is not None
    assert plan.payload["only_sites"] == ["bbb"] and plan.payload["no_organize"] is True


@pytest.mark.asyncio(loop_scope="function")
async def test_retry_child_waits_until_due(repo: Repository) -> None:
    parent = await repo.create_task(TaskType.SCRAPE, payload={"number": "ABC-001"})
    assert parent.id is not None
    assert await repo.claim_next_task() is not None
    await repo.complete_task(parent.id, {})
    child_id = await repo.create_retry_task(parent.id, {"number": "ABC-001"}, count=1, not_before=4e9, note="连不上")
    assert child_id is not None
    child = await repo.get_task(child_id)
    assert child is not None and child.error == "连不上"
    assert await repo.claim_next_task() is None

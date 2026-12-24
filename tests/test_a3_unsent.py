"""(fork) 没发请求的站 (额度用完、排队超时、冷却) 不算连不上, 不排重试, 说真实原因."""

import pytest

from amane import task_outcome
from amane.db.models import TaskType
from amane.handlers import site_failures
from amane.handlers.models import ActorScrapePayload, ScrapePayload
from amane.handlers.protocol import TaskResult
from amane.net.errors import FailureReason
from amane.observability.models import SiteOutcomeKind, SiteOutcomeRecord


def _unsent(detail: str) -> SiteOutcomeRecord:
    return SiteOutcomeRecord(
        site="javdb", outcome=SiteOutcomeKind.FAILED, reason=FailureReason.RATE_LIMITED, detail=detail
    )


@pytest.mark.parametrize("detail", ["budget_exhausted", "backfill_share", "queue_timeout", "cooldown"])
def test_unsent_request_is_not_unreachable(detail: str) -> None:
    found = site_failures.classify([_unsent(detail)])
    assert not found.network
    message = site_failures.scrape_message("ABC-001", found, "未找到 ABC-001 的元数据")
    assert "连不上" not in message and "没发请求" in message and not message.startswith("未找到")
    assert site_failures.scrape_retry(ScrapePayload(number="ABC-001"), found, partial=False) is None
    assert site_failures.actor_retry(ActorScrapePayload(actor_id=1), [_unsent(detail)]) is None


def test_actor_verdict_names_the_real_reason() -> None:
    row = _unsent("budget_exhausted").model_dump(mode="json")
    result = TaskResult(True, result={"outcomes": [row]})
    task_outcome.apply(TaskType.ACTOR_SCRAPE, {"actor_id": 1}, result)
    assert not result.success and result.retry is None
    assert "额度" in (result.error or "") and "连不上" not in (result.error or "")

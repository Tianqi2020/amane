"""(fork) 演员刮削只重做连不上的站; 处理器说不排就不排."""

from amane import task_outcome
from amane.db.models import TaskType
from amane.handlers import site_failures
from amane.handlers.models import ActorScrapePayload
from amane.handlers.protocol import TaskResult
from amane.net.errors import FailureReason
from amane.observability.models import SiteOutcomeKind, SiteOutcomeRecord


def _row(site: str, reason: FailureReason) -> SiteOutcomeRecord:
    return SiteOutcomeRecord(site=site, outcome=SiteOutcomeKind.FAILED, reason=reason)


def _verdict(payload: ActorScrapePayload, rows: list[SiteOutcomeRecord]) -> TaskResult:
    result = TaskResult(
        True,
        result={"outcomes": [row.model_dump(mode="json") for row in rows]},
        retry=site_failures.actor_retry(payload, rows),
    )
    return task_outcome.apply(TaskType.ACTOR_SCRAPE, payload.model_dump(mode="json"), result)


def test_only_the_unreachable_site_is_asked_again() -> None:
    rows = [_row("wikipedia", FailureReason.TIMEOUT), _row("avbase", FailureReason.NOT_FOUND)]
    result = _verdict(ActorScrapePayload(actor_id=1), rows)
    assert result.retry is not None and result.retry.payload is not None
    assert result.retry.payload["only_sites"] == ["wikipedia"]


def test_backfill_is_not_retried() -> None:
    rows = [_row("wikipedia", FailureReason.TIMEOUT)]
    result = _verdict(ActorScrapePayload(actor_id=1, backfill=True), rows)
    assert not result.success and result.retry is None and result.no_retry

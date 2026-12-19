"""预算 / 过盾补抓的尝试记录 (fork): 按「站 + 番号」存排过几次与下次最早时间, 见 ``amane.handlers.budget_retry``."""

from collections.abc import Collection
from datetime import UTC, datetime

from sqlmodel import col, select

from ..budget_retry_models import BudgetRetryAttempt
from .base import RepositoryMixinBase, chunks


def _aware(value: datetime) -> datetime:
    return value if value.tzinfo is not None else value.replace(tzinfo=UTC)


class BudgetRetryRepoMixin(RepositoryMixinBase):
    async def get_budget_retry_state(
        self, site: str, numbers: Collection[str]
    ) -> dict[str, tuple[int, datetime, datetime]]:
        """番号 -> ``(已排次数, 最近一次时间, 下次最早时间)``; 没排过的不在结果里."""
        out: dict[str, tuple[int, datetime, datetime]] = {}
        wanted = list(dict.fromkeys(numbers))
        async with self._session() as session:
            for batch in chunks(wanted):
                rows = (
                    await session.exec(
                        select(BudgetRetryAttempt).where(
                            col(BudgetRetryAttempt.site) == site, col(BudgetRetryAttempt.number).in_(batch)
                        )
                    )
                ).all()
                for row in rows:
                    out[row.number] = (row.attempts, _aware(row.last_at), _aware(row.next_at))
        return out

    async def record_budget_retry(
        self, site: str, numbers: Collection[str], *, next_at: datetime, now: datetime, reset: Collection[str] = ()
    ) -> None:
        """这些番号这一轮排了补抓: 次数加 1 (``reset`` 里的先清零), 记下次最早时间."""
        wanted = list(dict.fromkeys(numbers))
        if not wanted:
            return
        fresh = set(reset)
        async with self._write_session() as session:
            for batch in chunks(wanted):
                rows = {
                    row.number: row
                    for row in (
                        await session.exec(
                            select(BudgetRetryAttempt).where(
                                col(BudgetRetryAttempt.site) == site, col(BudgetRetryAttempt.number).in_(batch)
                            )
                        )
                    ).all()
                }
                for number in batch:
                    row = rows.get(number)
                    if row is None:
                        session.add(
                            BudgetRetryAttempt(site=site, number=number, attempts=1, last_at=now, next_at=next_at)
                        )
                        continue
                    row.attempts = (0 if number in fresh else row.attempts) + 1
                    row.last_at = now
                    row.next_at = next_at
                    session.add(row)
            await session.commit()

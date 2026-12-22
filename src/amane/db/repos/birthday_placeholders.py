"""生日占位写法统计 (fork): 读各站快照里的生日、存取统计结果. 算法见 ``amane.aggregate.birthday_precision``."""

import json
from collections import defaultdict
from collections.abc import Sequence
from datetime import UTC, datetime
from typing import Any

from pydantic import BaseModel
from sqlalchemy import Text, delete, func, type_coerce, update
from sqlmodel import col, select

from ...aggregate.birthday_precision import PlaceholderEntry
from ..birthday_placeholder_models import BirthdayPlaceholder
from ..models import Actor, TaskType
from .base import ENQUEUED_GROUPS_KEY, RepositoryMixinBase
from .tasks import _insert_tasks, _payload_dict, _PendingTask, _resolve_group_id

_PAGE = 300
_EXPIRED = datetime(1970, 1, 1, tzinfo=UTC)


def site_birthdays_from_raw(raws: Sequence[str | None]) -> dict[str, list[str]]:
    """演员资料 ``raw`` (站点 -> 快照) 的 JSON 文本里取各站给出的生日 (快照里的值, 不是库里合并后的)."""
    out: dict[str, list[str]] = defaultdict(list)
    for text in raws:
        if not text:
            continue
        try:
            data: Any = json.loads(text)
        except ValueError:
            continue
        if not isinstance(data, dict):
            continue
        for site, snapshot in data.items():
            if isinstance(snapshot, dict) and isinstance(snapshot.get("birthday"), str) and snapshot["birthday"]:
                out[str(site)].append(snapshot["birthday"])
    return out


class BirthdayPlaceholdersRepoMixin(RepositoryMixinBase):
    async def collect_site_birthdays(self) -> dict[str, list[str]]:
        """全库演员各站快照里的生日 (站点 -> 值列表); 一页一页读, ``raw`` 按文本取."""
        out: dict[str, list[str]] = defaultdict(list)
        after = 0
        while True:
            async with self._session() as session:
                stmt = (
                    select(col(Actor.id), type_coerce(col(Actor.raw), Text))
                    .where(col(Actor.id) > after)
                    .order_by(col(Actor.id))
                    .limit(_PAGE)
                )
                rows = (await session.exec(stmt)).all()
            if not rows:
                return dict(out)
            after = rows[-1][0] or after
            for site, values in site_birthdays_from_raw([r if isinstance(r, str) else None for _, r in rows]).items():
                out[site].extend(values)

    async def list_birthday_placeholders(self) -> tuple[list[PlaceholderEntry], datetime | None]:
        """(自动统计的占位写法, 统计时间); 没统计过时 ``([], None)``."""
        async with self._session() as session:
            rows = (await session.exec(select(BirthdayPlaceholder).order_by(col(BirthdayPlaceholder.id)))).all()
            stamp = (await session.exec(select(func.max(col(BirthdayPlaceholder.computed_at))))).one()
        entries = [
            PlaceholderEntry(r.site, r.kind, r.value, r.count, r.sample, r.expected, origin="auto") for r in rows
        ]
        if stamp is not None and stamp.tzinfo is None:
            stamp = stamp.replace(tzinfo=UTC)
        return entries, stamp

    async def expire_birthday_placeholders(self) -> None:
        """把统计结果标成过期 (留着结果, 下次查表时重算并与它比对); 没统计过时什么也不做."""
        async with self._write_session() as session:
            await session.exec(update(BirthdayPlaceholder).values(computed_at=_EXPIRED))  # type: ignore[call-overload]
            await session.commit()

    async def replace_birthday_placeholders(
        self, entries: Sequence[PlaceholderEntry], *, rescrape: Sequence[BaseModel] = (), priority: int = 0
    ) -> None:
        """整批替换统计结果 (同一个事务). ``rescrape`` (审查第 3 轮): 受影响的演员的重算任务, 一起提交: 分开写的话中途被杀, 表已是新的、任务却没排, 之后也不会再排. 没有占位写法时留一行哨兵 (``kind = none``) 记下统计时间, 免得每次都重算."""
        stamp = datetime.now(UTC)
        async with self._write_session() as session:
            await session.exec(delete(BirthdayPlaceholder))  # type: ignore[call-overload]
            rows = [
                BirthdayPlaceholder(
                    site=e.site,
                    kind=e.kind,
                    value=e.value,
                    count=e.count,
                    sample=e.sample,
                    expected=e.expected,
                    computed_at=stamp,
                )
                for e in entries
            ] or [BirthdayPlaceholder(site="", kind="none", value="", count=0, sample=0, computed_at=stamp)]
            session.add_all(rows)
            if rescrape:
                group = await _resolve_group_id(session, None)
                await _insert_tasks(
                    session,
                    [_PendingTask(TaskType.ACTOR_SCRAPE, _payload_dict(p), priority, None, group) for p in rescrape],
                )
                session.info.setdefault(ENQUEUED_GROUPS_KEY, set()).add(group)
            await session.commit()

"""(fork) 只凭演员资料页补进来的人, 按现行规则不该自动补时, 离线重算从名单撤下并转待审. 名字是编的."""

from __future__ import annotations

from typing import TYPE_CHECKING

import pytest
from sqlmodel import select

from amane.db.models import Actor, ActorIdentityRecord, CostarStatus
from amane.handlers import ScrapeHandler, ScrapePayload
from amane.parsing import ContentType
from tests.aggregate.moon_data import yonaka
from tests.handlers.sandbox_support import Factory, hot

if TYPE_CHECKING:
    from amane.db.repository import Repository
    from amane.media import ResourceStore

NUMBER = "MOON-003"
NAME = "架空花子"


@pytest.mark.asyncio
async def test_page_added_person_is_withdrawn_once_her_page_is_not_verified(
    repo: Repository, resource_store: ResourceStore
) -> None:
    async with repo._write_session() as session:
        entries = {NUMBER: "2021-12-10 架空の題名"}  # 条目日期等于来源写的发售日才认得是本片
        actor = Actor(name=NAME, raw={"javdb": {"name": NAME, "film_numbers": [NUMBER], "film_entries": entries}})
        session.add(actor)
        await session.flush()
        assert actor.id is not None
        session.add(ActorIdentityRecord(actor_id=actor.id, site="javdb", evidence="confirmed", status="accepted"))
        await session.commit()
    config = hot(["dmm"])
    config.scraping.costar_supplement = False  # 没有兜底站时也做收尾裁定
    handler = ScrapeHandler(
        repo=repo, factory=Factory({"dmm": yonaka()}), resource_store=resource_store, pipeline_config=config
    )

    async def state(offline: bool) -> tuple[list[str], list[tuple[str, CostarStatus, str | None]]]:
        payload = ScrapePayload(number=NUMBER, content_type=ContentType.CENSORED, no_organize=True, offline=offline)
        assert (await handler.handle(payload)).success
        meta = await repo.get_metadata_by_number(NUMBER, "")
        assert meta is not None and meta.id is not None
        records = await repo.list_costar_records(meta.id)
        return list(meta.actors), [(r.name, r.status, r.reason) for r in records]

    names, records = await state(offline=False)
    assert NAME in names
    assert records == [(NAME, CostarStatus.ADOPTED, "actor_pages")]
    async with repo._write_session() as session:
        for record in (await session.exec(select(ActorIdentityRecord))).all():
            record.evidence = "none"
            session.add(record)
        await session.commit()
    names, records = await state(offline=True)
    assert NAME not in names
    assert records == [(NAME, CostarStatus.PENDING, "page_unverified")]

"""同名区分年份 (``高瀬りな2020``) 去年份之后的落点: 并进唯一同名者并存别名, 命中多位同名异人则记待审."""

from __future__ import annotations

from types import SimpleNamespace
from typing import TYPE_CHECKING

import pytest

from amane.db.models import FacetDedupStatus, FacetKind
from amane.handlers.scrape import ScrapeHandler

if TYPE_CHECKING:
    from amane.db.repository import Repository


async def _actor(repo: Repository, name: str, aliases: list[str] | None = None) -> int:
    await repo.upsert_metadata(f"Y-{abs(hash(name)) % 1000:03d}", actors=[name])
    actor = (await repo.lookup_actors_by_name(name))[0]
    await repo.save_actor(actor, aliases=aliases or [])
    assert actor.id is not None
    return actor.id


async def _run(repo: Repository, original: str) -> None:
    result = SimpleNamespace(field_notes={"actor_years": [f"placeholder:javdb:{original}"]})
    await ScrapeHandler._record_year_namesakes(SimpleNamespace(_repo=repo), result, "NCYF-021")  # type: ignore[arg-type]


@pytest.mark.asyncio
async def test_single_namesake_gets_the_year_writing_as_alias(repo: Repository) -> None:
    actor_id = await _actor(repo, "高瀬りな")
    await _run(repo, "高瀬りな2020")
    assert "高瀬りな2020" in (await repo.get_actor_aliases(actor_id))


@pytest.mark.asyncio
async def test_several_namesakes_queue_a_review(repo: Repository) -> None:
    await _actor(repo, "松嶋葵")
    await _actor(repo, "松島葵", aliases=["松嶋葵"])
    await _run(repo, "松嶋葵（2014）")
    rows, _ = await repo.list_facet_dedup_reviews(kind=FacetKind.ACTOR, statuses=[FacetDedupStatus.PENDING])
    assert any(set(row.names) == {"松嶋葵", "松島葵"} and "松嶋葵（2014）" in row.reason for row in rows)


@pytest.mark.asyncio
async def test_no_namesake_does_nothing(repo: Repository) -> None:
    await _run(repo, "佐々木玲奈(2013)")
    assert await repo.actor_name_candidates("佐々木玲奈") == []

"""同名区分年份 (``高瀬りな2020``) 去年份之后的落点: 并进唯一同名者并存别名, 命中多位同名异人则记待审."""

from __future__ import annotations

from types import SimpleNamespace
from typing import TYPE_CHECKING
from zlib import crc32

import pytest

from amane.config import HotSettings
from amane.db.models import FacetDedupStatus, FacetKind
from amane.handlers.scrape import ScrapeHandler

if TYPE_CHECKING:
    from amane.db.repository import Repository


async def _actor(repo: Repository, name: str, aliases: list[str] | None = None) -> int:
    # 番号由名字定且每次相同: 内置 hash 每个进程不同, 两位演员偶尔落在同一个番号上, 前一位会随改写的名单被清掉
    await repo.upsert_metadata(f"Y-{crc32(name.encode()):010d}", actors=[name])
    actor = (await repo.lookup_actors_by_name(name))[0]
    await repo.save_actor(actor, aliases=aliases or [])
    assert actor.id is not None
    return actor.id


async def _run(repo: Repository, original: str) -> None:
    result = SimpleNamespace(field_notes={"actor_years": [f"placeholder:javdb:{original}"]})
    handler = SimpleNamespace(_repo=repo, _hot=HotSettings())
    await ScrapeHandler._record_year_namesakes(handler, result, "NCYF-021")  # type: ignore[arg-type]


async def _with_year_film(repo: Repository, actor_name: str, original: str) -> None:
    """另一部片 (别的番号) 的来源快照里这位演员也被写成 ``original``: 作品重合的佐证."""
    await repo.upsert_metadata(
        "Y-777",
        actors=[actor_name],
        raw={"javdb": {"number": "Y-777", "placeholder_values": {"actor_years": [original]}}},
    )


@pytest.mark.asyncio
async def test_single_namesake_with_evidence_gets_the_year_writing_as_alias(repo: Repository) -> None:
    actor_id = await _actor(repo, "高瀬りな")
    await _with_year_film(repo, "高瀬りな", "高瀬りな2020")
    await _run(repo, "高瀬りな2020")
    assert "高瀬りな（2020）" in (await repo.get_actor_aliases(actor_id))


@pytest.mark.asyncio
async def test_single_namesake_without_evidence_is_left_alone(repo: Repository) -> None:
    actor_id = await _actor(repo, "高瀬りな")
    await _run(repo, "高瀬りな2020")
    assert await repo.get_actor_aliases(actor_id) == []
    rows, _ = await repo.list_facet_dedup_reviews(kind=FacetKind.ACTOR, statuses=[FacetDedupStatus.PENDING])
    assert rows == []  # 只有一位演员, 待审里没有可选的


@pytest.mark.asyncio
async def test_year_alias_survives_the_actor_alias_cleaning() -> None:
    """年份别名统一成全角括号, 且 clean_actor_alias 放行 (半角 ``(2013)`` 也放行): 不会被演员刮削清掉后又被刮片加回, 来回循环."""
    from amane.handlers.scrape import year_alias
    from amane.parsing.alias_clean import clean_actor_alias

    assert year_alias("佐々木玲奈(2013)", "佐々木玲奈") == "佐々木玲奈（2013）"
    assert year_alias("高瀬りな2020", "高瀬りな") == "高瀬りな（2020）"
    for alias in ("佐々木玲奈（2013）", "佐々木玲奈(2013)"):
        assert clean_actor_alias(alias) == alias
    assert clean_actor_alias("某作品(12)") is None  # 普通的 (数字) 仍当标题残留清掉


@pytest.mark.asyncio
async def test_several_namesakes_queue_a_review(repo: Repository) -> None:
    await _actor(repo, "松嶋葵")
    await _actor(repo, "松島葵", aliases=["松嶋葵"])
    await _run(repo, "松嶋葵（2014）")
    rows, _ = await repo.list_facet_dedup_reviews(kind=FacetKind.ACTOR, statuses=[FacetDedupStatus.PENDING])
    assert any(set(row.names) == {"松嶋葵", "松島葵"} and "松嶋葵（2014）" in row.reason for row in rows)


@pytest.mark.asyncio
async def test_namesakes_linked_only_by_a_given_name_are_not_queued(repo: Repository) -> None:
    await _actor(repo, "なつき")
    await _actor(repo, "甲野なつき", aliases=["なつき"])
    await _run(repo, "なつき（2014）")
    rows, _ = await repo.list_facet_dedup_reviews(kind=FacetKind.ACTOR, statuses=[FacetDedupStatus.PENDING])
    assert rows == []


@pytest.mark.asyncio
async def test_no_namesake_does_nothing(repo: Repository) -> None:
    await _run(repo, "佐々木玲奈(2013)")
    assert await repo.actor_name_candidates("佐々木玲奈") == []


@pytest.mark.asyncio
async def test_year_marked_credit_resolves_to_the_entity_display_name(repo: Repository) -> None:
    """用户 12-20 第 18 条 (SGA-134): 来源署名带年份括号、库里只有一个实体 (展示名不带年份, 带年份的写法是别名) 时, 名单写实体的展示名."""
    from amane.db.models import Actor, ActorAlias
    from amane.handlers.conflict_rules import load_actor_identity

    async with repo._write_session() as session:
        actor = Actor(name="佐々木玲奈")
        session.add(actor)
        await session.commit()
        await session.refresh(actor)
        assert actor.id is not None
        session.add(ActorAlias(actor_id=actor.id, name="佐々木玲奈(2013)", position=0))
        await session.commit()

    found = await load_actor_identity(repo, ["佐々木玲奈(2013)", "佐々木玲奈"])

    marked = found["佐々木玲奈(2013)"]
    assert marked.display == "佐々木玲奈" and marked.settled_by == ("year_marker",) and marked.ids
    assert found["佐々木玲奈"].display == ""  # 展示名本身不改写

    from amane.aggregate.actor_merge import settle_display_names
    from amane.crawlers.models import FilmActor

    settled = settle_display_names([FilmActor(name="佐々木玲奈(2013)")], found)
    assert [a.name for a in settled] == ["佐々木玲奈"]

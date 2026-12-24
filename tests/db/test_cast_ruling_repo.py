"""(fork) 出演名单收尾裁定用到的仓库查询与结案行的保留. 名字、番号全是编的."""

from __future__ import annotations

from typing import TYPE_CHECKING

import pytest

from amane.db.models import Actor, ActorIdentityRecord, ActorSiteId, CostarStatus

if TYPE_CHECKING:
    from amane.db.repository import Repository


async def _actor(repo: Repository, name: str, films: dict[str, list[str]], **snap: object) -> int:
    async with repo._write_session() as session:
        raw = {site: {"name": name, "film_numbers": numbers, **snap} for site, numbers in films.items()}
        actor = Actor(name=name, raw=raw)
        session.add(actor)
        await session.flush()
        assert actor.id is not None
        session.add_all(
            ActorIdentityRecord(actor_id=actor.id, site=site, evidence="confirmed", status="accepted") for site in films
        )
        await session.commit()
        return actor.id


@pytest.mark.asyncio
async def test_film_page_people_need_the_exact_number(repo: Repository) -> None:
    """``XQ-061`` 不能对上 ``24XQ-061``: 页面没给发行日和片名."""
    await _actor(repo, "山川三奈", {"javdb": ["XQ-061"]})
    await _actor(repo, "海野二葉", {"javdb": ["24XQ-061"]})
    assert [n for n, *_ in await repo.get_film_page_people("24XQ-061")] == ["海野二葉"]
    # 索引建好之后新增的演员也查得到
    await _actor(repo, "青空一花", {"javdb": ["24XQ-061"]})
    assert len(await repo.get_film_page_people("24XQ-061")) == 2


@pytest.mark.asyncio
async def test_dropped_digits_count_with_same_day_and_title_and_early_films_are_flagged(repo: Repository) -> None:
    await repo.upsert_metadata(number="24XQ-019", release="2016-11-25", title="青い空の下で二人きり")
    await _actor(repo, "山川三奈", {"javdb": ["XQ-019"]}, film_dates={"青い空の下で二人きり": "2016-11-25"})
    await _actor(repo, "海野二葉", {"javdb": ["24XQ-019"]}, films_oldest="2025-05-22")
    found = {row[0]: row[3] for row in await repo.get_film_page_people("24XQ-019")}
    assert found == {"山川三奈": False, "海野二葉": True}


@pytest.mark.asyncio
async def test_official_person_id_picks_one_of_the_namesakes(repo: Repository) -> None:
    first = await _actor(repo, "青空一花", {})
    await _actor(repo, "海野二葉", {})
    async with repo._write_session() as session:
        session.add(ActorSiteId(actor_id=first, site="dmm", site_person_id="900001", name="はな"))
        await session.commit()
    await repo.upsert_metadata(
        number="XQ-200", raw={"r18dev:jp": {"actors": [{"name": "はな", "source_person_id": "900001"}]}}
    )
    assert await repo.get_film_official_actor_ids("XQ-200", ["はな", "そら"]) == {"はな": first}


@pytest.mark.asyncio
async def test_closed_row_stays_closed_until_its_sources_change(repo: Repository) -> None:
    meta = await repo.upsert_metadata(number="XQ-300")
    assert meta.id is not None
    entry = {"name": "山川三奈", "reason": "single_source", "sources": ["javdb"], "groups": ["javdb"], "written": {}}
    await repo.replace_costar_records(meta.id, [{**entry, "status": "withdrawn"}])
    await repo.replace_costar_records(meta.id, [{**entry, "status": "pending"}])
    assert [r.status for r in await repo.list_costar_records(meta.id)] == [CostarStatus.WITHDRAWN]
    await repo.replace_costar_records(meta.id, [{**entry, "status": "pending", "sources": ["javdb", "avbase"]}])
    assert [r.status for r in await repo.list_costar_records(meta.id)] == [CostarStatus.PENDING]


@pytest.mark.asyncio
async def test_films_waiting_for_a_cast_list(repo: Repository) -> None:
    """只挑因为没拿到名单而定不下、快照里也没有该站名单的片."""
    cases: list[tuple[str, str, dict[str, dict[str, object]]]] = [
        ("XQ-101", "mirror_unchecked", {}),
        ("XQ-102", "identity_ambiguous", {"sougouwiki_film": {"actors": [{"name": "山川三奈"}]}}),
        ("XQ-103", "identity_ambiguous", {"sougouwiki_film": {"actors": []}}),
        ("XQ-104", "single_source", {}),
    ]
    for number, reason, raw in cases:
        meta = await repo.upsert_metadata(number=number, raw=raw)
        assert meta.id is not None
        entry = {"name": "海野二葉", "status": "pending", "reason": reason, "sources": [], "groups": [], "written": {}}
        await repo.replace_costar_records(meta.id, [entry])
    found = await repo.films_waiting_for_cast_list("sougouwiki_film")
    assert [number for number, *_ in found] == ["XQ-101", "XQ-103"]


@pytest.mark.asyncio
async def test_costar_mentions_on_a_page_that_lists_the_film(repo: Repository) -> None:
    await _actor(repo, "青空一花", {"sougouwiki": ["XQ-201"]}, film_costars={"XQ-201": ["山川三奈"]})
    found = await repo.get_film_page_people("XQ-201")
    assert [row[0] for row in found] == ["青空一花", "山川三奈"]
    mention = found[1]
    assert len(mention) == 5 and mention[1] == () and mention[4] == "青空一花"

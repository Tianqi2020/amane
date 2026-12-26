"""(fork) 一个外部编号只归一位; 别名只差大小写 / 全半角只留一个."""

import pytest
from sqlmodel import select

from amane.aggregate.actor_identity import build_film_refs, merge_actor_checked, resolve_site_results
from amane.crawlers.actor import ActorMetadata
from amane.db import Repository
from amane.db.models import Actor, ActorCorrection
from amane.db.repo_types import WriteMode
from amane.db.repos.actor_field_reviews import RestoredValues
from amane.handlers.actor_profile_fix import fix_profile

pytestmark = pytest.mark.asyncio(loop_scope="function")


async def test_shared_provider_id_goes_to_the_one_with_evidence(repo: Repository) -> None:
    async with repo._write_session() as session:
        other = Actor(name="架空乙子", provider_ids={"tmdb": "5"})
        mine = Actor(name="架空甲子")
        session.add_all([other, mine])
        await session.commit()
    assert mine.id is not None and other.id is not None
    pages = {"avbase": ActorMetadata(name="架空甲子", film_numbers=["AAA-001"], provider_ids={"tmdb": "5"})}
    library = build_film_refs([("AAA-001", [], "2020-01-01")])
    resolution = resolve_site_results(pages, library, display_name="架空甲子", order=["avbase"])
    merged = merge_actor_checked(pages, resolution, profile_sites=["avbase"], image_sites=[])
    fixed = await fix_profile(repo, mine, merged, resolution, pages, RestoredValues())
    assert fixed.provider_ids.get("tmdb") == "5"
    owner = await repo.get_actor(other.id)
    assert owner is not None and "tmdb" not in owner.provider_ids


async def test_aliases_differing_only_in_case_or_width_are_written_once(repo: Repository) -> None:
    async with repo._write_session() as session:
        actor = Actor(name="架空丙子")
        session.add(actor)
        await session.commit()
    assert actor.id is not None
    for alias in ("Hanako", "HANAKO", "Ｈａｎａｋｏ", "はなこ", "出所不明"):
        await repo.add_actor_alias_row(actor.id, alias)
    assert await repo.get_actor_aliases(actor.id) == ["Hanako", "はなこ"]


async def _scrape_page(repo: Repository, mine: Actor, page: ActorMetadata):
    pages = {"avbase": page}
    library = build_film_refs([("AAA-001", [], "2020-01-01")])
    resolution = resolve_site_results(pages, library, display_name=mine.name, order=["avbase"])
    merged = merge_actor_checked(pages, resolution, profile_sites=["avbase"], image_sites=[])
    restored = await repo.restored_actor_values(mine.id or 0)
    return await fix_profile(repo, mine, merged, resolution, pages, restored)


async def test_hand_entered_id_of_the_other_actor_stays(repo: Repository) -> None:
    async with repo._write_session() as session:
        other, mine = Actor(name="架空丁子"), Actor(name="架空戊子")
        session.add_all([other, mine])
        await session.commit()
    assert mine.id is not None and other.id is not None
    await repo.update_actor(other.id, mode=WriteMode.MANUAL, provider_ids={"tmdb": "7"})
    page = ActorMetadata(name="架空戊子", film_numbers=["AAA-001"], provider_ids={"tmdb": "7"})
    fixed = await _scrape_page(repo, mine, page)
    assert "tmdb" not in fixed.provider_ids
    owner = await repo.get_actor(other.id)
    assert owner is not None and owner.provider_ids == {"tmdb": "7"}


async def test_values_removed_from_the_actor_are_recorded_and_stay_restored(repo: Repository) -> None:
    async with repo._write_session() as session:
        mine = Actor(name="架空己子", birthplace="どこかで育ちました。")
        session.add(mine)
        await session.commit()
    assert mine.id is not None
    page = ActorMetadata(name="架空己子", film_numbers=["AAA-001"], birthplace="どこかで育ちました。")
    pages = {"avbase": page}
    library = build_film_refs([("AAA-001", [], "2020-01-01")])
    resolution = resolve_site_results(pages, library, display_name=mine.name, order=["avbase"])
    merged = merge_actor_checked(pages, resolution, profile_sites=["avbase"], image_sites=[])
    merged.birthplace = "どこかで育ちました。"
    await fix_profile(repo, mine, merged, resolution, pages, RestoredValues())
    async with repo._session() as session:
        row = (await session.exec(select(ActorCorrection))).one()
    assert (row.target, row.old_value["value"]) == ("birthplace", "どこかで育ちました。")
    await repo.revert_actor_corrections(row.batch_id)
    actor = await repo.get_actor(mine.id)
    assert actor is not None and actor.birthplace == "どこかで育ちました。"
    again = await fix_profile(repo, actor, merged, resolution, pages, await repo.restored_actor_values(mine.id))
    assert again.birthplace == "どこかで育ちました。"


async def test_an_id_already_hers_stays_when_both_sides_have_evidence(repo: Repository, monkeypatch) -> None:
    async with repo._write_session() as session:
        other = Actor(name="架空庚子", provider_ids={"tmdb": "8"})
        mine = Actor(name="架空辛子", provider_ids={"tmdb": "8"})
        session.add_all([other, mine])
        await session.commit()
    assert mine.id is not None and other.id is not None

    async def evidence(*_args: object) -> int:
        return 20

    monkeypatch.setattr(repo, "provider_id_evidence", evidence)
    page = ActorMetadata(name="架空辛子", film_numbers=["AAA-001"], provider_ids={"tmdb": "8"})
    fixed = await _scrape_page(repo, mine, page)
    assert fixed.provider_ids.get("tmdb") == "8"
    owner = await repo.get_actor(other.id)
    assert owner is not None and owner.provider_ids == {"tmdb": "8"}

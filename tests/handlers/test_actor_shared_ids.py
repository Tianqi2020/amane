"""(fork) 一个外部编号只归一位; 别名只差大小写 / 全半角只留一个."""

import pytest

from amane.aggregate.actor_identity import build_film_refs, merge_actor_checked, resolve_site_results
from amane.crawlers.actor import ActorMetadata
from amane.db import Repository
from amane.db.models import Actor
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

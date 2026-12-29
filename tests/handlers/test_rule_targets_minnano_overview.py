"""(fork) minnano 简介规则的受影响演员: 只挑按现行规则取出的简介变了的."""

from unittest.mock import AsyncMock

import pytest

from amane.db.models import FacetKind
from amane.db.repos import ActorIdentityDraft
from amane.db.repository import Repository
from amane.handlers import rule_targets

_URL = "https://www.minnano-av.com/actress1.html"
_TEXT = "趣味は料理。"
_PAGE = f'<div id="profile-data"><h4>人物</h4><p class="wiki">{_TEXT}</p></div>'


@pytest.mark.asyncio(loop_scope="function")
@pytest.mark.parametrize(
    ("stored", "page", "affected"),
    [(None, _PAGE, True), (_TEXT, _PAGE, False), (None, None, False)],
    ids=["以前整段删掉", "没有变化", "没有留存页"],
)
async def test_changed_minnano_overviews(
    repo: Repository, monkeypatch: pytest.MonkeyPatch, stored: str | None, page: str | None, affected: bool
) -> None:
    await repo.upsert_metadata(number="MO-2", actors=["山田花子"])
    actors, _ = await repo.list_facets(FacetKind.ACTOR)
    actor = await repo.get_actor(actors[0].id or 0)
    assert actor is not None and actor.id is not None
    actor.raw = {"minnano": {"name": "山田花子", "overview": stored, "source_url": _URL}}
    await repo.save_actor(actor, aliases=[])
    monkeypatch.setattr(rule_targets, "stored_minnano_page", AsyncMock(return_value=page))

    found = await rule_targets.actor_targets(["actor-minnano-overview-keep"], repo, [actor.id])

    assert found == ([actor.id] if affected else [])


@pytest.mark.asyncio(loop_scope="function")
async def test_figures_only_overview_targets(repo: Repository) -> None:
    await repo.upsert_metadata(number="FG-1", actors=["山田花子"])
    actors, _ = await repo.list_facets(FacetKind.ACTOR)
    actor = await repo.get_actor(actors[0].id or 0)
    assert actor is not None and actor.id is not None
    assert await rule_targets.actor_targets(["actor-overview-figures-only"], repo, [actor.id]) == []
    actor.raw = {"tmdb": {"name": "山田花子", "overview": "山田花子. 156cm / 80 - 58 - 85. 1995-08-29"}}
    await repo.save_actor(actor, aliases=[])
    assert await rule_targets.actor_targets(["actor-overview-figures-only"], repo, [actor.id]) == [actor.id]


@pytest.mark.asyncio(loop_scope="function")
async def test_lone_new_year_birthday_targets(repo: Repository) -> None:
    await repo.upsert_metadata(number="NY-1", actors=["山田花子"])
    actors, _ = await repo.list_facets(FacetKind.ACTOR)
    actor = await repo.get_actor(actors[0].id or 0)
    assert actor is not None and actor.id is not None
    rule = ["actor-lone-new-year-birthday"]
    actor.raw = {"tmdb": {"name": "山田花子", "birthday": "1995-01-01"}}
    await repo.save_actor(actor, aliases=[])
    assert await rule_targets.actor_targets(rule, repo, [actor.id]) == [actor.id]
    actor.raw = {**actor.raw, "minnano": {"name": "山田花子", "birthday": "1995-01-01"}}
    await repo.save_actor(actor, aliases=[])
    assert await rule_targets.actor_targets(rule, repo, [actor.id]) == []


@pytest.mark.asyncio(loop_scope="function")
async def test_weakly_seconded_birthday_targets(repo: Repository) -> None:
    await repo.upsert_metadata(number="BL-1", actors=["山田花子"])
    actors, _ = await repo.list_facets(FacetKind.ACTOR)
    actor = await repo.get_actor(actors[0].id or 0)
    assert actor is not None and actor.id is not None
    rule = ["actor-birthday-low-tier-second"]
    actor.birthday = "1990-05-06"
    actor.raw = {"minnano": {"birthday": "1995-03-03"}, "stashdb": {"birthday": "1995-03-03"}}
    await repo.save_actor(actor, aliases=[])
    assert await rule_targets.actor_targets(rule, repo, [actor.id]) == [actor.id]
    actor.raw = {"minnano": {"birthday": "1995-03-03"}, "av_league": {"birthday": "1995-03-03"}}
    await repo.save_actor(actor, aliases=[])
    assert await rule_targets.actor_targets(rule, repo, [actor.id]) == []


@pytest.mark.asyncio(loop_scope="function")
async def test_shared_alias_page_targets(repo: Repository) -> None:
    raw: dict[str, object] = {
        "avbase": {"name": "架空叶菜", "aliases": ["舞園花"]},
        "minnano": {"name": "架空なごみ", "aliases": ["架空叶菜", "舞園花"]},
    }
    await repo.upsert_metadata(number="BL-9", actors=["架空叶菜"])
    actors, _ = await repo.list_facets(FacetKind.ACTOR)
    actor = await repo.get_actor(actors[0].id or 0)
    assert actor is not None and actor.id is not None
    actor.raw = raw
    await repo.save_actor(actor, aliases=[])
    rule = ["actor-alias-shared-name"]
    drafts = [
        ActorIdentityDraft("avbase", "confirmed", "accepted", 2, 2, "", {}, None),
        ActorIdentityDraft("minnano", "none", "accepted", 0, 0, "", {"fill_only": True}, None),
    ]
    await repo.replace_actor_identity_records(actor.id, drafts)
    assert await rule_targets.actor_targets(rule, repo, [actor.id]) == [actor.id]
    actor.raw = {**raw, "minnano": {"name": "架空なごみ", "aliases": ["架空叶菜", "別野花"]}}
    await repo.save_actor(actor, aliases=[])
    assert await rule_targets.actor_targets(rule, repo, [actor.id]) == []

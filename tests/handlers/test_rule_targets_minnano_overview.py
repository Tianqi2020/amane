"""(fork) minnano 简介规则的受影响演员: 只挑按现行规则取出的简介变了的."""

from unittest.mock import AsyncMock

import pytest

from amane.db.models import FacetKind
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

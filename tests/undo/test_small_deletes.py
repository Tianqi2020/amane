"""(fork) 删分类规则、中文名、指定链接、取消信任来源: 记进修改记录, 能放回."""

import pytest
from sqlmodel import SQLModel, select

from amane.api.routes.config import _lost_cookie_sites
from amane.db.actor_trust_models import ActorTrustedSite
from amane.db.models import Actor, ActorAlias, FacetKind, FacetRule, FacetRuleAction
from amane.db.pinned_url_models import PinnedSourceUrl
from amane.db.repository import Repository
from amane.undo import RestoreBlocked

pytestmark = pytest.mark.asyncio


async def _all(repo: Repository, model: type[SQLModel]) -> list:
    async with repo._session() as session:
        return list((await session.exec(select(model))).all())


async def test_removed_alias_comes_back(repo: Repository) -> None:
    await repo.upsert_metadata("AAA-009", actors=["示例甲"])
    [actor] = await _all(repo, Actor)
    async with repo._session() as session:
        session.add(ActorAlias(actor_id=actor.id, name="示例别名", position=0))
        await session.commit()

    assert await repo.remove_actor_alias(actor.id or 0, "示例别名")
    [record], _ = await repo.list_undo_records()
    result = await repo.restore_undo(record.id or 0)

    assert result is not None and not result.missing
    assert [a.name for a in await _all(repo, ActorAlias)] == ["示例别名"]


async def test_small_deletes_come_back(repo: Repository) -> None:
    meta = await repo.upsert_metadata("AAA-001", actors=["示例甲"])
    assert meta.id
    async with repo._session() as session:
        session.add(FacetRule(kind=FacetKind.TAG, source_name="旧名", action=FacetRuleAction.BLOCK))
        session.add(PinnedSourceUrl(metadata_id=meta.id, site="example", url="https://example.invalid/1"))
        session.add(ActorTrustedSite(actor_id=1, site="example"))
        await session.commit()
    [rule] = await _all(repo, FacetRule)

    await repo.batch_delete_facet_rules(FacetKind.TAG, [rule.id or 0])
    assert await repo.delete_pinned_url(meta.id, "example")
    assert await repo.untrust_actor_site(1, "example")

    records, total = await repo.list_undo_records()
    assert total == 3
    for record in records:
        result = await repo.restore_undo(record.id or 0)
        assert result is not None and not result.missing
    assert [r.source_name for r in await _all(repo, FacetRule)] == ["旧名"]
    assert [p.url for p in await _all(repo, PinnedSourceUrl)] == ["https://example.invalid/1"]
    assert [t.site for t in await _all(repo, ActorTrustedSite)] == ["example"]


def test_only_sites_that_lost_a_cookie_value_are_listed() -> None:
    def hot(**sites: dict[str, str]) -> dict:
        return {"scraping": {"site_config": {name: {"cookie": cookie} for name, cookie in sites.items()}}}

    before = hot(a={"s": "1"}, b={"s": "1"}, c={"s": "1"}, d={})
    after = hot(a={"s": "1", "t": "2"}, b={"s": "2"}, d={"s": "1"})
    assert _lost_cookie_sites(before, after) == ["b", "c"]


async def test_replaced_cookies_are_listed_but_cannot_be_restored(repo: Repository) -> None:
    await repo.record_unrestorable(
        kind="cookie_replace", title="替换", action="update", entity="x", reason="旧值不保留"
    )
    [record], _ = await repo.list_undo_records()
    assert record.blocked_reason and not record.file
    with pytest.raises(RestoreBlocked):
        await repo.restore_undo(record.id or 0)

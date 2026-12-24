"""(fork) 删分类规则、中文名、指定链接、取消信任来源: 记进修改记录, 能放回."""

from sqlmodel import SQLModel, select

from amane.db.actor_trust_models import ActorTrustedSite
from amane.db.models import FacetKind, FacetRule, FacetRuleAction
from amane.db.pinned_url_models import PinnedSourceUrl
from amane.db.repository import Repository


async def _all(repo: Repository, model: type[SQLModel]) -> list:
    async with repo._session() as session:
        return list((await session.exec(select(model))).all())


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

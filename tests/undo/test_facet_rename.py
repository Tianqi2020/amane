"""(fork) 分类改名改回去: 别名规则与手改标记都不留; 修改记录里也能放回."""

import pytest
from sqlmodel import SQLModel, select

from amane.db.models import FacetDedupReview, FacetKind, FacetRule, FacetRuleAction
from amane.db.repository import Repository
from amane.enums import Language

pytestmark = pytest.mark.asyncio(loop_scope="function")


async def _all(repo: Repository, model: type[SQLModel]) -> list:
    async with repo._session() as session:
        return list((await session.exec(select(model))).all())


async def _film(repo: Repository) -> int:
    meta = await repo.upsert_metadata("AAA-001", actors=["甲"], tags=["旧标签"], studio="旧片商")
    assert meta.id
    return meta.id


async def _facet_id(repo: Repository, kind: FacetKind, name: str) -> int:
    items, _ = await repo.list_facets(kind, search=name)
    return next(item.id for item in items if item.name == name)


async def _values(repo: Repository, meta: int) -> tuple:
    row = await repo.get_metadata(meta)
    assert row is not None
    return (row.actors, row.tags, row.studio)


@pytest.mark.parametrize(
    ("kind", "old", "new"),
    [(FacetKind.ACTOR, "甲", "乙"), (FacetKind.TAG, "旧标签", "新标签"), (FacetKind.STUDIO, "旧片商", "新片商")],
)
async def test_rename_back_leaves_nothing(repo: Repository, kind: FacetKind, old: str, new: str) -> None:
    meta = await _film(repo)
    before = await _values(repo, meta)
    facet = await _facet_id(repo, kind, old)
    await repo.rename_facet_change(kind, facet, new)
    assert await _all(repo, FacetDedupReview if kind is FacetKind.ACTOR else FacetRule)

    back = await repo.rename_facet_change(kind, facet, old)

    assert await _values(repo, meta) == before
    assert await _all(repo, FacetRule) == []
    assert await _all(repo, FacetDedupReview) == []
    assert back.item is not None and back.item.name == old
    assert [(c.metadata_id, c.after == c.before) for c in back.changes] == [(meta, False)]


async def test_rename_can_be_restored_from_records(repo: Repository) -> None:
    meta = await _film(repo)
    before = await _values(repo, meta)
    facet = await _facet_id(repo, FacetKind.ACTOR, "甲")
    await repo.rename_facet_change(FacetKind.ACTOR, facet, "乙")

    records, _ = await repo.list_undo_records(kind="facet_rename")
    assert records[0].id is not None
    result = await repo.restore_undo(records[0].id)

    assert result is not None and not result.missing and not result.skipped
    assert await _values(repo, meta) == before
    assert await _all(repo, FacetRule) == []
    assert await _all(repo, FacetDedupReview) == []


async def test_rename_back_after_new_film_is_a_normal_rename(repo: Repository) -> None:
    await _film(repo)
    facet = await _facet_id(repo, FacetKind.STUDIO, "旧片商")
    await repo.rename_facet_change(FacetKind.STUDIO, facet, "新片商")
    other = await repo.upsert_metadata("AAA-002", studio="新片商")
    assert other.id
    current = await _facet_id(repo, FacetKind.STUDIO, "新片商")

    await repo.rename_facet_change(FacetKind.STUDIO, current, "旧片商")

    row = await repo.get_metadata(other.id)
    assert row is not None and row.studio == "旧片商"
    rules = [(r.source_name, r.target_name) for r in await _all(repo, FacetRule)]
    assert rules == [("新片商", "旧片商")]  # 不留反向的「旧片商 → 新片商」


@pytest.mark.parametrize("merge", [False, True])
async def test_translation_change_back_leaves_nothing(repo: Repository, merge: bool) -> None:
    meta = await repo.upsert_metadata("AAA-001", tags=["旧译"])
    other = await repo.upsert_metadata("AAA-002", tags=["新译" if merge else "别的"])
    assert meta.id and other.id
    row = await repo.add_tag_translation("original", "旧译", Language.ZH_CN)
    assert row.id
    await repo.set_tag_translation(row.id, "新译")
    assert await _all(repo, FacetRule)

    change = await repo.set_tag_translation(row.id, "旧译")

    assert await _values(repo, meta.id) == ([], ["旧译"], None)
    assert await _values(repo, other.id) == ([], ["新译" if merge else "别的"], None)
    assert await _all(repo, FacetRule) == []
    again = await repo.get_tag_translation(row.id)
    assert again is not None and (again.translated, again.manual) == ("旧译", False)
    assert change is not None and change.facet is not None
    assert [c.metadata_id for c in change.facet.changes] == [meta.id]


async def test_program_rename_is_marked_as_such(repo: Repository) -> None:
    await _film(repo)
    facet = await _facet_id(repo, FacetKind.STUDIO, "旧片商")

    await repo.rename_facet_change(FacetKind.STUDIO, facet, "新片商", origin="auto")

    records, _ = await repo.list_undo_records(kind="facet_rename")
    assert [r.origin for r in records] == ["auto"]


@pytest.mark.parametrize(
    ("kind", "old"), [(FacetKind.TAG, "旧标签"), (FacetKind.STUDIO, "旧片商")], ids=["tag", "studio"]
)
async def test_q627_rename_to_blocked_name_restores_inbound_alias(repo: Repository, kind: FacetKind, old: str) -> None:
    """(Q627②) 改成屏蔽掉的名字时, 指向旧名的别名规则被压成屏蔽; 放回这次改名要把它放回别名."""
    await _film(repo)
    facet = await _facet_id(repo, kind, old)
    async with repo._write_session() as session:
        session.add(FacetRule(kind=kind, source_name="又名", action=FacetRuleAction.ALIAS, target_name=old))
        session.add(FacetRule(kind=kind, source_name="屏蔽名", action=FacetRuleAction.BLOCK))
        await session.commit()

    await repo.rename_facet_change(kind, facet, "屏蔽名")
    records, _ = await repo.list_undo_records(kind="facet_rename")
    assert records[0].id is not None
    result = await repo.restore_undo(records[0].id)

    assert result is not None and not result.missing and not result.skipped
    rules = {r.source_name: (r.action, r.target_name) for r in await _all(repo, FacetRule)}
    assert rules == {"又名": (FacetRuleAction.ALIAS, old), "屏蔽名": (FacetRuleAction.BLOCK, None)}

"""标签译名表: 按比对键查找、并发只落一行、改译名时库里的标签改名或合并."""

from __future__ import annotations

import asyncio
from typing import TYPE_CHECKING

import pytest

from amane.db.models import FacetKind, Tag
from amane.db.repo_types import FacetRename
from amane.enums import Language

if TYPE_CHECKING:
    from amane.db.repository import Repository

pytestmark = pytest.mark.asyncio


async def test_lookup_goes_through_match_key(repo: Repository) -> None:
    row = await repo.add_tag_translation("キャバ嬢・風俗嬢", "陪酒女", Language.ZH_CN)
    assert row.manual is False
    # 写法只差中点与全半角的原文落在同一个键上: 不新增, 读回已有的译名.
    same = await repo.add_tag_translation("キャバ嬢･風俗嬢", "夜店女", Language.ZH_CN)
    assert same.id == row.id and same.translated == "陪酒女"

    other_lang = await repo.add_tag_translation("キャバ嬢・風俗嬢", "Hostess", Language.EN)
    assert other_lang.id != row.id

    rows, total = await repo.list_tag_translations(search=None, offset=0, limit=50)
    assert total == 2 and {r.target_lang for r in rows} == {Language.ZH_CN, Language.EN}


async def test_concurrent_inserts_leave_one_row(repo: Repository) -> None:
    rows = await asyncio.gather(*(repo.add_tag_translation("中出し", f"译{i}", Language.ZH_CN) for i in range(8)))
    assert len({r.id for r in rows}) == 1 and len({r.translated for r in rows}) == 1
    _, total = await repo.list_tag_translations(search=None, offset=0, limit=50)
    assert total == 1


@pytest.mark.parametrize(
    ("search", "expected"),
    [
        pytest.param(None, ["中出し", "巨乳", "素人"], id="不搜索按原文排序"),
        pytest.param("乳", ["巨乳"], id="按原文"),
        pytest.param("业余", ["素人"], id="按译名"),
        pytest.param("%", [], id="通配符按字面"),
        pytest.param("不存在", [], id="无匹配"),
    ],
)
async def test_list_search(repo: Repository, search: str | None, expected: list[str]) -> None:
    for source, translated in [("素人", "业余"), ("中出し", "内射"), ("巨乳", "大胸")]:
        await repo.add_tag_translation(source, translated, Language.ZH_CN)
    rows, total = await repo.list_tag_translations(search=search, offset=0, limit=50)
    assert [r.source for r in rows] == sorted(expected) and total == len(expected)

    page, page_total = await repo.list_tag_translations(search=None, offset=1, limit=1)
    assert len(page) == 1 and page_total == 3


async def _tag_id(repo: Repository, name: str) -> int:
    items, _ = await repo.list_facets(FacetKind.TAG, search=name)
    return next(i.id for i in items if i.name == name)


async def test_set_translation_renames_library_tag(repo: Repository) -> None:
    row = await repo.add_tag_translation("巨乳", "大胸", Language.ZH_CN)
    sibling = await repo.add_tag_translation("爆乳", "大胸", Language.ZH_CN)
    other = await repo.add_tag_translation("美脚", "美腿", Language.ZH_CN)
    film = await repo.upsert_metadata("TT-1", tags=["大胸", "美腿"])
    assert row.id and film.id

    change = await repo.set_tag_translation(row.id, " 巨乳 ")
    assert change is not None and change.old == "大胸"
    assert change.item.translated == "巨乳" and change.item.manual is True
    assert change.facet is not None
    assert change.facet.renames == [FacetRename(kind=FacetKind.TAG, old="大胸", new="巨乳")]
    assert [c.metadata_id for c in change.facet.changes] == [film.id]

    updated = await repo.get_metadata_by_number("TT-1")
    assert updated is not None and updated.tags == ["巨乳", "美腿"]
    # 译名同为旧值的另一行跟着改, 但不算手动; 其它行不动.
    rows = {r.source: r for r in (await repo.list_tag_translations(search=None, offset=0, limit=50))[0]}
    assert rows["爆乳"].translated == "巨乳" and rows["爆乳"].manual is False and rows["爆乳"].id == sibling.id
    assert rows["美脚"].translated == "美腿" and rows["美脚"].id == other.id


async def test_set_translation_merges_into_existing_tag(repo: Repository) -> None:
    row = await repo.add_tag_translation("巨乳", "大胸", Language.ZH_CN)
    await repo.upsert_metadata("TT-2", tags=["大胸"])
    await repo.upsert_metadata("TT-3", tags=["巨乳", "大胸"])
    assert row.id

    change = await repo.set_tag_translation(row.id, "巨乳")
    assert change is not None and change.facet is not None
    assert change.facet.renames == [FacetRename(kind=FacetKind.TAG, old="大胸", new="巨乳")]
    for number in ("TT-2", "TT-3"):
        film = await repo.get_metadata_by_number(number)
        assert film is not None and film.tags == ["巨乳"]
    items, _ = await repo.list_facets(FacetKind.TAG, search="大胸")
    assert items == []


async def test_set_translation_without_library_tag_and_edge_cases(repo: Repository) -> None:
    row = await repo.add_tag_translation("巨乳", "大胸", Language.ZH_CN)
    assert row.id

    change = await repo.set_tag_translation(row.id, "丰满")
    assert change is not None and change.facet is None and change.item.translated == "丰满"

    again = await repo.set_tag_translation(row.id, "丰满")
    assert again is not None and again.facet is None and again.item.manual is True

    assert await repo.set_tag_translation(9999, "x") is None
    with pytest.raises(ValueError, match="不能为空"):
        await repo.set_tag_translation(row.id, "  ")


async def test_sync_rename_from_facet_page(repo: Repository) -> None:
    await repo.add_tag_translation("巨乳", "大胸", Language.ZH_CN)
    await repo.add_tag_translation("美脚", "美腿", Language.ZH_CN)
    assert await repo.sync_tag_translation_rename("大胸", "丰满") == 1
    assert await repo.sync_tag_translation_rename("丰满", "丰满") == 0
    assert await repo.sync_tag_translation_rename("没有", "x") == 0
    rows = {r.source: r for r in (await repo.list_tag_translations(search=None, offset=0, limit=50))[0]}
    assert rows["巨乳"].translated == "丰满" and rows["巨乳"].manual is True
    assert rows["美脚"].translated == "美腿" and rows["美脚"].manual is False


async def test_set_translation_merges_same_key_library_tags(repo: Repository) -> None:
    """库里同时有同键的两个写法 (繁体与简体): 都并进新译名, 改名记录用库里实际的旧名."""
    row = await repo.add_tag_translation("痴漢", "痴汉", Language.ZH_CN)
    assert row.id
    await repo.upsert_metadata("TTK-1", tags=["痴漢"])
    await repo.upsert_metadata("TTK-2", tags=["痴汉"])  # 归一回「痴漢」, 先让库里确有简体实体再测:
    async with repo._session() as session:
        session.add(Tag(name="痴汉"))
        await session.commit()
    change = await repo.set_tag_translation(row.id, "色狼")
    assert change is not None and change.facet is not None
    assert sorted((r.old, r.new) for r in change.facet.renames) == sorted([("痴漢", "色狼"), ("痴汉", "色狼")])
    for number in ("TTK-1", "TTK-2"):
        film = await repo.get_metadata_by_number(number)
        assert film is not None and film.tags == ["色狼"]
    assert [i.name for i in (await repo.list_facets(FacetKind.TAG, search="痴"))[0]] == []


async def test_sync_rename_matches_translations_by_key(repo: Repository) -> None:
    await repo.add_tag_translation("痴漢", "痴汉", Language.ZH_CN)
    assert await repo.sync_tag_translation_rename("痴漢", "色狼") == 1
    rows = (await repo.list_tag_translations(search=None, offset=0, limit=10))[0]
    assert [(r.translated, r.manual) for r in rows] == [("色狼", True)]


async def test_follow_rename_skips_rows_already_equal_and_keeps_manual_when_mechanical(repo: Repository) -> None:
    await repo.add_tag_translation("巨乳", "大胸", Language.ZH_CN)
    await repo.add_tag_translation("爆乳", "丰满", Language.ZH_CN)

    snapshots = await repo.follow_tag_translation_rename("大胸", "丰满", mark_manual=False)
    assert [s.translated for s in snapshots] == ["大胸"]
    assert await repo.follow_tag_translation_rename("大胸", "丰满", mark_manual=False) == []
    assert await repo.follow_tag_translation_rename("丰满", "丰满") == []

    rows = {r.source: r for r in (await repo.list_tag_translations(search=None, offset=0, limit=10))[0]}
    assert rows["巨乳"].translated == "丰满" and rows["巨乳"].manual is False
    assert rows["爆乳"].manual is False

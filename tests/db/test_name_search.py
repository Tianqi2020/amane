"""(fork) 顶栏、片库、演员页与分类页共用的按名字查找: 别名、中文版、空格与简繁写法、不写连字符的番号、演员名找影片."""

from __future__ import annotations

from typing import TYPE_CHECKING

import pytest

from amane.db.localized_name_models import LocalizedName, NameOrigin
from amane.db.models import FacetKind
from amane.db.repo_types import ActorBrowseParams
from amane.enums import Language, NameKind

if TYPE_CHECKING:
    from amane.db.repository import Repository

pytestmark = pytest.mark.asyncio(loop_scope="function")


async def _seed(repo: Repository) -> None:
    await repo.upsert_metadata("ABC-001", title="春の片", actors=["演員 甲"], series="夏の シリーズ")
    await repo.upsert_metadata("ABC-0010", title="秋の片", actors=["乙野"])
    await repo.upsert_metadata("XYZ-1001", title="冬の片", actors=["Hana Sato"], tags=["長身"])
    found, _ = await repo.list_facets(FacetKind.ACTOR, search="演員 甲")
    actor = await repo.get_actor(found[0].id)
    assert actor is not None
    await repo.save_actor(actor, aliases=["旧名 タロウ", "旧名二"])
    await repo.save_localized_names(
        [
            LocalizedName(
                kind=NameKind.ACTOR,
                source_key="乙野",
                source_text="乙野",
                target=Language.ZH_CN,
                value="乙野花子",
                origin=NameOrigin.MANUAL,
            )
        ]
    )


ACTOR_CASES: list[tuple[str, dict[str, str | None]]] = [
    ("演員 甲", {"演員 甲": None}),
    ("演员甲", {"演員 甲": None}),  # 简体、不写空格
    ("旧名タロウ", {"演員 甲": "旧名 タロウ"}),
    ("旧名", {"演員 甲": "旧名 タロウ"}),  # 两个别名都对得上时取排在前面的
    ("花子", {"乙野": "乙野花子"}),
    ("hanasato", {"Hana Sato": None}),
    ("不存在", {}),
    ("・", {}),  # 只有标点: 不能因为比对键为空而列出全部
    ("%", {}),
]


@pytest.mark.parametrize(("text", "expected"), ACTOR_CASES)
async def test_actor_search_finds_aliases_and_other_spellings(
    repo: Repository, text: str, expected: dict[str, str | None]
) -> None:
    await _seed(repo)
    items, total = await repo.list_facets(FacetKind.ACTOR, search=text)
    assert {item.name: item.matched_name for item in items} == expected
    assert total == len(expected)
    browsed, _ = await repo.browse_actors(ActorBrowseParams(search=text, limit=50))
    assert {row.name for row in browsed} == set(expected), "演员页与顶栏搜索的结果不一致"


@pytest.mark.parametrize(
    ("text", "expected"),
    [
        ("abc001", {"ABC-001", "ABC-0010"}),
        ("ABC 001", {"ABC-001", "ABC-0010"}),
        ("c-0010", {"ABC-0010"}),
        ("001", {"ABC-001", "ABC-0010", "XYZ-1001"}),
        ("z1001", {"XYZ-1001"}),
        ("演员甲", {"ABC-001"}),
        ("旧名タロウ", {"ABC-001"}),
        ("花子", {"ABC-0010"}),
        ("春の", {"ABC-001"}),
        ("---", set()),
        ("_", set()),
    ],
)
async def test_film_search_covers_numbers_titles_and_actors(repo: Repository, text: str, expected: set[str]) -> None:
    await _seed(repo)
    rows, total = await repo.list_metadata(keyword=text, limit=50)
    assert {row.number for row in rows} == expected
    assert total == len(expected)


@pytest.mark.parametrize(
    ("kind", "text", "found"),
    [(FacetKind.SERIES, "夏のシリーズ", True), (FacetKind.TAG, "长身", True), (FacetKind.TAG, "短身", False)],
)
async def test_facet_search_ignores_spacing_and_script(
    repo: Repository, kind: FacetKind, text: str, found: bool
) -> None:
    await _seed(repo)
    items, _ = await repo.list_facets(kind, search=text)
    assert bool(items) is found
    if kind is FacetKind.SERIES:
        assert bool((await repo.series_shelf(search=text))[0]) is found
    assert all(item.matched_name is None for item in items)

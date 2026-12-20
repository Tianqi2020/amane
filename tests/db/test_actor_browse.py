"""演员浏览: ActorBrowseParams 校验 + browse_actors SQL. HTTP 接线见 tests/api/test_actors.py."""

from __future__ import annotations

from typing import TYPE_CHECKING

import pytest
from pydantic import ValidationError

from amane.db.models import Actor, ActorSortField, FacetKind, SortOrder
from amane.db.repo_types import ActorBrowseParams
from amane.enums import ActorGender

if TYPE_CHECKING:
    from amane.db.repository import Repository


async def _seed_filter_actors(repo: Repository) -> dict[str, int]:
    """准备字段筛选用例演员, 返回 name→id."""
    await repo.upsert_metadata(
        number="ACT-FLT-1", actors=["FltTall", "FltShort", "FltNullMetric", "FltAliasOnly", "FltMale"]
    )
    actors, _ = await repo.list_facets(FacetKind.ACTOR)
    by_name = {a.name: a.id for a in actors if a.id is not None and a.name.startswith("Flt")}

    tall = await repo.get_actor(by_name["FltTall"])
    assert tall is not None
    tall.gender = ActorGender.FEMALE
    tall.birthday = "1990-06-15"
    tall.height = 168
    tall.bust = 86
    tall.waist = 58
    tall.hip = 88
    tall.cup = "D"
    tall.birthplace = "Tokyo"
    tall.image_urls = ["https://img.example/tall.jpg"]
    await repo.save_actor(tall, aliases=["高子"])

    short = await repo.get_actor(by_name["FltShort"])
    assert short is not None
    short.gender = ActorGender.FEMALE
    short.birthday = "1995-01-01"
    short.height = 150
    short.bust = 80
    short.waist = 55
    short.hip = 82
    short.cup = "B"
    short.birthplace = "Osaka"
    await repo.save_actor(short)

    null_metric = await repo.get_actor(by_name["FltNullMetric"])
    assert null_metric is not None
    null_metric.gender = ActorGender.FEMALE
    await repo.save_actor(null_metric)

    alias_only = await repo.get_actor(by_name["FltAliasOnly"])
    assert alias_only is not None
    await repo.save_actor(alias_only, aliases=["HiddenAliasXYZ"])

    male = await repo.get_actor(by_name["FltMale"])
    assert male is not None
    male.gender = ActorGender.MALE
    male.height = 175
    male.birthday = "1988-12-01"
    await repo.save_actor(male)

    return {k: v for k, v in by_name.items() if v is not None}


_FILTER_CASES: list[tuple[ActorBrowseParams, set[str]]] = [
    (ActorBrowseParams(gender=[ActorGender.FEMALE], limit=200), {"FltTall", "FltShort", "FltNullMetric"}),
    (
        ActorBrowseParams(gender=[ActorGender.FEMALE, ActorGender.MALE], limit=200),
        {"FltTall", "FltShort", "FltNullMetric", "FltMale"},
    ),
    (ActorBrowseParams(height_min=160, limit=200), {"FltTall", "FltMale"}),
    (ActorBrowseParams(height_max=155, limit=200), {"FltShort"}),
    (ActorBrowseParams(height_min=155, height_max=170, limit=200), {"FltTall"}),
    (ActorBrowseParams(birthday_min="1992-01-01", limit=200), {"FltShort"}),
    (ActorBrowseParams(birthday_max="1991-12-31", limit=200), {"FltTall", "FltMale"}),
    (ActorBrowseParams(birthday_min="1990-01-01", birthday_max="1990-12-31", limit=200), {"FltTall"}),
    (ActorBrowseParams(cup_min="C", cup_max="E", limit=200), {"FltTall"}),
    (ActorBrowseParams(cup_max="B", limit=200), {"FltShort"}),
    (ActorBrowseParams(bust_min=85, limit=200), {"FltTall"}),
    (ActorBrowseParams(birthplace="kyo", limit=200), {"FltTall"}),
    (ActorBrowseParams(height_min=160, has_image=True, limit=200), {"FltTall"}),
]


@pytest.mark.parametrize(
    "kwargs",
    [
        {"height_min": 200, "height_max": 150},
        {"birthday_min": "1995-01-01", "birthday_max": "1990-01-01"},
        {"cup_min": "E", "cup_max": "A"},
        {"birthday_min": "not-a-date"},
        {"birthday_max": "1990/13/40"},
    ],
    ids=["height", "birthday_range", "cup", "birthday_min_fmt", "birthday_max_fmt"],
)
def test_browse_params_reject_invalid(kwargs: dict[str, object]) -> None:
    with pytest.raises(ValidationError):
        ActorBrowseParams.model_validate(kwargs)


@pytest.mark.asyncio(loop_scope="function")
async def test_browse_actors_field_filters(repo: Repository) -> None:
    ids = await _seed_filter_actors(repo)

    alias_items, _ = await repo.browse_actors(ActorBrowseParams(search="HiddenAliasXYZ", limit=200))
    found = {i.id for i in alias_items}
    assert ids["FltAliasOnly"] in found
    assert ids["FltTall"] not in found

    for params, expect_names in _FILTER_CASES:
        items, _ = await repo.browse_actors(params)
        got = {i.name for i in items if i.name.startswith("Flt")}
        assert got == expect_names, params
        if params.height_min is not None or params.height_max is not None:
            assert ids["FltNullMetric"] not in {i.id for i in items}


@pytest.mark.asyncio(loop_scope="function")
async def test_browse_actors_has_person_and_sort(repo: Repository) -> None:
    await repo.upsert_metadata(number="ACT-BR-1", actors=["EmptyOne", "FilledOne"])
    actors, _ = await repo.list_facets(FacetKind.ACTOR)
    empty_id = next(a.id for a in actors if a.name == "EmptyOne")
    filled_id = next(a.id for a in actors if a.name == "FilledOne")
    assert empty_id is not None and filled_id is not None

    filled = await repo.get_actor(filled_id)
    assert filled is not None
    filled.birthday = "1991-01-01"
    filled.height = 160
    filled.image_urls = ["https://img.example/a.jpg"]
    await repo.save_actor(filled)

    no_person, _ = await repo.browse_actors(ActorBrowseParams(has_person=False, limit=200))
    assert all(i.name != "FilledOne" or not i.birthday for i in no_person)
    assert any(i.id == empty_id for i in no_person)

    with_image, _ = await repo.browse_actors(ActorBrowseParams(has_image=True, limit=200))
    assert any(i.id == filled_id for i in with_image)
    assert all(i.image_urls for i in with_image)

    by_bday, _ = await repo.browse_actors(
        ActorBrowseParams(sort_by=ActorSortField.BIRTHDAY, order=SortOrder.ASC, limit=100)
    )
    bdays = [i.birthday for i in by_bday if i.birthday]
    assert bdays == sorted(bdays)


async def _seed_filmless(repo: Repository) -> dict[str, int]:
    """FilmA 有作品 (女)、FilmlessF 零作品 (女)、FilmlessM 零作品 (男).

    (fork) 名单改掉的空条目写入时就清掉 (``orphans.DROPPED_FACET_KINDS``), 零作品演员直接建行 (有资料、手动改过的才会留下来)."""
    await repo.upsert_metadata(number="ACT-NF-1", actors=["FilmA"])
    async with repo._write_session() as session:
        session.add_all([Actor(name="FilmlessF"), Actor(name="FilmlessM")])
        await session.commit()
    actors, _ = await repo.list_facets(FacetKind.ACTOR)
    by_name = {a.name: a.id for a in actors if a.id is not None and a.name.startswith("Film")}
    assert set(by_name) == {"FilmA", "FilmlessF", "FilmlessM"}
    for name, gender in (
        ("FilmA", ActorGender.FEMALE),
        ("FilmlessF", ActorGender.FEMALE),
        ("FilmlessM", ActorGender.MALE),
    ):
        actor = await repo.get_actor(by_name[name])
        assert actor is not None
        actor.gender = gender
        await repo.save_actor(actor)
    return by_name


@pytest.mark.asyncio(loop_scope="function")
async def test_browse_actors_hides_filmless_only_when_asked(repo: Repository) -> None:
    ids = await _seed_filmless(repo)

    # 默认与上游一致 (列出全部); 前端传 include_filmless=false 才隐藏零作品演员.
    items, total = await repo.browse_actors(ActorBrowseParams(search="Film", include_filmless=False, limit=200))
    assert {i.name for i in items} == {"FilmA"}
    assert total == 1  # 总数与列表同口径

    items, total = await repo.browse_actors(ActorBrowseParams(search="Film", limit=200))
    assert {i.name for i in items} == {"FilmA", "FilmlessF", "FilmlessM"}
    assert total == 3
    assert {i.id: i.count for i in items} == {ids["FilmA"]: 1, ids["FilmlessF"]: 0, ids["FilmlessM"]: 0}


@pytest.mark.asyncio(loop_scope="function")
async def test_browse_actors_filmless_three_states(repo: Repository) -> None:
    """filmless 三态: hide / include / only; 给了就盖过旧参数 include_filmless."""
    await _seed_filmless(repo)

    async def names(**kw: object) -> tuple[set[str], int]:
        items, total = await repo.browse_actors(ActorBrowseParams(search="Film", limit=200, **kw))  # type: ignore[arg-type]
        return {i.name for i in items}, total

    assert await names(filmless="hide") == ({"FilmA"}, 1)
    assert await names(filmless="include") == ({"FilmA", "FilmlessF", "FilmlessM"}, 3)
    assert await names(filmless="only") == ({"FilmlessF", "FilmlessM"}, 2)
    assert await names(filmless="only", include_filmless=False) == ({"FilmlessF", "FilmlessM"}, 2)
    assert await names(include_filmless=False) == ({"FilmA"}, 1)  # 旧参数照旧


@pytest.mark.asyncio(loop_scope="function")
async def test_browse_actors_filmless_combines_with_other_filters(repo: Repository) -> None:
    await _seed_filmless(repo)

    male, total = await repo.browse_actors(
        ActorBrowseParams(search="Film", gender=[ActorGender.MALE], include_filmless=False)
    )
    assert male == [] and total == 0
    male, total = await repo.browse_actors(
        ActorBrowseParams(search="Film", gender=[ActorGender.MALE], include_filmless=True)
    )
    assert [i.name for i in male] == ["FilmlessM"] and total == 1

    # 分页: 总数不受 limit 影响, 排序与零作品并存.
    page, total = await repo.browse_actors(
        ActorBrowseParams(
            search="Film", include_filmless=True, sort_by=ActorSortField.COUNT, order=SortOrder.DESC, limit=2
        )
    )
    assert total == 3 and len(page) == 2 and page[0].name == "FilmA"
    rest, _ = await repo.browse_actors(ActorBrowseParams(search="Film", include_filmless=True, limit=2, offset=2))
    assert len(rest) == 1

    no_image, total = await repo.browse_actors(
        ActorBrowseParams(search="Film", has_image=False, include_filmless=False)
    )
    assert [i.name for i in no_image] == ["FilmA"] and total == 1


@pytest.mark.asyncio(loop_scope="function")
async def test_browse_actors_no_info_no_image_unknown_gender_three_states(repo: Repository) -> None:
    """无信息 / 无头像 / 未知性别: include 不限 / only 只显示 / hide 不显示, 与「没有作品」同一套三态."""
    await repo.upsert_metadata(number="ACT-TRI-1", actors=["TriFull", "TriBare", "TriImgOnly", "TriUnknownBio"])
    actors, _ = await repo.list_facets(FacetKind.ACTOR)
    by_name = {a.name: a.id for a in actors if a.id is not None and a.name.startswith("Tri")}
    layout = {
        "TriFull": (ActorGender.FEMALE, "2000-01-02", ["https://x/a.jpg"]),  # 有信息、有头像、性别已知
        "TriBare": (ActorGender.UNKNOWN, None, []),  # 什么都没有
        "TriImgOnly": (ActorGender.UNKNOWN, None, ["https://x/b.jpg"]),  # 只有头像 (头像不算人物信息)
        "TriUnknownBio": (ActorGender.UNKNOWN, "1999-05-06", []),  # 性别未知但有生日
    }
    for name, (gender, birthday, images) in layout.items():
        actor = await repo.get_actor(by_name[name])
        assert actor is not None
        actor.gender, actor.birthday, actor.image_urls = gender, birthday, images
        await repo.save_actor(actor)

    async def names(**kw: object) -> set[str]:
        items, _ = await repo.browse_actors(ActorBrowseParams(search="Tri", filmless="include", limit=200, **kw))  # type: ignore[arg-type]
        return {i.name for i in items}

    everyone = {"TriFull", "TriBare", "TriImgOnly", "TriUnknownBio"}
    assert await names() == everyone
    assert await names(no_info="include", no_image="include", unknown_gender="include") == everyone
    assert await names(no_info="only") == {"TriBare", "TriImgOnly"}
    assert await names(no_info="hide") == {"TriFull", "TriUnknownBio"}
    assert await names(no_image="only") == {"TriBare", "TriUnknownBio"}
    assert await names(no_image="hide") == {"TriFull", "TriImgOnly"}
    assert await names(unknown_gender="only") == {"TriBare", "TriImgOnly", "TriUnknownBio"}
    assert await names(unknown_gender="hide") == {"TriFull"}
    # 三态之间与旧参数叠加都是「且」
    assert await names(no_info="only", no_image="only") == {"TriBare"}
    assert await names(no_info="hide", unknown_gender="only") == {"TriUnknownBio"}
    assert await names(has_image=False, no_info="only") == {"TriBare"}
    # 只显示未知性别盖过性别多选; 不显示未知性别仍受性别多选限制
    assert await names(unknown_gender="only", gender=[ActorGender.FEMALE]) == {"TriBare", "TriImgOnly", "TriUnknownBio"}
    assert await names(unknown_gender="hide", gender=[ActorGender.MALE]) == set()
    # 旧参数 has_image 与新参数 no_image 同时给时以新参数为准 (不叠加成互相矛盾的条件)
    assert await names(has_image=False, no_image="hide") == {"TriFull", "TriImgOnly"}
    assert await names(has_image=True, no_image="only") == {"TriBare", "TriUnknownBio"}
    assert await names(has_image=False, no_image="include") == everyone

"""影片刮削写入时填 Actor.gender 空位, 不覆盖已有性别."""

from __future__ import annotations

from typing import TYPE_CHECKING

import pytest

from amane.enums import ActorGender

if TYPE_CHECKING:
    from amane.db.repository import Repository

pytestmark = pytest.mark.asyncio


@pytest.mark.parametrize(
    ("desc", "writes", "lookup", "expect_name", "expect_gender"),
    [
        (
            "新建填空",
            [("GD-1", ["NewFemale"], {"NewFemale": ActorGender.FEMALE})],
            "NewFemale",
            "NewFemale",
            ActorGender.FEMALE,
        ),
        (
            "已有性别不覆盖",
            [
                ("GD-1", ["X"], {"X": ActorGender.MALE}),
                ("GD-2", ["X"], {"X": ActorGender.FEMALE}),
            ],
            "X",
            "X",
            ActorGender.MALE,
        ),
        (
            "别名形式按解析后展示名填空",
            [("GD-4", ["Display(AliasOne)"], {"Display(AliasOne)": ActorGender.FEMALE})],
            "Display",
            "Display",
            ActorGender.FEMALE,
        ),
    ],
    ids=["seed", "keep_known", "alias"],
)
async def test_upsert_seeds_actor_gender(
    repo: Repository,
    desc: str,
    writes: list[tuple[str, list[str], dict[str, ActorGender]]],
    lookup: str,
    expect_name: str,
    expect_gender: ActorGender,
) -> None:
    for number, actors, genders in writes:
        await repo.upsert_metadata(number=number, actors=actors, actor_genders=genders)
    actor = (await repo.get_actors_by_names([lookup]))[0]
    assert actor.name == expect_name, desc
    assert actor.gender is expect_gender, desc


async def test_get_actor_genders_uses_display_name_then_alias(repo: Repository) -> None:
    """写 NFO 的性别表: 展示名已知取该值; 未知的展示名可借别名确定为男; 别名命中女 / 无命中不出现."""
    await repo.upsert_metadata(
        number="GG-1",
        actors=["MaleDisplay(MaleAlias)", "FemaleDisplay(FemaleAlias)", "Plain"],
        actor_genders={"MaleDisplay(MaleAlias)": ActorGender.MALE, "FemaleDisplay(FemaleAlias)": ActorGender.FEMALE},
    )
    genders = await repo.get_actor_genders(
        ["MaleAlias", "MaleDisplay", "FemaleAlias", "FemaleDisplay", "Plain", "Nobody"]
    )
    assert genders["MaleAlias"] is ActorGender.MALE
    assert genders["MaleDisplay"] is ActorGender.MALE
    assert "FemaleAlias" not in genders  # 别名命中的不是男, 不能确定, 保持缺失 (照旧保留).
    assert genders["FemaleDisplay"] is ActorGender.FEMALE
    assert genders["Plain"] is ActorGender.UNKNOWN
    assert "Nobody" not in genders


async def test_actor_entities_by_names_batches_and_skips_ambiguous(repo: Repository) -> None:
    """聚合判同一人用: 展示名 / 别名命中单一实体给 id 与性别; 命中多个实体不给 id; 没命中不出现."""
    await repo.upsert_metadata(
        number="EE-1",
        actors=["Alpha(SharedAlias, AlphaAlias)", "Beta(SharedAlias)", "Gamma"],
        actor_genders={"Alpha(SharedAlias, AlphaAlias)": ActorGender.FEMALE, "Gamma": ActorGender.MALE},
    )
    found = await repo.actor_entities_by_names(["Alpha", "AlphaAlias", "SharedAlias", "Gamma", "Nobody"])
    assert found["Alpha"][0] == found["AlphaAlias"][0] and len(found["Alpha"][0]) == 1
    assert found["Alpha"][1] is ActorGender.FEMALE
    assert found["SharedAlias"][0] == frozenset()
    assert found["Gamma"][1] is ActorGender.MALE
    assert "Nobody" not in found


async def test_gender_seeded_from_a_film_list_is_marked_unconfirmed(repo: Repository) -> None:
    """性别只来自影片名单: 值照旧, 但 field_sources.gender 记 ``film_cast`` (未经演员资料站证实)."""
    await repo.upsert_metadata(number="GU-1", actors=["Seeded"], actor_genders={"Seeded": ActorGender.FEMALE})
    actor = (await repo.get_actors_by_names(["Seeded"]))[0]
    assert actor.gender is ActorGender.FEMALE
    assert actor.field_sources.get("gender") == "film_cast"


@pytest.mark.parametrize(
    ("evidence", "confirmed"),
    [
        ("official_cast", False),
        ("dmm_actress_id", False),
        ("javlibrary_cast", False),
        ("minnano", True),
        ("female_only_site:minnano", True),
    ],
)
async def test_film_side_gender_evidence_is_not_a_profile_site_confirmation(
    repo: Repository, evidence: str, confirmed: bool
) -> None:
    """角色名实体由 DMM 建、性别未知 -> 被影片侧依据推成女 -> 下次刮片: 它不能算「资料站证实的真人」(角色名保护依赖这一点)."""
    from amane.db.repos.facet_helpers import gender_source_label

    await repo.upsert_metadata(number="GS-1", actors=["RoleName"])
    actor = (await repo.get_actors_by_names(["RoleName"]))[0]
    assert actor.id is not None
    assert "RoleName" not in await repo.actor_gender_confirmed_names(["RoleName"])

    label = gender_source_label(evidence)
    assert label.startswith("film_side:") is (not confirmed)
    await repo.update_actor(actor.id, gender=ActorGender.FEMALE, field_sources={"gender": label})
    assert ("RoleName" in await repo.actor_gender_confirmed_names(["RoleName"])) is confirmed

    # 没加前缀的存量记录也按未证实看
    await repo.update_actor(actor.id, field_sources={"gender": evidence})
    assert ("RoleName" in await repo.actor_gender_confirmed_names(["RoleName"])) is confirmed

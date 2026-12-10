"""影片刮削写入时填 Actor.gender 空位, 不覆盖已有性别."""

from __future__ import annotations

from typing import TYPE_CHECKING

import pytest

from amane.db.models import Metadata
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


_ONLINE: dict[str, dict[str, object]] = {
    "dmm": {"actors": [{"name": "Actress", "gender": "unknown"}]},
    "javlibrary": {"actors": [{"name": "Actress", "gender": "female"}]},
    "local_nfo": {"actors": [{"name": "Actress"}, {"name": "Extra"}]},
}


async def _film(repo: Repository, number: str, actors: list[str], raw: dict[str, dict[str, object]]) -> Metadata:
    await repo.upsert_metadata(number=number, actors=actors, actor_genders={"Actress": ActorGender.FEMALE}, raw=raw)
    meta = await repo.get_metadata_by_number(number)
    assert meta is not None
    return meta


async def test_get_film_actor_genders_adds_unlisted_males(repo: Repository) -> None:
    """NFO 导入的未知性别者不在站点名单里时按男写出 (只作写出判断, 不改演员库); 性别已知的不动."""
    meta = await _film(repo, "FF-1", ["Actress", "Extra"], _ONLINE)
    genders = await repo.get_film_actor_genders(meta)
    assert genders["Extra"] is ActorGender.MALE
    assert genders["Actress"] is ActorGender.FEMALE
    assert (await repo.get_actor_genders(["Extra"]))["Extra"] is ActorGender.UNKNOWN


async def test_female_evidence_in_actor_library_blocks_inference(repo: Repository) -> None:
    """演员库里有三围, 或有只收女优站的快照, 或别名对到女性实体: 即使性别未知也不判男."""
    meta = await _film(repo, "FF-2", ["Actress", "Body", "Site", "OldName"], _ONLINE)
    by_name = {a.name: a for a in await repo.get_actors_by_names(["Body", "Site", "OldName"])}
    await repo.update_actor(by_name["Body"].id or 0, bust=88, cup="D")
    await repo.update_actor(by_name["Site"].id or 0, raw={"minnano": {"name": "Site"}})
    await repo.update_actor(by_name["OldName"].id or 0, gender=ActorGender.FEMALE)
    genders = await repo.get_film_actor_genders(meta)
    assert {n for n, g in genders.items() if g is ActorGender.MALE} == set()


async def test_old_and_new_stage_names_share_entity_via_alias(repo: Repository) -> None:
    """影片名单里新旧艺名并存、站点只列新名: 旧名是新名实体的别名, 不判男."""
    raw: dict[str, dict[str, object]] = {
        "dmm": {"actors": [{"name": "NewName", "gender": "unknown"}]},
        "local_nfo": {"actors": [{"name": "NewName"}, {"name": "OldName"}]},
    }
    await repo.upsert_metadata(number="FF-3", actors=["NewName(OldName)"], raw=raw)
    await repo.upsert_metadata(number="FF-4", actors=["NewName", "OldName"], raw=raw)
    meta = await repo.get_metadata_by_number("FF-4")
    assert meta is not None
    genders = await repo.get_film_actor_genders(meta)
    assert ActorGender.MALE not in genders.values()


async def test_get_films_actor_genders_is_batched(repo: Repository) -> None:
    a = await _film(repo, "FF-5", ["Actress", "Extra"], _ONLINE)
    b = await _film(repo, "FF-6", ["Actress"], _ONLINE)
    out = await repo.get_films_actor_genders([a, b])
    assert out[a.id or 0]["Extra"] is ActorGender.MALE
    assert "Extra" not in out[b.id or 0]

"""写出用性别表 (「只收女演员」): 只按正面证据判男, 女性证据一票否决, 不写回演员库 (Q17)."""

from __future__ import annotations

import json
from typing import TYPE_CHECKING

import pytest

from amane.db.models import Metadata
from amane.enums import ActorGender, TaskType
from tests.helpers import finish_task

if TYPE_CHECKING:
    from amane.db.repository import Repository

pytestmark = pytest.mark.asyncio

F, M, U = "female", "male", "unknown"
type Raw = dict[str, dict[str, object]]


def _raw(**sites: list[tuple[str, str]]) -> Raw:
    return {key: {"actors": [{"name": n, "gender": g} for n, g in items]} for key, items in sites.items()}


async def _film(repo: Repository, number: str, actors: list[str], raw: Raw) -> Metadata:
    await repo.upsert_metadata(number=number, actors=actors, raw=raw)
    meta = await repo.get_metadata_by_number(number)
    assert meta is not None
    return meta


async def _actor_id(repo: Repository, name: str) -> int:
    (actor,) = await repo.get_actors_by_names([name])
    assert actor.id is not None
    return actor.id


async def _males(repo: Repository, meta: Metadata) -> set[str]:
    return {n for n, g in (await repo.get_film_actor_genders(meta)).items() if g is ActorGender.MALE}


async def _nima_020(repo: Repository) -> Metadata:
    """NIMA-020 的实况: 女优只有 javlibrary 列出; 两位男优只在旧 NFO 名单里, 本片站点名单都没有他们."""
    return await _film(
        repo,
        "NIMA-020",
        ["弥生みづき", "松本ケン", "ニック"],
        _raw(javlibrary=[("弥生みづき", F)], dmm=[], local_nfo=[("松本ケン", U), ("ニック", U)]),
    )


async def test_nima_020_males_excluded_by_positive_evidence(repo: Repository) -> None:
    """ニック: 别的影片里 javdb 标男; 松本ケン: 演员资料 (avbase「男優」) 标男. 两人都判男, 演员库性别不改."""
    meta = await _nima_020(repo)
    await _film(repo, "JUR-247", ["木村玲衣"], _raw(javdb=[("木村玲衣", F), ("ニック", M)]))
    # 只在旧 NFO 里出现的名字不再自动建实体 (Q185): 实体要等有网上来源写了他; 这里另一部片的来源名单写了他 (性别未知, 不算证据).
    await _film(repo, "KEN-1", ["松本ケン"], _raw(javdb=[("松本ケン", U)]))
    await repo.update_actor(await _actor_id(repo, "松本ケン"), raw={"avbase": {"name": "松本ケン", "gender": M}})

    genders = await repo.get_film_actor_genders(meta)
    assert genders["松本ケン"] is ActorGender.MALE
    assert genders["ニック"] is ActorGender.MALE
    assert genders.get("弥生みづき") is not ActorGender.MALE
    # ニック 只在旧 NFO 名单里, 没有实体 (Q185), 所以库里查不到他的性别.
    assert (await repo.get_actor_genders(["松本ケン", "ニック"])) == {"松本ケン": ActorGender.UNKNOWN}
    evidence = await repo.actor_gender_evidence(["ニック", "松本ケン"])
    assert evidence["ニック"].male == {"javdb@JUR-247"}
    assert evidence["松本ケン"].male == {f"actor#{await _actor_id(repo, '松本ケン')}:avbase"}


async def test_no_evidence_means_kept(repo: Repository) -> None:
    """没被站点列出本身不是证据: 同一部片, 没有任何来源标男时两人照写."""
    meta = await _nima_020(repo)
    assert await _males(repo, meta) == set()


async def test_scraped_empty_actress_with_done_task_is_kept(repo: Repository) -> None:
    """北條麻妃: 资料抓过但什么都没抓到 (快照空)、抓取任务 DONE, 本片站点名单也没列她: 不排除."""
    meta = await _film(
        repo, "HJ-1", ["北條麻妃", "Other"], _raw(javlibrary=[("Other", F)], local_nfo=[("北條麻妃", U), ("Other", U)])
    )
    await _film(repo, "HJ-0", ["北條麻妃"], _raw(javdb=[("北條麻妃", U)]))  # 实体由另一部片的网上名单建出 (Q185)
    task = await repo.create_task(TaskType.ACTOR_SCRAPE, {"actor_id": await _actor_id(repo, "北條麻妃")})
    assert task.id is not None
    await finish_task(repo, task.id)
    assert await _males(repo, meta) == set()


async def test_stage_names_truncated_and_lead_only_lists_never_exclude(repo: Repository) -> None:
    """新旧艺名并存只列新名、javlibrary 十人截断、官网 / mgstage 只列主演: 都没有男性证据, 不排除.

    库里另有一位被 javdb 标男的人 (Guy), 确认判男只落在他身上.
    """
    await _film(repo, "X-0", ["A"], _raw(javdb=[("A", F), ("Guy", M)]))
    renamed = await _film(repo, "X-1", ["NewName", "OldName"], _raw(dmm=[("NewName", F)], javlibrary=[("NewName", F)]))
    ten = [f"N{i}" for i in range(10)]
    capped = await _film(repo, "X-2", [*ten, "Eleventh"], _raw(javlibrary=[(n, F) for n in ten]))
    lead = await _film(repo, "X-3", ["Lead", "Support", "Guy"], _raw(official=[("Lead", F)], mgstage=[("Lead", F)]))
    assert await _males(repo, renamed) == set()
    assert await _males(repo, capped) == set()
    assert await _males(repo, lead) == {"Guy"}


async def test_female_evidence_vetoes_male_label(repo: Repository) -> None:
    """某站标女与另一站标男冲突、演员库别名对到女性实体、有三围 / 只收女优站快照: 一律不排除."""
    await _film(repo, "C-1", ["A"], _raw(javdb=[("A", F), ("Mixed", M), ("Alias", M), ("Body", M), ("Site", M)]))
    await _film(repo, "C-2", ["Mixed"], _raw(dmm=[("Mixed", F)]))
    meta = await _film(repo, "C-3", ["Mixed", "Alias", "Body", "Site"], _raw())
    # Alias 是女性实体 Actress 的别名: 名字同时对到两行实体, 其中有女.
    await _film(repo, "C-4", ["Actress"], _raw())
    await repo.update_actor(await _actor_id(repo, "Actress"), gender=ActorGender.FEMALE, aliases=["Alias"])
    await repo.update_actor(await _actor_id(repo, "Body"), bust=88, cup="D")
    await repo.update_actor(await _actor_id(repo, "Site"), raw={"minnano": {"name": "Site"}})
    assert await _males(repo, meta) == set()


async def test_name_hitting_male_and_unknown_entities_is_not_male(repo: Repository) -> None:
    """名字同时对上两行实体 (一个标男、一个性别未知): 分不清是谁, 不判男."""
    meta = await _film(repo, "E-1", ["Dual"], _raw())
    await _film(repo, "E-2", ["Guy"], _raw())
    await repo.update_actor(await _actor_id(repo, "Guy"), gender=ActorGender.MALE, aliases=["Dual"])
    assert await _males(repo, meta) == set()
    # 对照: 名字只对上那个标男的实体时, 实体证据就够判男.
    solo = await _film(repo, "E-3", ["Guy2"], _raw())
    await repo.update_actor(await _actor_id(repo, "Guy2"), raw={"avbase": {"name": "Guy2", "gender": M}})
    assert await _males(repo, solo) == {"Guy2"}


async def test_profile_snapshot_female_vetoes(repo: Repository) -> None:
    """演员资料快照标女 (如 wikipedia): 别的影片里 javdb 标男也不判男."""
    await _film(repo, "P-1", ["A"], _raw(javdb=[("A", F), ("Wiki", M)]))
    meta = await _film(repo, "P-2", ["Wiki"], _raw())
    await repo.update_actor(await _actor_id(repo, "Wiki"), raw={"wikipedia": {"name": "Wiki", "gender": F}})
    assert await _males(repo, meta) == set()


async def test_local_nfo_male_label_does_not_count(repo: Repository) -> None:
    """旧 NFO 导入的名单不是来源: 其中的男性标注不算证据."""
    meta = await _film(repo, "L-1", ["A", "X"], _raw(local_nfo=[("A", F), ("X", M)]))
    assert await _males(repo, meta) == set()


async def test_female_label_on_entity_alias_vetoes(repo: Repository) -> None:
    """站点用旧艺名标女, 影片名单用新名 (演员库里旧名是新名的别名), 新名被 javdb 标男: 不排除."""
    await _film(repo, "V-1", ["A"], _raw(javdb=[("A", F), ("NewName", M)]))
    await _film(repo, "V-2", ["OldName"], _raw(dmm=[("OldName", F)]))
    meta = await _film(repo, "V-3", ["NewName"], _raw())
    await repo.update_actor(await _actor_id(repo, "NewName"), aliases=["OldName"])
    assert await _males(repo, meta) == set()


async def test_snapshot_without_any_female_does_not_count(repo: Repository) -> None:
    """javdb 改版时整栏会被标成男: 一个女性都没标的快照, 男性标注不作数."""
    meta = await _film(repo, "J-1", ["A", "B"], _raw(javdb=[("A", M), ("B", M)]))
    assert await _males(repo, meta) == set()
    await _film(repo, "J-2", ["C"], _raw(javdb=[("C", F), ("B", M)]))
    assert await _males(repo, meta) == {"B"}


async def test_width_variants_and_unescaped_json(repo: Repository) -> None:
    """名字全半角不同也对得上; 库里 raw 是未转义的原文 JSON (旧迁移写的) 时也查得到."""
    meta = await _film(repo, "W-1", ["Ｎｉｃｋ　Ｊｒ"], _raw())
    other = await _film(repo, "W-2", ["A"], _raw(javdb=[("A", F), ("Nick Jr", M)]))
    assert await _males(repo, meta) == {"Ｎｉｃｋ　Ｊｒ"}

    await _film(repo, "W-3", ["ニック"], _raw())
    raw = json.dumps(_raw(javdb=[("A", F), ("ニック", M)]), ensure_ascii=False)
    async with repo._session() as session:
        conn = await session.connection()
        await conn.exec_driver_sql("UPDATE metadata SET raw = ? WHERE id = ?", (raw, other.id))
        await session.commit()
    meta3 = await repo.get_metadata_by_number("W-3")
    assert meta3 is not None
    assert await _males(repo, meta3) == {"ニック"}


async def test_batch_matches_single_and_large_batches_scan_all(repo: Repository) -> None:
    """批量版与逐部单算一致; 名字多到不做子串粗筛时 (整库读出) 结果不变."""
    await _film(repo, "B-0", ["A"], _raw(javdb=[("A", F), ("Guy", M)]))
    a = await _film(repo, "B-1", ["A", "Guy"], _raw())
    many = [f"Unknown{i:03d}" for i in range(140)]
    b = await _film(repo, "B-2", [*many, "Guy"], _raw())
    out = await repo.get_films_actor_genders([a, b])
    assert out[a.id or 0] == await repo.get_film_actor_genders(a)
    assert out[a.id or 0]["Guy"] is ActorGender.MALE
    assert {n for n, g in out[b.id or 0].items() if g is ActorGender.MALE} == {"Guy"}

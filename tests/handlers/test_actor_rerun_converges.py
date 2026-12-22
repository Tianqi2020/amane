"""(fork, 用户 12-21 第 2 轮) 离线重算两遍结果一样: 判定不读上一遍写进库里的别名 / 对方的判定, 第二遍没有任何变化."""

from __future__ import annotations

from typing import TYPE_CHECKING

import pytest

from amane.crawlers.actor import ActorMetadata
from amane.enums import ActorGender, SiteName
from amane.handlers.models import ActorScrapePayload
from tests.handlers.test_actor_identity_recheck import _actor, _Crawler, _Factory, _hot, _run

if TYPE_CHECKING:
    from amane.db.repository import Repository

pytestmark = pytest.mark.asyncio(loop_scope="function")


async def _state(repo: Repository, ids: list[int]) -> dict[int, object]:
    out: dict[int, object] = {}
    for actor_id in ids:
        actor = await repo.get_actor(actor_id)
        assert actor is not None
        records = sorted(
            (r.site, str(r.status), str(r.evidence)) for r in await repo.list_actor_identity_records(actor_id)
        )
        out[actor_id] = (
            sorted(await repo.get_actor_aliases(actor_id)),
            dict(actor.provider_ids or {}),
            actor.birthday,
            records,
        )
    return out


async def test_second_offline_pass_changes_nothing(repo: Repository) -> None:
    first = await _actor(repo, "新名あい", "RN-001", gender=ActorGender.FEMALE)
    second = await _actor(repo, "乙野みく", "RN-101", gender=ActorGender.FEMALE)
    await repo.upsert_metadata(number="RN-002", actors=["新名あい"], release="2020-03-01")
    await repo.upsert_metadata(number="RN-003", actors=["新名あい", "乙野みく"], release="2020-04-01")
    shared = {"javdatabase": "hasegawa-miku"}
    pages_first = {
        "minnano": ActorMetadata(name="新名あい", aliases=["しんめいあい", "Shinmei Ai", "旧名あいり"]),
        "sougouwiki": ActorMetadata(
            name="旧名あいり", aliases=["新名あい", "別名一子"], film_numbers=["RN-001", "RN-002", "RN-003", "XX-1"]
        ),
        "javdatabase": ActorMetadata(name="長谷川みく", film_numbers=["ZZ-1"], provider_ids=shared),
    }
    pages_second = {
        "minnano": ActorMetadata(name="乙野みく", aliases=["おつのみく"], film_numbers=[]),
        "javdatabase": ActorMetadata(name="長谷川みく", film_numbers=["ZZ-1"], provider_ids=shared),
    }
    sites = (SiteName.MINNANO, SiteName.SOUGOUWIKI, SiteName.JAVDATABASE)
    hot = _hot(*sites)
    for actor_id, pages in ((first, pages_first), (second, pages_second)):
        factory = _Factory({site: _Crawler(meta) for site, meta in pages.items()})
        await _run(repo, factory, hot, ActorScrapePayload(actor_id=actor_id))
    offline = _Factory({})
    for actor_id in (first, second):
        await _run(repo, offline, hot, ActorScrapePayload(actor_id=actor_id, offline=True))
    once = await _state(repo, [first, second])
    for actor_id in (second, first):  # 顺序反过来也一样
        await _run(repo, offline, hot, ActorScrapePayload(actor_id=actor_id, offline=True))
    assert await _state(repo, [first, second]) == once
    aliases = once[first][0]  # type: ignore[index]
    assert {"旧名あいり", "しんめいあい", "Shinmei Ai", "別名一子"} <= set(aliases)
    # 两人都没有作品证据的同一外部页: 两边都不用, 编号谁也不写
    assert "javdatabase" not in once[first][1] and "javdatabase" not in once[second][1]  # type: ignore[index]


async def test_only_other_peoples_names_are_handed_to_withdrawal(repo: Repository) -> None:
    """重复写法 (罗马字词序不同)、与展示名同键的只是这次不重复写, 不交给回撤; 另一位的展示名才交."""
    from unittest.mock import AsyncMock, MagicMock

    from amane.handlers.actor_scrape import ActorScrapeHandler

    me = await _actor(repo, "永瀬さとみ", "DK-1", gender=ActorGender.FEMALE)
    await _actor(repo, "別の女優", "DK-2", gender=ActorGender.FEMALE)
    actor = await repo.get_actor(me)
    assert actor is not None
    handler = ActorScrapeHandler(repo, _Factory({}), AsyncMock(), _hot(SiteName.MINNANO), web_client=None)
    kept, blocked = await handler._clean_aliases(
        actor, ["Nagase Satomi", "Satomi Nagase", "永瀬さとみ", "別の女優"], MagicMock()
    )
    assert kept == ["Nagase Satomi"]
    assert blocked == ["別の女優"]


async def test_rename_during_a_pass_is_rechecked_in_the_same_pass(repo: Repository) -> None:
    """这一遍里按最新艺名改了展示名: 当场按新名字重核, 第二遍没有变化."""
    actor_id = await _actor(repo, "旧名あいり", "RN-201", gender=ActorGender.FEMALE)
    await repo.upsert_metadata(
        number="RN-202",
        actors=["旧名あいり"],
        release="2021-03-01",
        raw={"javdb": {"actors": [{"name": "新名みさき"}]}},
    )
    page = ActorMetadata(name="新名みさき", current_name="新名みさき", aliases=["旧名あいり"], film_numbers=["RN-201"])
    minnano = ActorMetadata(name="新名みさき", aliases=["旧名あいり"])
    hot = _hot(SiteName.SOUGOUWIKI, SiteName.MINNANO)
    factory = _Factory({"sougouwiki": _Crawler(page), "minnano": _Crawler(minnano)})
    await _run(repo, factory, hot, ActorScrapePayload(actor_id=actor_id))
    renamed = await repo.get_actor(actor_id)
    assert renamed is not None and renamed.name == "新名みさき"
    once = await _state(repo, [actor_id])
    await _run(repo, _Factory({}), hot, ActorScrapePayload(actor_id=actor_id, offline=True))
    assert await _state(repo, [actor_id]) == once


async def test_costar_names_come_from_her_own_snapshots(repo: Repository) -> None:
    """同片另一位的旧名只在她自己的快照里、还没写成别名: 也认得出是她那一格, 不算成这位的署名."""
    me = await _actor(repo, "甲野花子", "CS-1", gender=ActorGender.FEMALE)
    other = await _actor(repo, "乙野桃子", "CS-2", gender=ActorGender.FEMALE)
    await repo.upsert_metadata(
        number="CS-3",
        actors=["甲野花子", "乙野桃子"],
        raw={"javdb": {"actors": [{"name": "甲野花子"}, {"name": "丙野旧名"}]}},
    )
    costar = await repo.get_actor(other)
    assert costar is not None
    costar.raw = {"minnano": {"name": "乙野桃子", "aliases": ["丙野旧名"]}}
    await repo.save_actor(costar)
    assert (await repo.get_actor_film_refs(me)).cast_hits == ()
    costar.raw = {"minnano": {"name": "別人", "aliases": ["丙野旧名"]}}  # 没提到她展示名的快照不取
    await repo.save_actor(costar)
    assert [key for key, _ in (await repo.get_actor_film_refs(me)).cast_hits] == ["丙野旧名"]


async def test_costar_alias_written_later_does_not_change_the_verdict(repo: Repository) -> None:
    """页面别名里有同片另一位的旧名, 她的快照里有、这一遍才写成别名: 处理她之前之后, 这位的判定 (含佐证片数) 一样."""
    me = await _actor(repo, "月島花子", "CA-11", gender=ActorGender.FEMALE)
    other = await _actor(repo, "月宮春子", "CA-12", gender=ActorGender.FEMALE)
    raw = {"javbus": {"actors": [{"name": "小川桃子"}, {"name": "月宮春子"}]}}
    await repo.upsert_metadata(number="CA-13", actors=["月島花子", "月宮春子"], raw=raw)
    await repo.upsert_metadata(number="CA-14", actors=["月島花子"], raw={"javbus": {"actors": [{"name": "小川桃子"}]}})
    hot = _hot(SiteName.MINNANO)
    mine = ActorMetadata(name="小川桃子", aliases=["月島花子", "横田まり子"], film_numbers=["ZZ-9"])
    hers = ActorMetadata(name="月宮春子", aliases=["横田まり子"])
    costar = await repo.get_actor(other)
    assert costar is not None
    costar.raw = {"minnano": hers.model_dump(exclude_none=False)}
    await repo.save_actor(costar)
    await _run(repo, _Factory({"minnano": _Crawler(mine)}), hot, ActorScrapePayload(actor_id=me))
    await _run(repo, _Factory({}), hot, ActorScrapePayload(actor_id=me, offline=True))
    [before] = await repo.list_actor_identity_records(me)
    await _run(repo, _Factory({}), hot, ActorScrapePayload(actor_id=other, offline=True))
    assert "横田まり子" in await repo.get_actor_aliases(other)
    await _run(repo, _Factory({}), hot, ActorScrapePayload(actor_id=me, offline=True))
    [after] = await repo.list_actor_identity_records(me)
    assert (after.status, after.common_films, after.detail) == (before.status, before.common_films, before.detail)

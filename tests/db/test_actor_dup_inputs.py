"""``list_actor_dup_inputs`` 的取数路径 (台账 Q185): 站点 id、页面名与别名、身份核对状态都走真实的仓库查询, 再交给判定函数."""

from __future__ import annotations

from typing import TYPE_CHECKING

import pytest
from sqlmodel import select

from amane.aggregate.actor_dup import ActorDupInput, Verdict, judge_actor_duplicates
from amane.db.models import Actor, ActorIdentityRecord, ActorSiteId

if TYPE_CHECKING:
    from amane.db.repository import Repository

pytestmark = pytest.mark.asyncio

MINNANO = "https://www.minnano-av.com/actress100.html"


async def _actor(
    repo: Repository, name: str, raw: dict[str, dict[str, object]], aliases: list[str] | None = None
) -> int:
    await repo.upsert_metadata(f"{name}-1", actors=[name])
    [actor] = await repo.get_actors_by_names([name])
    assert actor.id is not None
    await repo.update_actor(actor.id, raw=raw, aliases=aliases or [])
    return actor.id


def _snap(name: str, **ids: str) -> dict[str, object]:
    return {"name": name, "provider_ids": dict(ids)}


async def _inputs(repo: Repository) -> dict[str, ActorDupInput]:
    return {item.name: item for item in await repo.list_actor_dup_inputs()}


async def _verdict(repo: Repository) -> Verdict:
    [group] = judge_actor_duplicates(list((await _inputs(repo)).values()))
    return group.verdict


async def test_theporndb_links_do_not_become_a_wikipedia_vote(repo: Repository) -> None:
    """theporndb 的快照带着 twitter / wikidata, wikipedia 快照里没有: 这些只算 theporndb 一票, 凑不成强证据."""
    links = {"theporndb": "u1", "twitter": "https://twitter.com/foo", "wikidata": "https://www.wikidata.org/wiki/Q1"}
    for name in ("测试甲", "测试乙"):
        await _actor(repo, name, {"theporndb": _snap(name, **links)})
    items = await _inputs(repo)
    assert items["测试甲"].site_ids == {"theporndb": links}
    assert "wikipedia" not in items["测试甲"].site_ids
    assert await _verdict(repo) is Verdict.WEAK


async def test_two_independent_sites_make_strong_evidence(repo: Repository) -> None:
    """对照: 两个爬虫站各自给出一致的 id (其中一个是锚点站), 取数后判为强证据."""
    for name in ("测试甲", "测试乙"):
        await _actor(repo, name, {"minnano": _snap(name, minnano=MINNANO), "avbase": _snap(name, avbase="55")})
    assert await _verdict(repo) is Verdict.STRONG


async def test_foreign_identity_record_site_does_not_vote(repo: Repository) -> None:
    """身份核对记录 status=foreign 的站不计票; 其余的 (accepted、没有记录) 照常."""
    ids = {}
    for name in ("测试甲", "测试乙"):
        ids[name] = await _actor(
            repo, name, {"minnano": _snap(name, minnano=MINNANO), "avbase": _snap(name, avbase="55")}
        )
    assert await _verdict(repo) is Verdict.STRONG
    async with repo._write_session() as session:
        session.add(ActorIdentityRecord(actor_id=ids["测试乙"], site="minnano", evidence="foreign", status="foreign"))
        session.add(ActorIdentityRecord(actor_id=ids["测试甲"], site="avbase", evidence="confirmed", status="accepted"))
        await session.commit()
    items = await _inputs(repo)
    assert items["测试乙"].identity_failed_sites == frozenset({"minnano"})
    assert items["测试甲"].identity_failed_sites == frozenset()
    assert await _verdict(repo) is Verdict.WEAK  # 剩下 avbase 一个站, 且不是锚点


async def test_page_aliases_come_from_the_raw_snapshot_not_the_actor_aliases(repo: Repository) -> None:
    """页面别名取自 ``raw[站].aliases``; 实体自己的 ``ActorAlias`` 是另一回事, 不能顶替页面上的别名."""
    await _actor(
        repo,
        "测试甲",
        {"minnano": {**_snap("别的人", minnano=MINNANO), "aliases": ["页面别名"]}},
        aliases=["实体别名"],
    )
    item = (await _inputs(repo))["测试甲"]
    assert item.page_aliases == {"minnano": ("页面别名",)}
    assert item.page_names == {"minnano": "别的人"}
    assert item.aliases == ("实体别名",)


async def test_entity_alias_does_not_make_the_page_name_match(repo: Repository) -> None:
    """页面主名是别人: 展示名只在实体自己的别名里, 页面上没有, 这一站的票不算; 页面别名里有才算."""
    for name in ("测试甲", "测试乙"):
        await _actor(
            repo,
            name,
            {"minnano": _snap("别的人", minnano=MINNANO), "avbase": _snap(name, avbase="55")},
            aliases=[name + "别名", "别的人"],
        )
    assert await _verdict(repo) is Verdict.WEAK
    async with repo._write_session() as session:
        for actor in (await session.exec(select(Actor))).all():
            actor.raw = {**actor.raw, "minnano": {**actor.raw["minnano"], "aliases": [actor.name]}}
            session.add(actor)
        await session.commit()
    assert await _verdict(repo) is Verdict.STRONG


async def test_only_dmm_own_actress_ids_count_as_dmm_ids(repo: Repository) -> None:
    """影片署名里的女优编号只认 dmm 自己给的; r18dev 的编号不在 dmm 缺时顶替 (两者对应未逐一核对)."""
    first = await _actor(repo, "测试甲", {})
    second = await _actor(repo, "测试乙", {})
    async with repo._write_session() as session:
        session.add(ActorSiteId(actor_id=first, site="dmm", site_person_id="1001", name="x"))
        session.add(ActorSiteId(actor_id=second, site="r18dev", site_person_id="1001", name="x"))
        await session.commit()
    items = await _inputs(repo)
    assert items["测试甲"].site_ids == {"dmm": {"dmm": "1001"}}
    assert items["测试乙"].site_ids == {}


@pytest.mark.parametrize(("web_lists_both", "overlap"), [(False, False), (True, True)], ids=["nfo-only", "web-too"])
async def test_q548_nfo_only_films_are_not_overlap_through_the_loader(
    repo: Repository, web_lists_both: bool, overlap: bool
) -> None:
    """(fork, Q548) 走 ``list_actor_dup_inputs``: 只靠旧 NFO 挂上的共同作品不算「有作品重合」, 网上来源也署着她的照算."""
    from amane.aggregate.actor_dup import one_char_candidates

    one, other = "春野さくら", "春野さくや"
    await repo.upsert_metadata("Q548-A", actors=[one])
    web = [{"name": one}, {"name": other}] if web_lists_both else [{"name": other}]
    await repo.upsert_metadata(
        "Q548-B",
        actors=[one, other],
        raw={
            "local_nfo": {"number": "Q548-B", "actors": [{"name": one}]},
            "dmm": {"number": "Q548-B", "actors": web},
        },
    )
    found = one_char_candidates(await repo.list_actor_dup_inputs())
    assert bool(found) is overlap, found

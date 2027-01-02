"""(fork, 用户 12-21 第 2 轮) 离线重算两遍结果一样: 判定不读上一遍写进库里的别名 / 对方的判定, 第二遍没有任何变化."""

from __future__ import annotations

from typing import TYPE_CHECKING

import pytest
from sqlmodel import col, select

from amane.crawlers.actor import ActorMetadata
from amane.db.models import FacetDedupStatus, FacetKind, Task, TaskStatus, TaskType
from amane.enums import ActorGender, SiteName
from amane.handlers.actor_scrape import ActorScrapeHandler
from amane.handlers.models import ActorScrapePayload
from amane.handlers.protocol import FollowupTask, TaskResult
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


async def queued_rechecks(repo: Repository) -> list[dict[str, object]]:
    """排着的「连带重核」任务的载荷."""
    async with repo._session() as session:
        rows = (await session.exec(select(Task).where(col(Task.status) == TaskStatus.QUEUED))).all()
    return [dict(t.payload) for t in rows if t.type == TaskType.ACTOR_SCRAPE and t.payload.get("recheck")]


async def drain_rechecks(repo: Repository, handler: ActorScrapeHandler) -> list[int]:
    """像调度那样把连带重核跑完 (层数有上限, 一定会停); 返回依次跑过的演员."""
    ran: list[int] = []
    while True:
        async with repo._write_session() as session:
            rows = (await session.exec(select(Task).where(col(Task.status) == TaskStatus.QUEUED))).all()
            task = next((t for t in rows if t.type == TaskType.ACTOR_SCRAPE and t.payload.get("recheck")), None)
            if task is None:
                return ran
            payload = ActorScrapePayload.model_validate(task.payload)
            task.status = TaskStatus.DONE
            session.add(task)
            await session.commit()
        ran.append(payload.actor_id)
        assert (await handler.handle(payload)).success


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
        raw={site: {"actors": [{"name": "甲野花子"}, {"name": "丙野旧名"}]} for site in ("javdb", "javbus")},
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
    raw: dict[str, dict[str, object]] = {"javbus": {"actors": [{"name": "小川桃子"}, {"name": "月宮春子"}]}}
    await repo.upsert_metadata(number="CA-13", actors=["月島花子", "月宮春子"], raw=raw)
    apart: dict[str, dict[str, object]] = {
        "javbus": {"actors": [{"name": "小川桃子"}]},
        "javdb": {"actors": [{"name": "月島花子"}]},
    }
    await repo.upsert_metadata(number="CA-14", actors=["月島花子"], raw=apart)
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


async def test_withdrawn_birthday_is_settled_in_the_same_pass(repo: Repository) -> None:
    """库里生日来自这次判为不可信的站, 可信站给的是占位生日: 回撤后当场重核, 写降了精度的值, 第二遍没有变化."""
    from amane.aggregate.birthday_precision import KIND_MONTH_DAY, PlaceholderEntry

    actor_id = await _actor(repo, "河野花子", "WB-1", gender=ActorGender.FEMALE)
    actor = await repo.get_actor(actor_id)
    assert actor is not None
    good = ActorMetadata(name="河野花子", film_numbers=["WB-1"], birthday="1997-11-30")
    wrong = ActorMetadata(name="別人桃子", aliases=["河野花子"], film_numbers=["ZZ-1"], birthday="1995-09-20")
    actor.raw = {"avbase": good.model_dump(exclude_none=False), "minnano": wrong.model_dump(exclude_none=False)}
    actor.birthday = "1995-09-20"
    actor.field_sources = {"birthday": "minnano"}
    await repo.save_actor(actor)
    await repo.replace_birthday_placeholders([PlaceholderEntry("avbase", KIND_MONTH_DAY, "11-30", 99, 1000, 5.0)])
    hot = _hot(SiteName.AVBASE, SiteName.MINNANO)
    await _run(repo, _Factory({}), hot, ActorScrapePayload(actor_id=actor_id, offline=True))
    once = await _state(repo, [actor_id])
    assert once[actor_id][2] == "1997-00-00"  # type: ignore[index]
    await _run(repo, _Factory({}), hot, ActorScrapePayload(actor_id=actor_id, offline=True))
    assert await _state(repo, [actor_id]) == once


async def test_pending_partner_is_rechecked_when_verdicts_change(repo: Repository) -> None:
    """与她同在「可能同一人」待审里的另一位先处理过: 她的判定变了就给那一位排离线重算; 判定没变不排."""
    from unittest.mock import AsyncMock

    from amane.db.models import FacetDedupSource, FacetKind
    from amane.db.repos.facet_dedup_reviews import FacetGroupDraft

    me = await _actor(repo, "甲野花子", "PP-1", gender=ActorGender.FEMALE)
    other = await _actor(repo, "乙野桃子", "PP-2", gender=ActorGender.FEMALE)
    for actor_id, name, film in ((me, "甲野花子", "PP-1"), (other, "乙野桃子", "PP-2")):
        actor = await repo.get_actor(actor_id)
        assert actor is not None
        actor.raw = {"minnano": ActorMetadata(name=name, film_numbers=[film]).model_dump(exclude_none=False)}
        await repo.save_actor(actor)
    await repo.add_pending_facet_dedup(
        FacetGroupDraft(
            kind=FacetKind.ACTOR,
            names=["甲野花子", "乙野桃子"],
            suggested_canonical="甲野花子",
            reason="x",
            source=FacetDedupSource.SITE_ID,
        )
    )
    handler = ActorScrapeHandler(repo, _Factory({}), AsyncMock(), _hot(SiteName.MINNANO), web_client=None)
    assert (await handler.handle(ActorScrapePayload(actor_id=me, offline=True))).success
    assert [(p["actor_id"], p["recheck"]) for p in await queued_rechecks(repo)] == [(other, 1)]
    assert not await repo.list_actor_identity_records(other)  # 不在本任务里刮别人
    await drain_rechecks(repo, handler)
    assert await repo.list_actor_identity_records(other)
    assert (await handler.handle(ActorScrapePayload(actor_id=me, offline=True))).success
    assert await queued_rechecks(repo) == []


async def test_page_listing_two_costars_does_not_blur_them(repo: Repository) -> None:
    """同一份名单里分两格列着的两位, 被核对的那一页却把两人都列成别名: 两人仍是不同的人, 这部片不算证据, 也不据此改名."""
    raw: dict[str, dict[str, object]] = {"avbase": {"actors": [{"name": "若菜まゆみ"}, {"name": "長谷川りせ"}]}}
    await repo.upsert_metadata(number="TW-1", actors=["若菜まゆみ", "長谷川りせ"], raw=raw)
    [me] = await repo.get_actors_by_names(["若菜まゆみ"])
    [other] = await repo.get_actors_by_names(["長谷川りせ"])
    page = ActorMetadata(
        name="石原のぞみ",
        current_name="石原のぞみ",
        aliases=["若菜まゆみ", "長谷川りせ"],
        film_numbers=["TW-1", "ZZ-1"],
    )
    for actor in (me, other):  # 两人都存着这一页的快照
        actor.gender = ActorGender.FEMALE
        actor.raw = {"sougouwiki": page.model_dump(exclude_none=False)}
        await repo.save_actor(actor)
    assert me.id is not None and other.id is not None
    refs = await repo.get_actor_film_refs(me.id, [other.id])
    assert refs.shared_only
    await _run(repo, _Factory({}), _hot(SiteName.SOUGOUWIKI), ActorScrapePayload(actor_id=me.id, offline=True))
    after = await repo.get_actor(me.id)
    assert after is not None and after.name == "若菜まゆみ"
    # 另一位自己的页面 (主名就是她的展示名): 不因同片那位的快照里也写着她的名字就判成那位的
    own = ActorMetadata(name="長谷川りせ", film_numbers=["TW-1"])
    other.raw = {"avbase": own.model_dump(exclude_none=False)}
    await repo.save_actor(other)
    await _run(repo, _Factory({}), _hot(SiteName.AVBASE), ActorScrapePayload(actor_id=other.id, offline=True))
    records = {r.site: r.status for r in await repo.list_actor_identity_records(other.id)}
    assert records["avbase"] == "accepted"


async def test_merge_during_a_recheck_is_rechecked_again(repo: Repository) -> None:
    """改名后的当场重核里又并入了另一位: 按合并后的影片再核一次, 不留到下一遍."""
    from unittest.mock import AsyncMock

    me = await _actor(repo, "甲野花子", "PQ-1", gender=ActorGender.FEMALE)
    handler = ActorScrapeHandler(repo, _Factory({}), AsyncMock(), _hot(SiteName.MINNANO), web_client=None)
    films = {"PQ-1"}
    calls: list[int] = []

    async def scrape(payload: ActorScrapePayload) -> TaskResult:
        calls.append(payload.actor_id)
        if len(calls) <= 2:  # 第一次与第一次重核各并入一位
            films.add(f"PQ-{len(calls) + 1}")
        return TaskResult(success=True)

    handler._scrape = scrape  # type: ignore[method-assign]
    repo.get_actor_film_numbers = AsyncMock(side_effect=lambda _id: sorted(films))  # type: ignore[method-assign]
    await handler._scrape_settled(ActorScrapePayload(actor_id=me, offline=True))
    assert calls == [me, me, me]


@pytest.mark.parametrize(("site", "blocked"), [("wikipedia", False), ("minnano", True)])
async def test_generic_alias_is_compared_with_snapshot_birthdays(repo: Repository, site: str, blocked: bool) -> None:
    """通用名恰是另一位的展示名: 只看那位快照里自己页面的生日 (维基类不算), 不看库里现值 (同一遍里会变, 结果随顺序变)."""
    from types import SimpleNamespace
    from unittest.mock import AsyncMock, MagicMock

    me = await _actor(repo, "甲野花子", "PQ-1", gender=ActorGender.FEMALE)
    other = await _actor(repo, "RIN", "PQ-2", gender=ActorGender.FEMALE)
    handler = ActorScrapeHandler(repo, _Factory({}), AsyncMock(), _hot(SiteName.MINNANO), web_client=None)
    resolution = SimpleNamespace(verified_names=(), strong_birth_year=1990, far_birthday_names=frozenset())
    for stored in ("2004-10-13", None):
        row = await repo.get_actor(other)
        assert row is not None
        row.birthday, row.raw = stored, {site: {"name": "RIN", "birthday": "2004-10-13"}}
        await repo.save_actor(row)
        actor = await repo.get_actor(me)
        assert actor is not None
        kept, dropped = await handler._clean_aliases(actor, ["RIN"], MagicMock(), resolution)  # type: ignore[arg-type]
        assert (kept, dropped) == (([], ["RIN"]) if blocked else (["RIN"], []))


async def test_recheck_keeps_the_nfo_sync_of_the_original_task(repo: Repository) -> None:
    """用户发起的刮削要同步 NFO: 当场重核时照样传下去."""
    from unittest.mock import AsyncMock

    me = await _actor(repo, "甲野花子", "PQ-1", gender=ActorGender.FEMALE)
    handler = ActorScrapeHandler(repo, _Factory({}), AsyncMock(), _hot(SiteName.MINNANO), web_client=None)
    films = {"PQ-1"}
    seen: list[bool] = []

    async def scrape(payload: ActorScrapePayload) -> TaskResult:
        seen.append(payload.sync_nfo)
        films.add("PQ-2")
        return TaskResult(success=True)

    handler._scrape = scrape  # type: ignore[method-assign]
    repo.get_actor_film_numbers = AsyncMock(side_effect=lambda _id: sorted(films))  # type: ignore[method-assign]
    await handler._scrape_settled(ActorScrapePayload(actor_id=me, sync_nfo=True))
    assert seen == [True, True]


@pytest.mark.parametrize(
    ("page", "separate", "mixed"),
    [
        pytest.param({}, True, True, id="作品表里两人的片都有"),
        pytest.param({}, False, False, id="别的站没给另一位立页"),
        pytest.param({"film_numbers": ["A-1", "A-2", "A-3", "B-1"]}, True, False, id="另一位独有的片只有一部"),
        pytest.param({"film_numbers": ["A-1", "A-2", "A-3"]}, True, False, id="只有她的片"),
        pytest.param({"name": "甲野華子", "aliases": ["甲野花子", "別名一子"]}, True, False, id="主名不是另一位的"),
    ],
)
async def test_page_holding_two_people_is_not_used(
    repo: Repository, page: dict[str, object], separate: bool, mixed: bool
) -> None:
    """一个站把两人并成一页: 整页不用, 只有它列过的名字不留在她的别名里; 缺一条依据就照旧用.
    第一次刮削 (快照还没存库) 与之后的离线重算结论一样."""
    me = await _actor(repo, "甲野花子", "MP-1", gender=ActorGender.FEMALE)
    other = await _actor(repo, "乙野みく", "MP-2", gender=ActorGender.FEMALE)
    merged = ActorMetadata(
        name="別名一子",
        aliases=["乙野みく", "甲野花子"],
        film_numbers=["A-1", "A-2", "A-3", "MP-2", "B-1"],
        provider_ids={"javdb": "mm1"},
    ).model_copy(update=page)
    pages_me = {
        "avbase": ActorMetadata(
            name="甲野花子", film_numbers=["MP-1", "A-1", "A-2", "A-3"], provider_ids={"avbase": "1"}
        ),
        "minnano": ActorMetadata(name="甲野花子", provider_ids={"minnano": "11"}),
        "javstash": ActorMetadata(name="甲野花子", provider_ids={"javstash": "a1"}),
        "javdb": merged,
    }
    old = ["別名一子"]
    pages_other = {
        "avbase": ActorMetadata(
            name="乙野みく", aliases=old, film_numbers=["MP-2", "B-1", "B-2"], provider_ids={"avbase": "2"}
        ),
        "minnano": ActorMetadata(name="乙野みく", aliases=old, provider_ids={"minnano": "22"}),
        "javstash": ActorMetadata(name="乙野みく", aliases=old, provider_ids={"javstash": "b2"}),
    }
    await repo.add_actor_alias(me, "別名一子")  # 旧规则下写进来的
    hot = _hot(SiteName.AVBASE, SiteName.MINNANO, SiteName.JAVSTASH, SiteName.JAVDB)
    for actor_id, pages in ((other, pages_other if separate else {}), (me, pages_me)):
        factory = _Factory({site: _Crawler(meta) for site, meta in pages.items()})
        await _run(repo, factory, hot, ActorScrapePayload(actor_id=actor_id))
    once = await _state(repo, [me, other])
    records = {r.site: r for r in await repo.list_actor_identity_records(me)}
    aliases = await repo.get_actor_aliases(me)
    assert records["avbase"].status == "accepted"
    if mixed:
        assert records["javdb"].status == "unused" and records["javdb"].detail["two_people"] == "乙野みく"
        assert not {"別名一子", "乙野みく"} & set(aliases)
    else:
        assert records["javdb"].status == "accepted" and "別名一子" in aliases
    for actor_id in (me, other):
        await _run(repo, _Factory({}), hot, ActorScrapePayload(actor_id=actor_id, offline=True))
    assert await _state(repo, [me, other]) == once


def _follow(kind: TaskType, key: str) -> FollowupTask:
    return FollowupTask(key=key, task_type=kind, payload={})


async def test_followups_of_the_recheck_after_a_rename_are_returned(repo: Repository) -> None:
    """改名后页面才被采信、当场重核排出翻译: 并进返回值, 同键只一条; 有翻译就不另排直接推送."""
    from types import SimpleNamespace
    from unittest.mock import AsyncMock

    me = await _actor(repo, "甲野花子", "PQ-1", gender=ActorGender.FEMALE)
    handler = ActorScrapeHandler(repo, _Factory({}), AsyncMock(), _hot(SiteName.MINNANO), web_client=None)
    push = _follow(TaskType.ACTOR_PUSH, f"actor-push:{me}")
    translate = _follow(TaskType.ACTOR_OVERVIEW_TRANSLATE, f"actor-overview-translate:{me}")

    async def scrape(payload: ActorScrapePayload) -> TaskResult:
        if payload.offline:
            return TaskResult(success=True, followups=[translate, push])
        return TaskResult(success=True, followups=[push])

    handler._scrape = scrape  # type: ignore[method-assign]
    # Q419: 性别直接读属性 (真实条目总有), 替身要带上
    names = [
        SimpleNamespace(name=n, gender=ActorGender.FEMALE) for n in ("甲野花子", "乙野花子")
    ]  # 刮削前 / 后的展示名
    repo.get_actor = AsyncMock(side_effect=[*names, names[1]])  # type: ignore[method-assign]
    result = await handler._scrape_settled(ActorScrapePayload(actor_id=me))
    assert [f.key for f in result.followups] == [translate.key]


@pytest.mark.parametrize("success", [True, False])
async def test_followups_of_the_split_off_actor_are_returned(repo: Repository, success: bool) -> None:
    """拆出的新条目当场重核排出的后续任务一样带回; 本人这次刮削失败时也照建."""
    from unittest.mock import AsyncMock

    me = await _actor(repo, "甲野花子", "PQ-1", gender=ActorGender.FEMALE)
    other = await _actor(repo, "丙野一子", "PQ-2", gender=ActorGender.FEMALE)
    handler = ActorScrapeHandler(repo, _Factory({}), AsyncMock(), _hot(SiteName.MINNANO), web_client=None)
    translate = _follow(TaskType.ACTOR_OVERVIEW_TRANSLATE, f"actor-overview-translate:{other}")

    async def scrape(payload: ActorScrapePayload) -> TaskResult:
        if payload.actor_id == other:
            return TaskResult(success=True, followups=[translate])
        return TaskResult(success=success)

    handler._scrape = scrape  # type: ignore[method-assign]
    handler._split_mixed = AsyncMock(return_value=(other, None))  # type: ignore[method-assign]
    result = await handler._scrape_settled(ActorScrapePayload(actor_id=me))
    assert [f.key for f in result.followups] == [translate.key]
    assert result.keep_followups is not success


async def test_page_id_page_of_another_actress_is_withdrawn(repo: Repository) -> None:
    """靠编号链采用着别人的页面, 认出来之后: 自己不用、编号撤掉; 那一位只凭名字采用, 不写编号, 也不记待审."""
    owner = await _actor(repo, "架空花子", "PO-101", gender=ActorGender.FEMALE)
    mine = await _actor(repo, "架空愛子", "PO-001", gender=ActorGender.FEMALE)
    await repo.upsert_metadata(number="PO-002", actors=["架空愛子"], release="2020-03-01")
    ids = {"tmdb": "99"}
    films = ["PO-001", "PO-002"]
    theirs = {
        "minnano": ActorMetadata(name="架空花子", film_numbers=["PO-101"]),
        "tmdb": ActorMetadata(name="架空花子", birthday="1995-06-15", provider_ids=ids),
    }
    hers = {
        "minnano": ActorMetadata(name="架空愛子", birthday="1986-12-11", film_numbers=films),
        "javstash": ActorMetadata(name="架空愛子", birthday="1986-12-11", film_numbers=films),
        "wikipedia": ActorMetadata(name="架空愛子", film_numbers=films, provider_ids=ids),
        "tmdb": ActorMetadata(name="架空葉子", provider_ids=ids),
    }
    hot = _hot(SiteName.MINNANO, SiteName.JAVSTASH, SiteName.WIKIPEDIA, SiteName.TMDB)
    for actor_id, pages in ((owner, theirs), (mine, hers)):
        factory = _Factory({site: _Crawler(meta) for site, meta in pages.items()})
        await _run(repo, factory, hot, ActorScrapePayload(actor_id=actor_id))
    actor = await repo.get_actor(mine)
    assert actor is not None and actor.provider_ids.get("tmdb") == "99"
    # 那一页的生日取回来了, 和她的对不上
    actor.raw = {**(actor.raw or {}), "tmdb": {**(actor.raw or {})["tmdb"], "birthday": "1995-06-15"}}
    await repo.save_actor(actor)
    for actor_id in (mine, owner):
        await _run(repo, _Factory({}), hot, ActorScrapePayload(actor_id=actor_id, offline=True))
    once = await _state(repo, [owner, mine])
    assert "tmdb" not in once[owner][1] and "tmdb" not in once[mine][1]  # type: ignore[index]
    assert "架空葉子" not in once[mine][0]  # type: ignore[index]
    assert ("tmdb", "foreign", "foreign") in once[mine][3]  # type: ignore[index]
    assert (await repo.list_facet_dedup_reviews(statuses=[FacetDedupStatus.PENDING], kind=FacetKind.ACTOR))[1] == 0
    for actor_id in (owner, mine):
        await _run(repo, _Factory({}), hot, ActorScrapePayload(actor_id=actor_id, offline=True))
    assert await _state(repo, [owner, mine]) == once

"""共演补充 / 打码还原待审重审."""

from __future__ import annotations

from typing import TYPE_CHECKING

import pytest

from amane.db.models import CostarStatus, UnmaskRecord
from amane.enums import MetadataField
from amane.reviews.rejudge.protocol import RejudgeKind, RejudgeOutcome

from .helpers import assert_no_forbidden_tasks, outcome_of, preview, run

if TYPE_CHECKING:
    from amane.db.repository import Repository

pytestmark = pytest.mark.asyncio


def _entry(
    name: str, *, groups: list[str], reason: str = "single_source", status: str = "pending"
) -> dict[str, object]:
    return {
        "name": name,
        "status": status,
        "reason": reason,
        "sources": ["javbus"],
        "groups": groups,
        "written": {"javbus": name},
    }


async def test_costar_withdraw_retag_and_rescrape(repo: Repository) -> None:
    meta = await repo.upsert_metadata("CO-1", actors=["甲"])
    assert meta.id is not None
    await repo.replace_costar_records(
        meta.id,
        [
            _entry("甲", groups=["javbus"]),  # 已在名单里 -> 撤回
            _entry("乙", groups=["javbus"]),  # 仍只有一个来源 -> 保持
            _entry("丙", groups=["javbus", "javdb"]),  # 现行规则会补进名单 -> 需重刮
            _entry("丁", groups=["javbus"], reason="identity_suspect"),  # 原因变了 (演员库里没有他) -> 改写
        ],
    )
    rows = {r.record.name: r.record.id or 0 for r in (await repo.list_costar_rows(status=None, offset=0, limit=20))[0]}
    p = await preview(repo, RejudgeKind.COSTAR)
    assert outcome_of(p, rows["甲"]) is RejudgeOutcome.WITHDRAW
    assert outcome_of(p, rows["乙"]) is RejudgeOutcome.KEEP
    assert outcome_of(p, rows["丙"]) is RejudgeOutcome.NEEDS_RESCRAPE
    assert outcome_of(p, rows["丁"]) is RejudgeOutcome.RETAG

    result = await run(repo, RejudgeKind.COSTAR, token=p.token)
    assert result.applied == {"withdraw": 1, "retag": 1}
    withdrawn = await repo.get_costar_record(rows["甲"])
    assert withdrawn is not None and withdrawn.status is CostarStatus.WITHDRAWN and withdrawn.reason == "single_source"
    retagged = await repo.get_costar_record(rows["丁"])
    assert retagged is not None and retagged.status is CostarStatus.PENDING and retagged.reason == "single_source"
    meta_after = await repo.get_metadata(meta.id)
    assert meta_after is not None and meta_after.actors == ["甲"]  # 重审不补名单
    await assert_no_forbidden_tasks(repo)
    [entry] = [e for e in (await repo.list_rejudge_log(kind="costar"))[0] if e.row_id == rows["甲"]]
    await repo.undo_rejudge_columns(entry.id)  # type: ignore[arg-type]
    back = await repo.get_costar_record(rows["甲"])
    assert back is not None and back.status is CostarStatus.PENDING


async def test_unmask_only_counts(repo: Repository) -> None:
    """标签补回不在离线重算范围: 词表版本变了要重刮, 没变保持; 文本字段离线定不了的处只计数 (要大模型), 不动."""
    from amane.aggregate.unmask import load_lexicon

    meta = await repo.upsert_metadata("UM-1", title="妖●な人妻")
    assert meta.id is not None
    async with repo._write_session() as session:
        session.add(
            UnmaskRecord(
                metadata_id=meta.id,
                field=MetadataField.TAGS,
                original="x",
                restored="x",
                pending=1,
                lexicon_version="old",
            )
        )
        session.add(
            UnmaskRecord(
                metadata_id=meta.id,
                field=MetadataField.TITLE,
                original="妖●な人妻",  # 单一候选但紧挨的汉字不在词里: 交大模型问是不是审查打码 (Q568)
                restored="妖●な人妻",
                pending=1,
                lexicon_version=load_lexicon().version,
            )
        )
        await session.commit()
    p = await preview(repo, RejudgeKind.UNMASK)
    assert p.counts["needs_rescrape"] == 1 and p.counts["needs_model"] == 1 and p.counts.get("keep", 0) == 0
    result = await run(repo, RejudgeKind.UNMASK, token=p.token)
    assert result.applied == {} and result.follow_up_task_ids == []
    result = await run(repo, RejudgeKind.UNMASK, rescrape_needed=True)
    assert len(result.follow_up_task_ids) == 1
    await assert_no_forbidden_tasks(repo)


async def test_costar_noted_names_withdraw_or_need_rescrape(repo: Repository) -> None:
    """(fork, Q213) 待审名字是编辑备注 / 连写: 备注撤回, 拆出的名字在名单里也撤回, 否则要重刮; 干净名字不受影响."""
    meta = await repo.upsert_metadata("CO-2", actors=["甲"])
    assert meta.id is not None
    await repo.replace_costar_records(
        meta.id,
        [
            _entry("(3人目)", groups=["sougouwiki_film"]),
            _entry("甲ほか計9名", groups=["sougouwiki_film"]),  # 拆出「甲」已在名单 -> 撤回
            _entry("乙(青8番)", groups=["sougouwiki_film"]),  # 拆出「乙」还不在名单 -> 需重刮
            _entry("丙", groups=["javbus"]),  # 干净名字 -> 照旧
        ],
    )
    rows = {r.record.name: r.record.id or 0 for r in (await repo.list_costar_rows(status=None, offset=0, limit=20))[0]}
    p = await preview(repo, RejudgeKind.COSTAR)
    assert outcome_of(p, rows["(3人目)"]) is RejudgeOutcome.WITHDRAW
    assert outcome_of(p, rows["甲ほか計9名"]) is RejudgeOutcome.WITHDRAW
    assert outcome_of(p, rows["乙(青8番)"]) is RejudgeOutcome.NEEDS_RESCRAPE
    assert outcome_of(p, rows["丙"]) is RejudgeOutcome.KEEP
    result = await run(repo, RejudgeKind.COSTAR, token=p.token)
    assert result.applied == {"withdraw": 2}
    await assert_no_forbidden_tasks(repo)


@pytest.mark.parametrize(
    ("field_source", "groups", "withdrawn"),
    [
        ("local_nfo", ["avbase"], False),  # 名单只靠旧 NFO + 单一来源: 不撤回
        ("local_nfo", ["avbase", "local_nfo"], False),  # 旧 NFO 不算一个站点组
        ("local_nfo", ["avbase", "javbus"], True),  # 两个站点组都列了: 撤回
        ("avbase", ["avbase"], True),  # 名单来自网上来源: 撤回
    ],
)
async def test_costar_in_list_from_legacy_nfo_needs_two_web_groups_to_withdraw(
    repo: Repository, field_source: str, groups: list[str], withdrawn: bool
) -> None:
    """旧 NFO 不作判定依据: 名单来自旧 NFO 时, 只有一个网上来源组列了的人不能因「已在名单里」撤回."""
    meta = await repo.upsert_metadata("HU-1", actors=["鶴田かな", "乙"], field_sources={"actors": field_source})
    assert meta.id is not None
    await repo.replace_costar_records(
        meta.id,
        [
            {
                "name": name,
                "status": "pending",
                "reason": "single_source",
                "sources": groups,
                "groups": groups,
                "written": dict.fromkeys(groups, written),
            }
            # 第二条写法不同 (全角空格) 但规范化后相同
            for name, written in (("鶴田かな", "鶴田かな"), ("乙　", "乙"))
        ],
    )
    p = await preview(repo, RejudgeKind.COSTAR)
    assert p.counts.get("withdraw", 0) == (2 if withdrawn else 0)
    if not withdrawn:  # 按单一来源没有冲突走现行规则: 要重刮把他补进名单
        assert any(s.subject.endswith("鶴田かな") for s in p.samples["needs_rescrape"])


@pytest.mark.parametrize(("field_source", "withdrawn"), [("local_nfo", False), ("avbase", True)])
async def test_costar_same_entity_listed_by_legacy_nfo_alone_is_not_withdrawn(
    repo: Repository, field_source: str, withdrawn: bool
) -> None:
    """名单里是他的另一个写法 (演员库同一实体), 名单只靠旧 NFO: 同样不撤回."""
    meta = await repo.upsert_metadata("HU-1B", actors=["旧芸名花子"], field_sources={"actors": field_source})
    assert meta.id is not None
    [actor] = await repo.get_actors_by_names(["旧芸名花子"])
    assert actor.id is not None and await repo.add_actor_alias(actor.id, "新芸名桜子")
    await repo.replace_costar_records(meta.id, [_entry("新芸名桜子", groups=["javbus"])])
    p = await preview(repo, RejudgeKind.COSTAR)
    assert p.counts.get("withdraw", 0) == (1 if withdrawn else 0)
    assert p.counts.get("needs_rescrape", 0) == (0 if withdrawn else 1)


@pytest.mark.parametrize("other", ["甲野花子", "乙川春子"])
async def test_costar_other_names_in_legacy_nfo_list_do_not_change_the_verdict(repo: Repository, other: str) -> None:
    """名单来自旧 NFO 时, 官方名单核对用网上快照里的名字: 只换旧 NFO 名单里的另一个名字, 结果不变."""
    meta = await repo.upsert_metadata(
        "HU-1C",
        actors=[other, "丙田夏子"],
        field_sources={"actors": "local_nfo"},
        raw={"dmm": {"actors": [{"name": "甲野花子"}]}, "avbase": {"actors": [{"name": "丙田夏子"}]}},
    )
    assert meta.id is not None
    await repo.replace_costar_records(meta.id, [_entry("丙田夏子", groups=["avbase"])])
    p = await preview(repo, RejudgeKind.COSTAR)
    assert {k: v for k, v in p.counts.items() if v} == {"keep": 1}  # 官方名单没列他, 仍待审


async def test_costar_ambiguous_row_on_legacy_nfo_list_does_not_go_to_entity_pick(repo: Repository) -> None:
    """同名多人指认 + 名单只靠旧 NFO + 一个站点组 (两种写法): 不当「已在名单里」, 不进指认分支, 仍待审."""
    meta = await repo.upsert_metadata("HU-1D", actors=["佐藤花子"], field_sources={"actors": "local_nfo"})
    assert meta.id is not None
    entry = _entry("佐藤花子", groups=["avbase"], reason="identity_ambiguous")
    entry["written"] = {"avbase": "佐藤花子", "avbase:en": "佐藤はなこ"}
    await repo.replace_costar_records(meta.id, [entry])
    p = await preview(repo, RejudgeKind.COSTAR)
    assert {k: v for k, v in p.counts.items() if v} == {"keep": 1}


async def test_costar_only_from_legacy_nfo_is_not_evidence(repo: Repository) -> None:
    """只有旧 NFO 给出的共演 (duplicate_suspect 等) 不当证据, 不进待审."""
    meta = await repo.upsert_metadata("HU-2", actors=["甲"])
    assert meta.id is not None
    await repo.replace_costar_records(
        meta.id,
        [
            {
                "name": "丙",
                "status": "pending",
                "reason": "duplicate_suspect",
                "sources": ["local_nfo"],
                "groups": [],
                "written": {"local_nfo": "丙", "_duplicate_of": "甲"},
            },
            _entry("丁", groups=["javbus"]),  # 网上单一来源: 仍是待审
        ],
    )
    rows = {r.record.name: r.record.id or 0 for r in (await repo.list_costar_rows(status=None, offset=0, limit=20))[0]}
    p = await preview(repo, RejudgeKind.COSTAR)
    assert outcome_of(p, rows["丙"]) is RejudgeOutcome.WITHDRAW
    assert outcome_of(p, rows["丁"]) is RejudgeOutcome.KEEP


async def test_stock_duplicate_suspect_is_withdrawn_whatever_its_sources(repo: Repository) -> None:
    """存量 duplicate_suspect (旧版本由旧 NFO 产生) 一律撤回, 不论 sources 里写了什么 (旧 NFO 不是可靠来源)."""
    meta = await repo.upsert_metadata("HU-3", actors=["甲"])
    assert meta.id is not None
    await repo.replace_costar_records(
        meta.id,
        [
            {
                "name": "戊",
                "status": "pending",
                "reason": "duplicate_suspect",
                "sources": ["javbus"],
                "groups": ["javbus"],
                "written": {"javbus": "戊", "_duplicate_of": "甲"},
            }
        ],
    )
    rows = {r.record.name: r.record.id or 0 for r in (await repo.list_costar_rows(status=None, offset=0, limit=20))[0]}
    p = await preview(repo, RejudgeKind.COSTAR)
    assert outcome_of(p, rows["戊"]) is RejudgeOutcome.WITHDRAW


async def test_drop_listed_costars_after_legacy_import() -> None:
    """写库前: 待审共演里名字已在最终名单里的清掉; 别的待审与已补入的不动."""
    from types import SimpleNamespace

    from amane.crawlers.models import FilmActor
    from amane.handlers.scrape import ScrapeHandler

    def entry(name: str, status: str = "pending", reason: str = "single_source") -> dict[str, object]:
        return {"name": name, "status": status, "reason": reason}

    result = SimpleNamespace(
        metadata=SimpleNamespace(actors=[FilmActor(name="鶴田かな"), FilmActor(name="乙")]),
        costars=[
            entry("鶴田かな"),
            entry("丙"),
            entry("乙", "adopted", "approved"),
            entry("乙", reason="duplicate_suspect"),
        ],
    )
    ScrapeHandler._drop_listed_costars(result)  # type: ignore[arg-type]
    assert [(e["name"], e["status"], e["reason"]) for e in result.costars] == [
        ("丙", "pending", "single_source"),
        ("乙", "adopted", "approved"),
        ("乙", "pending", "duplicate_suspect"),
    ]


async def test_handler_no_longer_has_the_previously_listed_producer() -> None:
    """(fork, 用户 12-19) 「库里原来有、这次名单没有」不再记待审: 库里旧值不是证据, 名单只由网上来源决定; 存量行靠共演重审按现行规则重判."""
    from amane.handlers.scrape import ScrapeHandler

    assert not hasattr(ScrapeHandler, "_add_dropped_costars")


async def test_actor_scrape_rechecks_pending_costars(repo: Repository) -> None:
    """演员刮完后 (演员页作品表有本片): 挂着他名字的待审共演被重判, 现行规则会补入的排一次带缓存的重刮; 其余不动."""
    from sqlmodel import select

    from amane.config import HotSettings
    from amane.db.models import Actor, ActorIdentityRecord, TaskType
    from amane.handlers.actor_costar_recheck import recheck_costars_for_actor

    meta = await repo.upsert_metadata("RC-1", actors=["甲"])
    await repo.upsert_metadata("RC-9", actors=["乙", "丙"])
    assert meta.id is not None
    library = await repo.create_library(name="lib", path="/lib")
    assert library.id is not None
    await repo.create_media_file(library.id, path="/lib/RC-1.mp4", metadata_id=meta.id)
    async with repo._write_session() as session:
        actors = {a.name: a for a in (await session.exec(select(Actor))).all()}
        乙 = actors["乙"]
        assert 乙.id is not None
        乙.raw = {"avbase": {"film_numbers": ["RC-1"]}}
        session.add(乙)
        session.add(ActorIdentityRecord(actor_id=乙.id, site="avbase", evidence="confirmed", status="accepted"))
        await session.commit()
    await repo.replace_costar_records(
        meta.id,
        [
            {  # javbus 列了他, 演员页 (avbase) 作品表里有本片 -> 两个独立来源 -> 现行规则补入
                "name": "乙",
                "status": "pending",
                "reason": "single_source",
                "sources": ["javbus"],
                "groups": ["javbus"],
                "written": {"javbus": "乙"},
            },
            _entry("丙", groups=["javbus"]),  # 丙没有演员页证据
        ],
    )
    assert 乙.id is not None
    queued = await recheck_costars_for_actor(repo, HotSettings(), 乙.id)
    assert queued == [meta.id]
    assert await repo.list_tasks(task_types=[TaskType.SCRAPE], limit=5)
    # 丙的演员刮完也没有证据: 不排
    丙 = (await repo.get_actors_by_names(["丙"]))[0]
    assert 丙.id is not None
    assert await recheck_costars_for_actor(repo, HotSettings(), 丙.id) == []


async def _recheck_setup(
    repo: Repository, number: str, *, with_file: bool, entry_name: str = "乙"
) -> tuple[int, int, int]:
    """影片 ``number`` 名单里是甲, 待审共演 ``entry_name`` (演员页作品表有本片); 返回 (影片 id, 演员 id, 文件 id 或 0)."""
    from sqlmodel import select

    from amane.db.models import Actor, ActorIdentityRecord

    meta = await repo.upsert_metadata(number, actors=["甲"])
    await repo.upsert_metadata(f"{number}-X", actors=[entry_name])
    assert meta.id is not None
    media_id = 0
    if with_file:
        library = await repo.create_library(name=f"lib-{number}", path=f"/lib-{number}")
        assert library.id is not None
        media = await repo.create_media_file(library.id, path=f"/lib-{number}/{number}.mp4", metadata_id=meta.id)
        assert media.id is not None
        media_id = media.id
    async with repo._write_session() as session:
        actors = {a.name: a for a in (await session.exec(select(Actor))).all()}
        actor = actors[entry_name]
        assert actor.id is not None
        actor.raw = {"avbase": {"film_numbers": [number]}}
        session.add(actor)
        session.add(ActorIdentityRecord(actor_id=actor.id, site="avbase", evidence="confirmed", status="accepted"))
        await session.commit()
    await repo.replace_costar_records(
        meta.id,
        [
            {
                "name": entry_name,
                "status": "pending",
                "reason": "single_source",
                "sources": ["javbus"],
                "groups": ["javbus"],
                "written": {"javbus": entry_name},
            }
        ],
    )
    return meta.id, actor.id, media_id


async def test_actor_scrape_costar_recheck_keeps_existing_queued_scrape(repo: Repository) -> None:
    """该文件已有排队的刮削任务: 不用新载荷 (no_organize / 带缓存) 覆盖它, 也不新建."""
    from amane.config import HotSettings
    from amane.db.models import TaskType
    from amane.handlers.actor_costar_recheck import recheck_costars_for_actor
    from amane.handlers.models import ScrapePayload

    _, actor_id, media_id = await _recheck_setup(repo, "RQ-1", with_file=True)
    await repo.submit_scrape_tasks([ScrapePayload(number="RQ-1", media_file_id=media_id, no_organize=False)])
    before = await repo.list_tasks(task_types=[TaskType.SCRAPE], limit=10)
    assert await recheck_costars_for_actor(repo, HotSettings(), actor_id) == []
    after = await repo.list_tasks(task_types=[TaskType.SCRAPE], limit=10)
    assert len(after) == len(before) == 1
    assert "no_organize" not in after[0].payload  # 没被 no_organize=True 的新载荷覆盖


async def test_actor_scrape_costar_recheck_skips_film_without_file(repo: Repository) -> None:
    """没有文件的影片: 不排 (否则每次演员刮完都重复建任务)."""
    from amane.config import HotSettings
    from amane.db.models import TaskType
    from amane.handlers.actor_costar_recheck import recheck_costars_for_actor

    _, actor_id, _ = await _recheck_setup(repo, "RQ-2", with_file=False)
    assert await recheck_costars_for_actor(repo, HotSettings(), actor_id) == []
    assert await repo.list_tasks(task_types=[TaskType.SCRAPE], limit=5) == []


async def test_costar_verdict_marks_only_roster_adoption_for_auto_rescrape() -> None:
    """演员刮完后只对「补进名单」排重刮: 判定细节里 adopts 区分, 名字带备注的 NEEDS_RESCRAPE 不带."""
    from amane.reviews.rejudge.costar import ADOPT_REASON

    assert ADOPT_REASON.startswith("现行规则会把他补进名单")


async def test_actor_scrape_costar_recheck_ignores_noted_name_rescrape(repo: Repository) -> None:
    """名字带备注 / 连写要重刮的 (NEEDS_RESCRAPE 但不是补进名单): verdict 的 adopts 为假, 演员刮完不自动排."""
    from amane.config import HotSettings
    from amane.reviews.rejudge.costar import CostarRejudger

    meta_id, _, _ = await _recheck_setup(repo, "RQ-3", with_file=True)
    await repo.replace_costar_records(
        meta_id,
        [_entry("丁(青8番)", groups=["sougouwiki_film"])],
    )
    rows = [r.record for r in (await repo.list_costar_rows(status=CostarStatus.PENDING, offset=0, limit=10))[0]]
    verdicts = await CostarRejudger(repo, HotSettings()).judge_rows(rows)
    assert [v.outcome for v in verdicts] == [RejudgeOutcome.NEEDS_RESCRAPE]
    assert verdicts[0].detail["adopts"] is False


@pytest.mark.parametrize("reason", ["count_mismatch", "official_count_matched"])
async def test_headcount_held_costar_is_kept_and_not_rescraped_after_actor_scrape(
    repo: Repository, reason: str
) -> None:
    """审核第 3 轮 R2: 人数核对转出来的待审 (片名人数对不上 / 官方名单完整而没列她), 即使现行规则单看来源会补她 (演员页作品表有本片),
    重审也保持, 不判「会补进名单」; 演员刮完复查不给影片排重刮 (重刮后引擎又会按人数转回待审, 每刮一次演员就空转一次)."""
    from amane.config import HotSettings
    from amane.db.models import TaskType
    from amane.handlers.actor_costar_recheck import recheck_costars_for_actor
    from amane.reviews.rejudge.costar import CostarRejudger

    meta_id, actor_id, _ = await _recheck_setup(repo, "RQ-8", with_file=True)
    await repo.replace_costar_records(
        meta_id,
        [
            {
                "name": "乙",
                "status": "pending",
                "reason": reason,
                "sources": ["javbus"],
                "groups": ["javbus"],
                "written": {"javbus": "乙"},
            }
        ],
    )
    rows = [r.record for r in (await repo.list_costar_rows(status=CostarStatus.PENDING, offset=0, limit=10))[0]]
    verdicts = await CostarRejudger(repo, HotSettings()).judge_rows(rows)
    assert [v.outcome for v in verdicts] == [RejudgeOutcome.KEEP]
    assert verdicts[0].detail["adopts"] is False
    assert verdicts[0].detail["new_reason"] is None  # 原因不改写
    assert await recheck_costars_for_actor(repo, HotSettings(), actor_id) == []
    assert await repo.list_tasks(task_types=[TaskType.SCRAPE], limit=5) == []


async def test_headcount_held_costar_already_listed_is_still_withdrawn(repo: Repository) -> None:
    """人数核对转出来的待审, 前面的撤回判断照常: 人后来已在名单里 -> 撤回."""
    from amane.config import HotSettings
    from amane.reviews.rejudge.costar import CostarRejudger

    meta = await repo.upsert_metadata("RQ-9", actors=["甲", "乙"])
    assert meta.id is not None
    await repo.replace_costar_records(meta.id, [_entry("乙", groups=["javbus"], reason="official_count_matched")])
    rows = [r.record for r in (await repo.list_costar_rows(status=CostarStatus.PENDING, offset=0, limit=10))[0]]
    verdicts = await CostarRejudger(repo, HotSettings()).judge_rows(rows)
    assert [v.outcome for v in verdicts] == [RejudgeOutcome.WITHDRAW]


async def test_pending_costar_known_male_from_other_films_is_withdrawn(repo: Repository) -> None:
    """别的影片里分得出性别的来源明确标男的 (wayback_dmm 默认标女不算), 待审重审撤回."""
    from amane.config import HotSettings
    from amane.reviews.rejudge.costar import CostarRejudger

    meta_id, _, _ = await _recheck_setup(repo, "RQ-4", with_file=True)
    await repo.upsert_metadata(
        "RQ-4M",
        raw={"javdb": {"actors": [{"name": "女優Z", "gender": "female"}, {"name": "大沢真司", "gender": "male"}]}},
    )
    await repo.replace_costar_records(meta_id, [_entry("大沢真司（中沢真）", groups=["wayback_dmm"])])
    rows = [r.record for r in (await repo.list_costar_rows(status=CostarStatus.PENDING, offset=0, limit=10))[0]]
    verdicts = await CostarRejudger(repo, HotSettings()).judge_rows(rows)
    assert [v.outcome for v in verdicts] == [RejudgeOutcome.WITHDRAW]


async def test_pending_costar_male_but_protected_stays_pending(repo: Repository) -> None:
    """别的片标男, 但本片是变性题材 / 名字带 [TS]: 不撤回, 原因改成 male_protected, 再重审保持."""
    from amane.config import HotSettings
    from amane.reviews.rejudge.costar import CostarRejudger

    trans: dict[str, dict[str, object]] = {
        "avbase": {"tags": ["ニューハーフ"], "title": "題"}
    }  # 变性题材 (取自快照, 与刮削同一口径)
    marked: dict[str, dict[str, object]] = {
        "avbase": {"placeholder_values": {"actor_marks": ["大沢真司3:TS"]}}
    }  # 来源的演员标记
    for raw, name, number in ((trans, "大沢真司", "RQ-5"), ({}, "大沢真司[TS]", "RQ-6"), (marked, "大沢真司3", "RQ-7")):
        meta_id, _, _ = await _recheck_setup(repo, number, with_file=True, entry_name=name)
        if raw:
            await repo.upsert_metadata(number, raw=raw)
        await repo.upsert_metadata(
            f"{number}M",
            raw={"javdb": {"actors": [{"name": "女優Z", "gender": "female"}, {"name": name, "gender": "male"}]}},
        )
        await repo.replace_costar_records(meta_id, [_entry(name, groups=["wayback_dmm"])])
    rows = [r.record for r in (await repo.list_costar_rows(status=CostarStatus.PENDING, offset=0, limit=10))[0]]
    verdicts = await CostarRejudger(repo, HotSettings()).judge_rows(rows)
    assert {v.outcome for v in verdicts} == {RejudgeOutcome.RETAG}


@pytest.mark.parametrize(
    "snapshot",
    [{"tags": ["ニューハーフ"], "title": "題"}, {"placeholder_values": {"actor_marks": ["大沢真司:TS"]}}],
    ids=["tags", "actor_marks"],
)
async def test_pending_costar_male_is_not_protected_by_legacy_nfo_alone(
    repo: Repository, snapshot: dict[str, object]
) -> None:
    """只有旧 NFO 带变性题材标签 / 演员标记时, 男优照常撤回: 旧 NFO 不作判定依据."""
    from amane.config import HotSettings
    from amane.reviews.rejudge.costar import CostarRejudger

    meta_id, _, _ = await _recheck_setup(repo, "RQ-10", with_file=True, entry_name="大沢真司")
    await repo.upsert_metadata("RQ-10", raw={"local_nfo": snapshot})
    await repo.upsert_metadata(
        "RQ-10M",
        raw={"javdb": {"actors": [{"name": "女優Z", "gender": "female"}, {"name": "大沢真司", "gender": "male"}]}},
    )
    await repo.replace_costar_records(meta_id, [_entry("大沢真司", groups=["wayback_dmm"])])
    rows = [r.record for r in (await repo.list_costar_rows(status=CostarStatus.PENDING, offset=0, limit=10))[0]]
    verdicts = await CostarRejudger(repo, HotSettings()).judge_rows(rows)
    assert [v.outcome for v in verdicts] == [RejudgeOutcome.WITHDRAW]


async def test_noted_name_already_settled_after_cleaning_is_withdrawn(repo: Repository) -> None:
    """名字带 ほか計N名: 清洗后的人已在名单里 -> 直接撤回, 不再给 needs_rescrape (否则缓存重算后仍是同一结论, 循环)."""
    from amane.config import HotSettings
    from amane.reviews.rejudge.costar import CostarRejudger

    meta_id, _, _ = await _recheck_setup(repo, "RQ-8", with_file=True, entry_name="甲ほか計5名")
    await repo.replace_costar_records(meta_id, [_entry("甲ほか計5名", groups=["sougouwiki_film"])])
    meta_id2, _, _ = await _recheck_setup(repo, "RQ-9", with_file=True, entry_name="丁ほか計5名")
    await repo.replace_costar_records(meta_id2, [_entry("丁ほか計5名", groups=["sougouwiki_film"])])
    rows = [r.record for r in (await repo.list_costar_rows(status=CostarStatus.PENDING, offset=0, limit=10))[0]]
    verdicts = {v.detail["name"]: v.outcome for v in await CostarRejudger(repo, HotSettings()).judge_rows(rows)}
    assert verdicts == {"甲ほか計5名": RejudgeOutcome.WITHDRAW, "丁ほか計5名": RejudgeOutcome.NEEDS_RESCRAPE}


async def test_rejudge_ts_signals_ignore_legacy_nfo_and_split_person_from_film(repo: Repository) -> None:
    """个人级信号不含「本片是变性题材」; 片级信号只看网上来源快照, 旧 NFO 的标签 / 标题 / 演员标记都不算."""
    from types import SimpleNamespace

    from amane.config import HotSettings
    from amane.db.models import CostarRecord
    from amane.reviews.rejudge.costar import CostarRejudger

    judger = CostarRejudger(repo, HotSettings())
    row = CostarRecord(
        metadata_id=1,
        name="大沢真司",
        status=CostarStatus.PENDING,
        reason="single_source",
        groups=["javdb"],
        written={},
    )
    from_nfo = SimpleNamespace(
        raw={"local_nfo": {"tags": ["ニューハーフ"], "placeholder_values": {"actor_marks": ["大沢真司:TS"]}}}
    )
    assert judger._ts_film(from_nfo) is False
    assert await judger._ts_signal(row, from_nfo) is False
    web = SimpleNamespace(raw={"avbase": {"tags": ["ニューハーフ"], "title": "題"}})
    assert judger._ts_film(web) is True
    assert await judger._ts_signal(row, web) is False  # 题材不是个人级信号


async def test_entity_pick_review_is_not_withdrawn_for_being_listed(repo: Repository) -> None:
    """指认待审 (两个以上站点组列了、人已在名单里, 名字在演员库对应几个互不相干的实体): 不因「已在名单里」撤回;
    名字现在只对应一个实体时才撤回."""
    await repo.upsert_metadata("EE-1", actors=["Alpha(Shared)", "Beta(Shared)"])
    meta = await repo.upsert_metadata("EE-2", actors=["Shared", "Solo"])
    assert meta.id is not None
    await repo.replace_costar_records(
        meta.id,
        [
            _entry("Shared", groups=["javbus", "avbase"], reason="identity_ambiguous"),
            _entry("Solo", groups=["javbus", "avbase"], reason="identity_ambiguous"),
        ],
    )
    rows = {r.record.name: r.record.id or 0 for r in (await repo.list_costar_rows(status=None, offset=0, limit=20))[0]}
    p = await preview(repo, RejudgeKind.COSTAR)
    assert outcome_of(p, rows["Shared"]) is RejudgeOutcome.KEEP
    assert outcome_of(p, rows["Solo"]) is RejudgeOutcome.WITHDRAW


async def test_costar_bracket_fragment_rows_need_a_cached_recompute_whatever_their_reason(repo: Repository) -> None:
    """旧规则拆开的括号残段 (括号不配对) 的待审行: 不论原因 (人数核对 / 可能改名都一律保留的两类也一样) 判成按缓存重算; 配对的括号名照旧."""
    meta = await repo.upsert_metadata("CO-3", actors=["甲"])
    assert meta.id is not None
    await repo.replace_costar_records(
        meta.id,
        [
            _entry("晶エリー（新井エリー", groups=["dmm"], reason="official_count_matched"),
            _entry("大沢佑香）", groups=["dmm"], reason="official_count_matched"),
            _entry("なつめ愛莉(OL", groups=["sougouwiki_film"], reason="possible_rename"),
            _entry("丙", groups=["javbus"], reason="official_count_matched"),
        ],
    )
    rows = {r.record.name: r.record.id or 0 for r in (await repo.list_costar_rows(status=None, offset=0, limit=20))[0]}
    p = await preview(repo, RejudgeKind.COSTAR)
    for name in ("晶エリー（新井エリー", "大沢佑香）", "なつめ愛莉(OL"):
        assert outcome_of(p, rows[name]) is RejudgeOutcome.NEEDS_RESCRAPE
    assert outcome_of(p, rows["丙"]) is RejudgeOutcome.KEEP

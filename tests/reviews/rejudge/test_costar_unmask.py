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
    """标签补回不在离线重算范围: 词表版本变了要重刮, 没变保持; 文本字段仍有人工才能定的处也保持."""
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
                original="妖●な人妻",  # 单一候选但紧挨的汉字不在词里: 新规则下仍要人看
                restored="妖●な人妻",
                pending=1,
                lexicon_version=load_lexicon().version,
            )
        )
        await session.commit()
    p = await preview(repo, RejudgeKind.UNMASK)
    assert p.counts["needs_rescrape"] == 1 and p.counts["keep"] == 1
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


async def test_costar_in_list_even_when_list_came_from_legacy_nfo_is_withdrawn(repo: Repository) -> None:
    """第六批 D 路 (HUNT-978 的「鶴田かな」): 名单后来由旧 NFO 并进了她, 网上来源 (avbase) 也列了她 -> 补她进名单什么都不变, 撤回."""
    meta = await repo.upsert_metadata("HU-1", actors=["鶴田かな", "乙"], field_sources={"actors": "local_nfo"})
    assert meta.id is not None
    await repo.replace_costar_records(
        meta.id,
        [
            {
                "name": "鶴田かな",
                "status": "pending",
                "reason": "single_source",
                "sources": ["avbase"],
                "groups": ["avbase"],
                "written": {"avbase": "鶴田かな"},
            },
            {  # 写法不同 (全角空格 / 半角) 但规范化后相同
                "name": "乙　",
                "status": "pending",
                "reason": "single_source",
                "sources": ["avbase"],
                "groups": ["avbase"],
                "written": {"avbase": "乙"},
            },
        ],
    )
    p = await preview(repo, RejudgeKind.COSTAR)
    assert p.counts["withdraw"] == 2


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


async def test_actor_scrape_rechecks_pending_costars(repo: Repository) -> None:
    """演员刮完后 (演员页作品表有本片): 挂着他名字的待审共演被重判, 现行规则会补入的排一次带缓存的重刮; 其余不动."""
    from sqlmodel import select

    from amane.config import HotSettings
    from amane.db.models import Actor, ActorIdentityRecord, TaskType
    from amane.handlers.actor_costar_recheck import recheck_costars_for_actor

    meta = await repo.upsert_metadata("RC-1", actors=["甲"])
    await repo.upsert_metadata("RC-9", actors=["乙", "丙"])
    assert meta.id is not None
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

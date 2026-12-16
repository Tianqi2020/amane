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

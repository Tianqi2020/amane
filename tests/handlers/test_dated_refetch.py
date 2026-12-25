"""(fork) 解析改了、旧快照没存原文时的一次性补取: 只给实体发售日取自该站的片排. 番号都是编的."""

from __future__ import annotations

from typing import TYPE_CHECKING, Any

import pytest

from amane.db.repos import HoldEntry
from amane.handlers.facet_rule_rerun import REFETCH_SOURCE, FacetRuleRerun
from amane.lineage.rule_changes import RULE_CHANGES

if TYPE_CHECKING:
    from amane.db.repository import Repository


def _snapshot(physical: str) -> dict[str, object]:
    return {"number": "ZZT", "release": physical, "release_physical": physical}


@pytest.mark.asyncio(loop_scope="function")
async def test_nagae_rule_refetches_only_films_dated_by_nagae(repo: Repository) -> None:
    films = {
        "ZZT-001": {"release_physical": "2007-12-25", "raw": {"nagae": _snapshot("2007-12-25")}},  # 要补取
        "ZZT-002": {"release_physical": "2008-01-25", "raw": {"nagae": _snapshot("2007-12-25")}},  # 日期取自别处
        "ZZT-003": {"release_physical": "2007-12-25", "raw": {"nagae": _snapshot("2007-12-25")}},  # 发售日锁着
        "ZZT-004": {"release_physical": "2007-12-25", "raw": {"nagae": _snapshot("2007-12-25")}},  # 暂停处理
        "ZZT-005": {"release_physical": "2007-12-25", "raw": {"dmm": _snapshot("2007-12-25")}},
        "ZZT-006": {"release_physical": None, "raw": {"nagae": {"number": "ZZT"}}},
    }
    for number, fields in films.items():
        extra: dict[str, Any] = {**fields, "locked_fields": ["release"] if number == "ZZT-003" else []}
        await repo.upsert_metadata(number=number, **extra)
    await repo.add_processing_holds([HoldEntry("ZZT-004")], initialize=True)

    await FacetRuleRerun(repo, lambda: None)._queue_refetch({"PR425-nagae-rental"})

    tasks = await repo.rerun_tasks(REFETCH_SOURCE)
    assert [t.payload["number"] for t in tasks] == ["ZZT-001"]
    assert tasks[0].payload["only_sites"] == tasks[0].payload["fresh_sites"] == ["nagae"]
    assert tasks[0].payload["no_organize"] is True


def test_nagae_rule_is_registered() -> None:
    change = next(c for c in RULE_CHANGES if c.id == "PR425-nagae-rental")
    assert change.subject == "movie" and change.refetch == ("nagae",)

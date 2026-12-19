"""(fork) 存档剧照兜底没做完记成可补抓的缺口 (``handlers/archive_gap.py``)."""

from __future__ import annotations

from typing import TYPE_CHECKING

import pytest

from amane.handlers.archive_gap import ARCHIVE_SITE, INCOMPLETE, archive_gap_entry
from amane.handlers.rescue_failures import outcomes_from_report, record_rescue_report
from amane.lineage.site_gaps import list_site_gaps
from amane.media import archive_still as ast
from amane.media.stills_round import ExtrafanartReport
from tests.handlers.test_rescue_failures import _hot

if TYPE_CHECKING:
    from amane.db.repository import Repository

_ROUTES = {"censored": ["dmm"]}
_FIELDS = {ARCHIVE_SITE: (INCOMPLETE,)}


@pytest.mark.parametrize(
    ("report", "expected"),
    [
        (None, None),
        (ExtrafanartReport(), None),  # 没跑存档兜底
        (ExtrafanartReport(archive_ran=True, archived=3), ("accepted", None)),
        (ExtrafanartReport(archive_ran=True), ("not_found", None)),  # 存档里没有快照: 答复了
        (ExtrafanartReport(archive_ran=True, archived=2, archive_stop=ast.STOP_RATE_LIMITED), ("timeout", "cooldown")),
        (ExtrafanartReport(archive_ran=True, archive_stop=ast.STOP_QUEUE), ("timeout", "queue_timeout")),
        (ExtrafanartReport(archive_ran=True, archive_stop=ast.STOP_BUDGET), ("timeout", "archive_budget")),
        (ExtrafanartReport(archive_ran=True, archive_stop=ast.STOP_FAILED), ("timeout", "archive_failed")),
    ],
)
def test_archive_gap_entry(report: ExtrafanartReport | None, expected: tuple[str, str | None] | None) -> None:
    entry = archive_gap_entry(report)
    if expected is None:
        assert entry is None
    else:
        assert entry is not None
        assert (entry["site"], entry["status"], entry["reason"]) == (ARCHIVE_SITE, *expected)


@pytest.mark.asyncio(loop_scope="function")
async def test_unfinished_archive_is_a_gap_even_when_some_stills_were_kept_until_a_later_run_finishes(
    repo: Repository,
) -> None:
    movie = await repo.upsert_metadata(number="DVAJ-033", extrafanart_urls={"dmm": ["https://x/1.jpg"]})
    assert movie.id is not None
    hot = _hot()
    stopped = ExtrafanartReport(archive_ran=True, archived=4, archive_stop=ast.STOP_RATE_LIMITED, archive_unfinished=16)
    entry = archive_gap_entry(stopped)
    assert entry is not None
    outcome = outcomes_from_report([entry], _FIELDS, movie)[0]
    assert outcome.wanted == (INCOMPLETE,)  # 剧照字段不空也算还缺

    await record_rescue_report(repo, hot, movie, 5, [entry], _FIELDS)
    gaps = await list_site_gaps(repo, None, ARCHIVE_SITE, routes=_ROUTES, states=["failed"])
    assert [(g.number, g.state, g.reason, g.source) for g in gaps] == [("DVAJ-033", "failed", "cooldown", "rescue")]
    # 不计站点健康: 不判故障, 也就没有批量自动补抓
    assert all(h.site != ARCHIVE_SITE or h.faulty_since is None for h in await repo.rescue_site_health())

    done = archive_gap_entry(ExtrafanartReport(archive_ran=True, archived=20))
    assert done is not None
    await record_rescue_report(repo, hot, movie, 6, [done], _FIELDS)  # 之后的补抓做完了: 缺口解决
    assert await list_site_gaps(repo, None, ARCHIVE_SITE, routes=_ROUTES, states=["failed"]) == []


def test_old_gap_is_resolved_when_stills_came_from_the_sites_this_time() -> None:
    """存档兜底没跑 (站点把剧照下到了) 且这部片有旧缺口: 出 accepted; 没有旧缺口或没下到则不出."""
    got = ExtrafanartReport(obtained=5)
    entry = archive_gap_entry(got, had_gap=True)
    assert entry is not None
    assert (entry["site"], entry["status"]) == (ARCHIVE_SITE, "accepted")
    assert archive_gap_entry(got) is None
    # 旧缺口、存档兜底这次没跑、剧照也没到手 = 本来就没有可补的: 给「查无」结果让缺口关闭 (不再反复补抓)
    nothing = archive_gap_entry(ExtrafanartReport(), had_gap=True)
    assert nothing is not None
    assert (nothing["site"], nothing["status"], nothing["reason"]) == (ARCHIVE_SITE, "not_found", None)
    assert archive_gap_entry(ExtrafanartReport()) is None


@pytest.mark.asyncio(loop_scope="function")
async def test_old_gap_row_is_resolved_by_that_entry(repo: Repository) -> None:
    movie = await repo.upsert_metadata(number="DVAJ-034", extrafanart_urls={"dmm": ["https://x/1.jpg"]})
    assert movie.id is not None
    hot = _hot()
    stopped = archive_gap_entry(ExtrafanartReport(archive_ran=True, archive_stop=ast.STOP_RATE_LIMITED))
    assert stopped is not None
    await record_rescue_report(repo, hot, movie, 5, [stopped], _FIELDS)
    assert len(await repo.unresolved_rescue_failures(ARCHIVE_SITE, metadata_ids=[movie.id])) == 1

    resolved = archive_gap_entry(ExtrafanartReport(obtained=4), had_gap=True)
    assert resolved is not None
    await record_rescue_report(repo, hot, movie, 6, [resolved], _FIELDS)
    assert await repo.unresolved_rescue_failures(ARCHIVE_SITE, metadata_ids=[movie.id]) == []


@pytest.mark.asyncio(loop_scope="function")
async def test_gap_with_nothing_to_fill_is_closed_by_a_not_found_result(repo: Repository) -> None:
    movie = await repo.upsert_metadata(number="ABP-364")
    assert movie.id is not None
    hot = _hot()
    stopped = archive_gap_entry(ExtrafanartReport(archive_ran=True, archive_stop=ast.STOP_BUDGET))
    assert stopped is not None
    await record_rescue_report(repo, hot, movie, 5, [stopped], _FIELDS)
    assert len(await repo.unresolved_rescue_failures(ARCHIVE_SITE, metadata_ids=[movie.id])) == 1

    closing = archive_gap_entry(ExtrafanartReport(), had_gap=True)
    assert closing is not None
    await record_rescue_report(repo, hot, movie, 6, [closing], _FIELDS)
    assert await repo.unresolved_rescue_failures(ARCHIVE_SITE, metadata_ids=[movie.id]) == []

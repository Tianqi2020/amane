"""(fork) 缓存模式下旧代码「只取第一条」留下的同号快照 (SKSK-003): 片长与文件不贴合、又没按文件时长挑过的, 先重新请求一次."""

from __future__ import annotations

from collections import defaultdict
from typing import ClassVar

import pytest

from amane.aggregate import build_graph, execute_graph
from amane.aggregate.same_number_cache import check_note, needs_recheck
from amane.aggregate.stale import REASON_AMBIGUOUS, stale_marks
from amane.crawlers.models import FileDuration, MediaMetadata, SearchQuery
from amane.crawlers.same_number import Candidate, report_undecided, undecided_scope
from amane.enums import SiteName

DMM = SiteName.DMM


def _file(minutes: float) -> FileDuration:
    return FileDuration(minutes * 60, tolerance_percent=10.0, tolerance_minutes=5.0)


_AVS = MediaMetadata(number="SKSK-003", title="スケ透け挑発物語 第三話 森ななこ", runtime=114, studio="AVS collector’s")
_SUKESUKE = MediaMetadata(number="SKSK-003", title="森下美怜×SUKESUKE＃003", runtime=140, studio="SUKESUKE")


class _Picker:
    picks_by_file_evidence: ClassVar[bool] = True

    def __init__(self, result: MediaMetadata | None) -> None:
        self.result = result
        self.calls = 0

    async def fetch(self, query, options=None) -> MediaMetadata | None:
        self.calls += 1
        return self.result


class _Plain(_Picker):
    picks_by_file_evidence: ClassVar[bool] = False


def test_needs_recheck_rules() -> None:
    fd = _file(141.98)
    old = _AVS.model_dump()
    assert needs_recheck(old, fd, True)
    assert not needs_recheck(old, fd, False)  # 来源不会按证据挑: 重新请求也一样
    assert not needs_recheck(old, None, True)  # 不知道文件时长
    assert not needs_recheck({**old, "same_number_check": check_note(fd)}, fd, True)  # 按这个文件挑过
    assert needs_recheck({**old, "same_number_check": check_note(_file(90))}, fd, True)  # 换过文件
    assert not needs_recheck(_SUKESUKE.model_dump(), fd, True)  # 片长贴合 (140 对 142, 窗口 max(3, 4.2))
    # BUG-023: dmm 2008 年 120 分在容差内 (13 分) 但不贴合; javdb 2018 年 131 分贴合文件 → 重新请求.
    bug = {"runtime": 120, "release": "2008-08-13"}
    javdb = {"runtime": 131, "release": "2018-12-21"}
    assert needs_recheck(bug, _file(130.15), True, [bug, javdb])
    # 只是不贴合、别的来源没有另一年代的贴合快照 (DVD 与配信差几分钟这类): 不重新请求.
    assert not needs_recheck(bug, _file(130.15), True, [bug, {"runtime": 131, "release": "2008-08-13"}])
    assert not needs_recheck(bug, _file(130.15), True)
    # 本机镜像 (r18dev): ABF-083 的 2015 年 150 分旧片碰巧贴合 153 分的 MGS 加长版文件; 没有记号就重新挑一次.
    abf083 = {"runtime": 150, "release": "2015-05-01"}
    assert not needs_recheck(abf083, _file(153.26), True)
    assert needs_recheck(abf083, _file(153.26), True, local=True)
    assert not needs_recheck(
        {**abf083, "same_number_check": check_note(_file(153.26))}, _file(153.26), True, local=True
    )


@pytest.mark.asyncio
async def test_cache_mode_refetches_an_unchecked_snapshot_that_does_not_fit_the_file() -> None:
    graph = build_graph(defaultdict(lambda: [DMM]), {})
    crawler = _Picker(_SUKESUKE)
    state = await execute_graph(
        graph,
        {str(DMM): crawler},
        SearchQuery("SKSK-003", file_duration=_file(141.98)),
        db_cache={"dmm": _AVS.model_dump()},
    )
    assert crawler.calls == 1
    assert state.result.studio == "SUKESUKE"
    fetched = state.fetched["dmm"]
    assert fetched is not None and fetched.same_number_check == {"file_minutes": 142.0}


@pytest.mark.asyncio
async def test_checked_snapshot_is_reused_without_a_request() -> None:
    graph = build_graph(defaultdict(lambda: [DMM]), {})
    crawler = _Picker(_SUKESUKE)
    fd = _file(141.98)
    snapshot = {**_AVS.model_dump(), "same_number_check": check_note(fd)}
    state = await execute_graph(
        graph, {str(DMM): crawler}, SearchQuery("SKSK-003", file_duration=fd), db_cache={"dmm": snapshot}
    )
    assert crawler.calls == 0
    assert state.result.studio == "AVS collector’s"


@pytest.mark.asyncio
async def test_failed_refetch_falls_back_to_the_old_snapshot_and_plain_sources_are_untouched() -> None:
    graph = build_graph(defaultdict(lambda: [DMM]), {})
    failing = _Picker(None)
    state = await execute_graph(
        graph,
        {str(DMM): failing},
        SearchQuery("SKSK-003", file_duration=_file(141.98)),
        db_cache={"dmm": _AVS.model_dump()},
    )
    assert failing.calls == 1 and state.result.studio == "AVS collector’s"
    plain = _Plain(_SUKESUKE)
    await execute_graph(
        graph,
        {str(DMM): plain},
        SearchQuery("SKSK-003", file_duration=_file(141.98)),
        db_cache={"dmm": _AVS.model_dump()},
    )
    assert plain.calls == 0


class _Undecided(_Picker):
    """重新请求后同号几部片仍挑不出: 来源登记「未定」并返回 None (与真请求失败不同)."""

    async def fetch(self, query, options=None) -> MediaMetadata | None:
        self.calls += 1
        report_undecided("dmm", [Candidate("a", 114), Candidate("b", 140)], query.file_duration)
        return None


@pytest.mark.asyncio
async def test_undecided_refetch_does_not_fall_back_to_the_old_snapshot() -> None:
    """重新请求后来源挑不出片 (未定) 不是请求失败: 旧快照可能就是另一部片, 不能退回; 这个站本次不供值, 快照标「同号分不清」."""
    graph = build_graph(defaultdict(lambda: [DMM]), {})
    picker = _Undecided(None)
    with undecided_scope() as notes:
        state = await execute_graph(
            graph,
            {str(DMM): picker},
            SearchQuery("SKSK-003", file_duration=_file(141.98)),
            db_cache={"dmm": _AVS.model_dump()},
        )
    assert picker.calls == 1 and len(notes) == 1
    assert state.result.studio is None
    assert "dmm" in state.undecided and "dmm" not in state.stale_fallback
    assert state.fetched["dmm"] is None
    marks = stale_marks(state.failed, [], undecided=state.undecided)
    assert marks["dmm"]["reason"] == REASON_AMBIGUOUS


class _Recording(_Picker):
    """记下每次请求带的偏好; ``external_id`` 是偏好那一版时原样给它."""

    def __init__(self, result: MediaMetadata | None) -> None:
        super().__init__(result)
        self.preferred: list[dict[str, str] | None] = []

    async def fetch(self, query, options=None) -> MediaMetadata | None:
        self.preferred.append(query.preferred_ids)
        return await super().fetch(query, options)


@pytest.mark.asyncio
async def test_a_recheck_request_carries_no_preference_and_a_pinned_result_is_not_marked_checked() -> None:
    graph = build_graph(defaultdict(lambda: [DMM]), {})
    pinned = _SUKESUKE.model_copy(update={"external_id": "1skeskk003", "same_number_check": None})
    preferred = {"dmm": "1skeskk003"}
    fd = _file(141.98)

    recheck = _Recording(pinned.model_copy())
    await execute_graph(
        graph,
        {str(DMM): recheck},
        SearchQuery("SKSK-003", file_duration=fd, preferred_ids=preferred),
        db_cache={"dmm": _AVS.model_dump()},
    )
    assert recheck.preferred == [None]  # 要重挑: 钉住库里那一版就等于没挑

    plain = _Recording(pinned.model_copy())
    state = await execute_graph(
        graph, {str(DMM): plain}, SearchQuery("SKSK-003", file_duration=fd, preferred_ids=preferred)
    )
    assert plain.preferred == [preferred]
    fetched = state.fetched["dmm"]
    assert fetched is not None and not fetched.same_number_check

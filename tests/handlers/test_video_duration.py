"""实际片长: 登记 / 库扫描 / 强制重读写入, 补读任务 (跳过、限并发、续做), 片长核对与「片长不符」审核."""

from __future__ import annotations

import asyncio
from pathlib import Path
from typing import TYPE_CHECKING

import pytest

from amane.config import HotSettings, VideoInfoConfig
from amane.db.models import IdentityResolution, IdentityReviewStatus, IdentityVerdict
from amane.handlers import (
    RefreshHandler,
    RefreshPayload,
    VideoInfoBackfillHandler,
    VideoInfoBackfillPayload,
)
from amane.handlers._common import refresh_video_info, register_media_file
from amane.handlers.duration_review import check_durations, judge_duration
from amane.handlers.identity import identity_gate, record_identity
from amane.library import LibraryFileKind, LibraryHit
from amane.parsing import VideoSize

if TYPE_CHECKING:
    from amane.db.repository import Repository

DEFAULT = VideoInfoConfig()


class _Probe:
    """替代 probe_video_size: 按文件名给出结果, 记录调用与同时在读的最大文件数."""

    def __init__(self, sizes: dict[str, VideoSize | None], delay: float = 0.0) -> None:
        self.sizes = sizes
        self.delay = delay
        self.calls: list[str] = []
        self.running = 0
        self.max_running = 0

    async def __call__(self, path: Path) -> VideoSize | None:
        self.calls.append(path.name)
        self.running += 1
        self.max_running = max(self.max_running, self.running)
        try:
            if self.delay:
                await asyncio.sleep(self.delay)
            return self.sizes.get(path.name)
        finally:
            self.running -= 1


def _patch(monkeypatch: pytest.MonkeyPatch, probe: _Probe) -> None:
    monkeypatch.setattr("amane.handlers._common.probe_video_size", probe)
    monkeypatch.setattr("amane.handlers.refresh.probe_video_size", probe)
    monkeypatch.setattr("amane.handlers.video_info_backfill.probe_video_size", probe)


def _size(duration: float | None) -> VideoSize:
    return VideoSize(width=1920, height=1080, frame_rate=25.0, duration=duration)


# --- 判定: 容差边界 / 多段相加 / 缺失不判 ---


@pytest.mark.parametrize(
    ("runtime", "actual_seconds", "flagged"),
    [
        pytest.param(100, [110 * 60], False, id="比例容差恰好等于: 不判"),
        pytest.param(100, [110 * 60 + 1], True, id="比例容差多 1 秒: 判"),
        pytest.param(100, [90 * 60], False, id="偏短恰好等于: 不判"),
        pytest.param(100, [90 * 60 - 1], True, id="偏短多 1 秒: 判"),
        pytest.param(20, [25 * 60], False, id="分钟容差恰好等于 (5 分 > 2 分): 不判"),
        pytest.param(20, [25 * 60 + 1], True, id="分钟容差多 1 秒: 判"),
        pytest.param(20, [15 * 60], False, id="偏短到分钟容差边界: 不判"),
        pytest.param(20, [15 * 60 - 1], True, id="偏短超出分钟容差: 判"),
        pytest.param(120, [60 * 60, 59 * 60], False, id="两段相加 119 分: 不判"),
        pytest.param(120, [60 * 60, 30 * 60], True, id="两段相加 90 分: 判 (单段都不到标称一半)"),
        pytest.param(100, [60 * 60, 50 * 60], False, id="两段相加 110 分: 恰好在容差上"),
        pytest.param(100, [60 * 60, 50 * 60 + 1], True, id="两段相加超出 1 秒: 判"),
    ],
)
def test_judge_tolerance_and_multi_part(runtime: int, actual_seconds: list[float], flagged: bool) -> None:
    result = judge_duration(runtime, actual_seconds, DEFAULT)
    assert (result is not None) is flagged


@pytest.mark.parametrize(
    ("runtime", "durations"),
    [
        pytest.param(None, [6000.0], id="标称缺失"),
        pytest.param(0, [6000.0], id="标称为 0"),
        pytest.param(100, [], id="没有文件"),
        pytest.param(100, [None], id="实际缺失"),
        pytest.param(100, [3000.0, None], id="多段缺一段: 凑不出总长, 不判"),
        pytest.param(100, [0.0], id="实际为 0"),
    ],
)
def test_judge_skips_when_missing(runtime: int | None, durations: list[float | None]) -> None:
    assert judge_duration(runtime, durations, DEFAULT) is None


def test_judge_reason_and_settings() -> None:
    result = judge_duration(100, [130 * 60], DEFAULT)
    assert result is not None
    assert (result.runtime_minutes, result.actual_minutes) == (100, 130)
    assert result.reason == "片长不符：标称 100 分 / 实际 130 分"
    # 比例与分钟数各自独立取较大者: 30% 容差 (30 分) 放过 130 分; 分钟数 40 也放过.
    assert judge_duration(100, [130 * 60], VideoInfoConfig(duration_tolerance_percent=30)) is None
    assert judge_duration(100, [130 * 60], VideoInfoConfig(duration_tolerance_minutes=40)) is None
    assert judge_duration(100, [130 * 60], VideoInfoConfig(duration_tolerance_minutes=29)) is not None
    # 都调到 0: 差 1 秒也判.
    strict = VideoInfoConfig(duration_tolerance_percent=0, duration_tolerance_minutes=0)
    assert judge_duration(100, [6001.0], strict) is not None
    assert judge_duration(100, [6000.0], strict) is None


# --- 登记 / 扫描 / 强制重读 写入片长 ---


@pytest.mark.asyncio
async def test_register_scan_and_refresh_write_duration(
    repo: Repository, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    probe = _Probe({"A-1.mp4": _size(5400.0), "B-2.mp4": _size(3600.0), "C-3.mp4": None, "D-4.mp4": _size(None)})
    _patch(monkeypatch, probe)
    lib = await repo.create_library(name="t", path=str(tmp_path), write_nfo=False)
    assert lib.id is not None
    for name in ("A-1.mp4", "B-2.mp4", "C-3.mp4", "D-4.mp4"):
        (tmp_path / name).write_bytes(b"\x00" * 10)

    registered = await register_media_file(repo, lib.id, tmp_path / "A-1.mp4", library=lib)
    assert registered.duration == 5400.0
    from_scan = await register_media_file(
        repo, lib.id, tmp_path / "B-2.mp4", scan_hit=LibraryHit(tmp_path / "B-2.mp4", LibraryFileKind.MEDIA, size=10)
    )
    assert from_scan.duration == 3600.0
    assert (await register_media_file(repo, lib.id, tmp_path / "C-3.mp4", library=lib)).duration is None
    assert (await register_media_file(repo, lib.id, tmp_path / "D-4.mp4", library=lib)).duration is None

    # 库扫描: 无实测值的行补读时一并写入片长; 大小变了而读不出片长时旧片长作废.
    bad = await repo.get_media_file_by_path(str(tmp_path / "C-3.mp4"))
    assert bad is not None and bad.id is not None
    probe.sizes["C-3.mp4"] = _size(1200.0)
    await RefreshHandler(repo=repo).handle(RefreshPayload(library_id=lib.id, path=str(tmp_path), scrape=set()))
    assert (await repo.get_media_file(bad.id)).duration == 1200.0  # type: ignore[union-attr]
    await repo.update_media_file(bad.id, size=99)
    probe.sizes["C-3.mp4"] = _size(None)
    await RefreshHandler(repo=repo).handle(RefreshPayload(library_id=lib.id, path=str(tmp_path), scrape=set()))
    assert (await repo.get_media_file(bad.id)).duration is None  # type: ignore[union-attr]

    # 强制重读: 写入; 读不出片长时保留原值.
    media = await repo.get_media_file_by_path(str(tmp_path / "A-1.mp4"))
    assert media is not None
    probe.sizes["A-1.mp4"] = _size(6000.0)
    await refresh_video_info(repo, media)
    assert media.duration == 6000.0
    probe.sizes["A-1.mp4"] = _size(None)
    await refresh_video_info(repo, media)
    assert media.id is not None
    assert (await repo.get_media_file(media.id)).duration == 6000.0  # type: ignore[union-attr]


# --- 核对与审核记录 ---


async def _film(
    repo: Repository, tmp_path: Path, number: str, runtime: int | None, durations: list[float | None]
) -> tuple[int, list[int]]:
    lib = (
        (await repo.list_libraries())[0]
        if await repo.list_libraries()
        else await repo.create_library(name="t", path=str(tmp_path))
    )
    assert lib.id is not None
    meta = await repo.upsert_metadata(number=number, runtime=runtime)
    assert meta.id is not None
    ids: list[int] = []
    for index, duration in enumerate(durations, start=1):
        media = await repo.create_media_file(
            lib.id,
            path=str(tmp_path / f"{number}-cd{index}.mp4"),
            number=number,
            metadata_id=meta.id,
            duration=duration,
        )
        assert media.id is not None
        ids.append(media.id)
    return meta.id, ids


@pytest.mark.asyncio
async def test_check_creates_review_once_and_gates_organize(repo: Repository, tmp_path: Path) -> None:
    meta_id, (media_id,) = await _film(repo, tmp_path, "AAA-001", 100, [130 * 60.0])
    summary = await check_durations(repo, DEFAULT)
    assert (summary.created, summary.refreshed, summary.cleared) == (1, 0, 0)

    review = await repo.get_identity_review_by_media(media_id)
    assert review is not None and review.id is not None
    assert review.verdict is IdentityVerdict.DURATION
    assert review.status is IdentityReviewStatus.PENDING
    assert review.reason == "片长不符：标称 100 分 / 实际 130 分"
    assert review.file_duration == 7800.0
    assert review.differences == [{"field": "runtime", "nfo": 100, "online": 130}]
    media = await repo.get_media_file(media_id)
    assert media is not None
    assert await identity_gate(repo, media) is not None  # 待审的文件不整理

    # 同一原因不重复建: 再核对一次, 记录与更新时间都不动.
    again = await check_durations(repo, DEFAULT)
    assert (again.created, again.refreshed, again.cleared) == (0, 0, 0)
    same = await repo.get_identity_review_by_media(media_id)
    assert same is not None and (same.id, same.updated_at) == (review.id, review.updated_at)
    rows, total = await repo.list_identity_reviews()
    assert total == 1 and rows[0].review.id == review.id
    # 不是大模型判的, 不进重试.
    assert await repo.list_pending_identity_reviews() == []
    assert meta_id == review.metadata_id


@pytest.mark.asyncio
async def test_check_multi_part_attaches_one_review_to_first_file(repo: Repository, tmp_path: Path) -> None:
    _, ids = await _film(repo, tmp_path, "BBB-002", 120, [30 * 60.0, 30 * 60.0])
    await check_durations(repo, DEFAULT)
    assert (await repo.get_identity_review_by_media(ids[0])) is not None
    assert (await repo.get_identity_review_by_media(ids[1])) is None
    review = await repo.get_identity_review_by_media(ids[0])
    assert review is not None and review.reason == "片长不符：标称 120 分 / 实际 60 分"
    # 补齐成 115 分后相符: 记录撤掉.
    await repo.update_media_file(ids[1], duration=85 * 60.0)
    summary = await check_durations(repo, DEFAULT)
    assert summary.cleared == 1


@pytest.mark.asyncio
async def test_check_skips_missing_values(repo: Repository, tmp_path: Path) -> None:
    await _film(repo, tmp_path, "CCC-001", None, [7000.0])
    await _film(repo, tmp_path, "CCC-002", 100, [None])
    await _film(repo, tmp_path, "CCC-003", 100, [7000.0, None])
    summary = await check_durations(repo, DEFAULT)
    assert summary.created == 0
    assert (await repo.list_identity_reviews())[1] == 0


@pytest.mark.asyncio
async def test_check_clears_when_fixed_and_reflags(repo: Repository, tmp_path: Path) -> None:
    meta_id, (media_id,) = await _film(repo, tmp_path, "DDD-001", 100, [130 * 60.0])
    await check_durations(repo, DEFAULT)
    await repo.update_media_file(media_id, duration=100 * 60.0)
    assert (await check_durations(repo, DEFAULT, [meta_id])).cleared == 1
    review = await repo.get_identity_review_by_media(media_id)
    assert review is not None
    assert (review.status, review.resolution) == (IdentityReviewStatus.RESOLVED, IdentityResolution.RECHECKED)
    media = await repo.get_media_file(media_id)
    assert media is not None and await identity_gate(repo, media) is None

    # 标称片长又对不上了 (重刮改了 runtime): 重新转待审, 仍是同一行.
    await repo.upsert_metadata(number="DDD-001", runtime=60)
    assert (await check_durations(repo, DEFAULT, [meta_id])).created == 1
    back = await repo.get_identity_review_by_media(media_id)
    assert back is not None and back.id == review.id
    assert (back.status, back.resolution) == (IdentityReviewStatus.PENDING, None)
    assert back.reason == "片长不符：标称 60 分 / 实际 100 分"

    # 标称改了但仍不符: 刷新同一行里的数字, 不另建.
    await repo.upsert_metadata(number="DDD-001", runtime=50)
    assert (await check_durations(repo, DEFAULT, [meta_id])).refreshed == 1
    assert (await repo.list_identity_reviews())[1] == 1

    # 标称被清掉 (缺失不判): 撤掉待审.
    await repo.upsert_metadata(number="DDD-001", runtime=None)
    assert (await check_durations(repo, DEFAULT, [meta_id])).cleared == 1


@pytest.mark.asyncio
async def test_settings_change_recheck_withdraws_and_adds(repo: Repository, tmp_path: Path) -> None:
    """改容差后按已存的时长与标称片长重判: 不再超出的撤掉, 新超出的补建, 人工确认过的不动."""
    _, (a,) = await _film(repo, tmp_path, "EEE-001", 100, [112 * 60.0])  # 默认 (10 分) 超出, 宽到 15% 不超
    _, (b,) = await _film(repo, tmp_path, "EEE-002", 100, [108 * 60.0])  # 默认不超, 严到 5% / 3 分 超出
    _, (c,) = await _film(repo, tmp_path, "EEE-003", 100, [150 * 60.0])  # 一直超出; 人工确认过
    await check_durations(repo, DEFAULT)
    review_c = await repo.get_identity_review_by_media(c)
    assert review_c is not None and review_c.id is not None
    confirmed = await repo.resolve_identity(review_c.id, IdentityResolution.CONFIRMED)
    assert confirmed is not None
    confirmed_at = confirmed.updated_at
    assert (await repo.pending_duration_metadata_ids()) == {(await repo.get_media_file(a)).metadata_id}  # type: ignore[union-attr]

    loose = VideoInfoConfig(duration_tolerance_percent=15)
    summary = await check_durations(repo, loose)
    assert (summary.created, summary.cleared) == (0, 1)
    review_a = await repo.get_identity_review_by_media(a)
    assert review_a is not None and review_a.resolution is IdentityResolution.RECHECKED

    tight = VideoInfoConfig(duration_tolerance_percent=5, duration_tolerance_minutes=3)
    summary = await check_durations(repo, tight)
    assert summary.created == 2  # a (112 vs 100) 重新转待审, b (108 vs 100) 新建
    assert (await repo.get_identity_review_by_media(b)) is not None
    # 人工确认过的 c 一直不动: 不因容差变化改动或重新转待审.
    kept = await repo.get_identity_review_by_media(c)
    assert kept is not None
    assert (kept.status, kept.resolution) == (IdentityReviewStatus.RESOLVED, IdentityResolution.CONFIRMED)
    assert kept.updated_at == confirmed_at
    loosest = VideoInfoConfig(duration_tolerance_percent=100)
    await check_durations(repo, loosest)
    after = await repo.get_identity_review_by_media(c)
    assert after is not None and after.resolution is IdentityResolution.CONFIRMED


@pytest.mark.asyncio
async def test_duration_review_coexists_with_nfo_identity(repo: Repository, tmp_path: Path) -> None:
    # 文件已有别的原因 (旧 NFO 身份核对) 的待审: 片长核对不覆盖它.
    meta_id, (media_id,) = await _film(repo, tmp_path, "FFF-001", 100, [130 * 60.0])
    await repo.hold_identity(
        media_id,
        meta_id,
        verdict=IdentityVerdict.NO,
        confidence=0.9,
        reason="演员不同",
        file_duration=None,
        difference_reasons=["actors_disjoint"],
        differences=[],
    )
    assert (await check_durations(repo, DEFAULT)).created == 0
    review = await repo.get_identity_review_by_media(media_id)
    assert review is not None and review.verdict is IdentityVerdict.NO

    # 反过来: 片长不符的待审不会被旧 NFO 导入「通过」清掉; 旧 NFO 判不是同一部时由它接管同一行.
    meta2, (media2,) = await _film(repo, tmp_path, "FFF-002", 100, [130 * 60.0])
    await check_durations(repo, DEFAULT, [meta2])
    await record_identity(repo, media2, meta2, None)
    kept = await repo.get_identity_review_by_media(media2)
    assert kept is not None and kept.status is IdentityReviewStatus.PENDING and kept.verdict is IdentityVerdict.DURATION
    held = await repo.hold_identity(
        media2,
        meta2,
        verdict=IdentityVerdict.NO,
        confidence=0.9,
        reason="x",
        file_duration=None,
        difference_reasons=[],
        differences=[],
    )
    assert held.verdict is IdentityVerdict.NO

    # 人工确认过的「片长不符」不算确认过旧 NFO 的差别.
    meta3, (media3,) = await _film(repo, tmp_path, "FFF-003", 100, [130 * 60.0])
    await check_durations(repo, DEFAULT, [meta3])
    dur = await repo.get_identity_review_by_media(media3)
    assert dur is not None and dur.id is not None
    await repo.resolve_identity(dur.id, IdentityResolution.CONFIRMED)
    held3 = await repo.hold_identity(
        media3,
        meta3,
        verdict=IdentityVerdict.UNDECIDED,
        confidence=None,
        reason="",
        file_duration=None,
        difference_reasons=[],
        differences=[],
    )
    assert held3.status is IdentityReviewStatus.PENDING


# --- 补读任务 ---


@pytest.mark.asyncio
async def test_backfill_skips_existing_and_limits_concurrency(
    repo: Repository, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    names = [f"V-{i}.mp4" for i in range(8)]
    probe = _Probe({name: _size(6000.0) for name in names}, delay=0.02)
    _patch(monkeypatch, probe)
    lib = await repo.create_library(name="t", path=str(tmp_path))
    assert lib.id is not None
    for name in names:
        await repo.create_media_file(lib.id, path=str(tmp_path / name))
    done = await repo.create_media_file(lib.id, path=str(tmp_path / "DONE.mp4"), duration=1.0)
    pointer = await repo.create_media_file(lib.id, path=str(tmp_path / "cloud.strm"))
    broken = await repo.create_media_file(lib.id, path=str(tmp_path / "broken.mp4"))
    assert done.id is not None and pointer.id is not None and broken.id is not None

    hot = HotSettings(video_info=VideoInfoConfig(probe_concurrency=2))
    result = await VideoInfoBackfillHandler(repo, hot).handle(VideoInfoBackfillPayload())
    assert result.success and result.result is not None
    assert (result.result.total, result.result.skipped, result.result.probed, result.result.unreadable) == (11, 1, 8, 2)
    assert probe.max_running == 2  # 同时只读 2 个
    assert "DONE.mp4" not in probe.calls and "cloud.strm" not in probe.calls
    assert (await repo.get_media_file(done.id)).duration == 1.0  # type: ignore[union-attr]
    assert [m.duration for m in await repo.list_media_files(limit=None) if m.path.endswith("V-3.mp4")] == [6000.0]

    # 再提交: 只有读不出的一个再试, 其余已有片长的跳过 (续做).
    probe.calls.clear()
    probe.sizes["broken.mp4"] = _size(3000.0)
    again = await VideoInfoBackfillHandler(repo, hot).handle(VideoInfoBackfillPayload())
    assert again.result is not None
    assert (again.result.probed, again.result.skipped) == (1, 9)
    assert probe.calls == ["broken.mp4"]


@pytest.mark.asyncio
async def test_backfill_concurrency_setting_and_library_scope(
    repo: Repository, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    probe = _Probe({f"W-{i}.mp4": _size(100.0) for i in range(6)}, delay=0.02)
    _patch(monkeypatch, probe)
    lib = await repo.create_library(name="a", path=str(tmp_path / "a"))
    other = await repo.create_library(name="b", path=str(tmp_path / "b"))
    assert lib.id is not None and other.id is not None
    for i in range(5):
        await repo.create_media_file(lib.id, path=str(tmp_path / "a" / f"W-{i}.mp4"))
    await repo.create_media_file(other.id, path=str(tmp_path / "b" / "W-5.mp4"))

    hot = HotSettings(video_info=VideoInfoConfig(probe_concurrency=4))
    result = await VideoInfoBackfillHandler(repo, hot).handle(VideoInfoBackfillPayload(library_id=lib.id))
    assert result.result is not None and (result.result.total, result.result.probed) == (5, 5)
    assert probe.max_running == 4
    assert "W-5.mp4" not in probe.calls


@pytest.mark.asyncio
async def test_backfill_resumes_after_cancel(repo: Repository, tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    probe = _Probe({f"X-{i}.mp4": _size(100.0) for i in range(6)}, delay=0.05)
    _patch(monkeypatch, probe)
    lib = await repo.create_library(name="t", path=str(tmp_path))
    assert lib.id is not None
    for i in range(6):
        await repo.create_media_file(lib.id, path=str(tmp_path / f"X-{i}.mp4"))
    handler = VideoInfoBackfillHandler(repo, HotSettings(video_info=VideoInfoConfig(probe_concurrency=1)))
    task = asyncio.create_task(handler.handle(VideoInfoBackfillPayload()))
    await asyncio.sleep(0.13)  # 约读完 2 个
    task.cancel()
    with pytest.raises(asyncio.CancelledError):
        await task
    stored = [m.duration for m in await repo.list_media_files(limit=None)]
    got = sum(d is not None for d in stored)
    assert 1 <= got < 6

    probe.calls.clear()
    result = await VideoInfoBackfillHandler(repo, HotSettings()).handle(VideoInfoBackfillPayload())
    assert result.result is not None
    assert (result.result.skipped, result.result.probed) == (got, 6 - got)
    assert len(probe.calls) == 6 - got


@pytest.mark.asyncio
async def test_backfill_runs_duration_check(repo: Repository, tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    probe = _Probe(
        {"AAA-001-cd1.mp4": _size(30 * 60.0), "AAA-001-cd2.mp4": _size(30 * 60.0), "BBB-001-cd1.mp4": _size(100 * 60.0)}
    )
    _patch(monkeypatch, probe)
    await _film(repo, tmp_path, "AAA-001", 100, [None, None])
    await _film(repo, tmp_path, "BBB-001", 100, [None])
    result = await VideoInfoBackfillHandler(repo, HotSettings()).handle(VideoInfoBackfillPayload())
    assert result.result is not None
    assert (result.result.probed, result.result.duration_checked, result.result.duration_flagged) == (3, 2, 1)
    rows, total = await repo.list_identity_reviews()
    assert total == 1 and rows[0].number == "AAA-001"
    assert rows[0].review.reason == "片长不符：标称 100 分 / 实际 60 分"


@pytest.mark.asyncio
async def test_multi_part_gate_blocks_every_part_until_confirmed(repo: Repository, tmp_path: Path) -> None:
    """片长不符是整部影片的问题: 审核只挂第一段, 门卡对所有分段都生效, 确认后一起放行."""
    meta_id, ids = await _film(repo, tmp_path, "GGG-001", 120, [30 * 60.0, 30 * 60.0, 20 * 60.0])
    await check_durations(repo, DEFAULT)
    medias = [await repo.get_media_file(i) for i in ids]
    assert all(m is not None for m in medias)
    for media in medias:
        assert media is not None
        held = await identity_gate(repo, media)
        assert held is not None and held.verdict is IdentityVerdict.DURATION
    # 别的影片的文件不受影响.
    _, (other,) = await _film(repo, tmp_path, "GGG-002", 100, [100 * 60.0])
    other_media = await repo.get_media_file(other)
    assert other_media is not None and await identity_gate(repo, other_media) is None

    review = await repo.get_identity_review_by_media(ids[0])
    assert review is not None and review.id is not None
    await repo.resolve_identity(review.id, IdentityResolution.CONFIRMED)
    for media in medias:
        assert media is not None
        assert await identity_gate(repo, media) is None
    assert meta_id == review.metadata_id


@pytest.mark.asyncio(loop_scope="function")
async def test_scrape_runs_duration_check(repo: Repository, tmp_path: Path) -> None:
    """刮削完成后按库里已存的文件时长核对标称片长 (钩子集成): 不符进审核, 修正标称后再刮削撤掉."""
    from unittest.mock import AsyncMock

    from amane.config import ScrapingConfig
    from amane.crawlers.factory import CrawlerFactory
    from amane.crawlers.models import MediaMetadata
    from amane.handlers import ScrapeHandler, ScrapePayload
    from tests.handlers.test_scrape_chain import FakeCrawler

    lib = await repo.create_library(name="t", path=str(tmp_path))
    assert lib.id is not None
    media = await repo.create_media_file(lib.id, path=str(tmp_path / "MIDV-123.mp4"), duration=130 * 60.0)
    assert media.id is not None

    async def scrape(runtime: int) -> None:
        metadata = MediaMetadata.model_validate({"number": "MIDV-123", "title": "T", "runtime": runtime})
        factory = AsyncMock(spec=CrawlerFactory)
        factory.get_crawlers.return_value = {"javdb": FakeCrawler(metadata)}
        handler = ScrapeHandler(repo, factory, AsyncMock(), HotSettings(scraping=ScrapingConfig(field_priority={})))
        result = await handler.handle(ScrapePayload(number="MIDV-123", media_file_id=media.id, use_cache=set()))
        assert result.success is True

    await scrape(100)
    review = await repo.get_identity_review_by_media(media.id)
    assert review is not None and review.verdict is IdentityVerdict.DURATION
    assert review.status is IdentityReviewStatus.PENDING
    assert review.reason == "片长不符：标称 100 分 / 实际 130 分"

    await scrape(125)
    cleared = await repo.get_identity_review_by_media(media.id)
    assert cleared is not None and cleared.resolution is IdentityResolution.RECHECKED

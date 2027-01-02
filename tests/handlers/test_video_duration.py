"""实际片长: 登记 / 库扫描 / 强制重读写入, 补读任务 (跳过、限并发、续做), 片长核对与「片长不符」审核."""

from __future__ import annotations

import asyncio
from pathlib import Path
from typing import TYPE_CHECKING, cast

import pytest

from amane.config import HotSettings, VideoInfoConfig
from amane.db.models import (
    IdentityResolution,
    IdentityReviewKind,
    IdentityReviewStatus,
    IdentityVerdict,
    MediaFileStatus,
)
from amane.handlers import (
    OrganizeHandler,
    OrganizePayload,
    RefreshHandler,
    RefreshPayload,
    VideoInfoBackfillHandler,
    VideoInfoBackfillPayload,
)
from amane.handlers._common import refresh_video_info, register_media_file
from amane.handlers.duration_review import check_durations
from amane.handlers.identity import identity_gate, record_identity
from amane.library import LibraryFileKind, LibraryHit
from amane.observability.models import OrganizeConflictReason
from amane.parsing import VideoSize, judge_duration_group
from tests.helpers import NUMBER_ONLY_TEMPLATE, wait_until

if TYPE_CHECKING:
    from amane.db.repository import Repository
    from amane.media import ResourceStore
    from amane.net.http import WebClient

DEFAULT = VideoInfoConfig()


def judge_duration(runtime: int | None, durations: list[float | None] | list[float], config: VideoInfoConfig):
    return judge_duration_group(
        runtime,
        durations,
        percent=config.duration_tolerance_percent,
        minutes=config.duration_tolerance_minutes,
    )


async def _dur(repo: Repository, media_id: int):
    """文件上的片长审核 (与旧 NFO 审核分开存)."""
    return await repo.get_identity_review_by_media(media_id, IdentityReviewKind.DURATION)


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


class _StopsAfterThree(_Probe):
    """前三个文件照常读出, 之后的一直不返回: 取消一定落在补录做到一半时."""

    async def __call__(self, path: Path) -> VideoSize | None:
        if len(self.calls) >= 3:
            self.calls.append(path.name)
            await asyncio.Event().wait()
        return await super().__call__(path)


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
    lib = await repo.create_library(video_template=NUMBER_ONLY_TEMPLATE, name="t", path=str(tmp_path), write_nfo=False)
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
        else await repo.create_library(video_template=NUMBER_ONLY_TEMPLATE, name="t", path=str(tmp_path))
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

    review = await _dur(repo, media_id)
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
    same = await _dur(repo, media_id)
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
    assert (await _dur(repo, ids[0])) is not None
    assert (await _dur(repo, ids[1])) is None
    review = await _dur(repo, ids[0])
    assert review is not None and review.reason == "片长不符：标称 120 分 / 实际 60 分"
    # 补齐成 115 分后相符: 记录撤掉.
    await repo.update_media_file(ids[1], duration=85 * 60.0)
    summary = await check_durations(repo, DEFAULT)
    assert sorted(summary.cleared_files) == sorted(ids)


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
    review = await _dur(repo, media_id)
    assert review is not None
    assert (review.status, review.resolution) == (IdentityReviewStatus.RESOLVED, IdentityResolution.RECHECKED)
    media = await repo.get_media_file(media_id)
    assert media is not None and await identity_gate(repo, media) is None

    # 标称片长又对不上了 (重刮改了 runtime): 重新转待审, 仍是同一行.
    await repo.upsert_metadata(number="DDD-001", runtime=60)
    assert (await check_durations(repo, DEFAULT, [meta_id])).created == 1
    back = await _dur(repo, media_id)
    assert back is not None and back.id == review.id
    assert (back.status, back.resolution) == (IdentityReviewStatus.PENDING, None)
    assert back.reason == "片长不符：标称 60 分 / 实际 100 分"

    # 标称改了但仍不符: 刷新同一行里的数字, 不另建.
    await repo.upsert_metadata(number="DDD-001", runtime=50)
    assert (await check_durations(repo, DEFAULT, [meta_id])).refreshed == 1
    assert (await repo.list_identity_reviews())[1] == 1

    # 标称被清掉 (缺失不判): 不判就保持现状, 待审不撤 (不当成「相符」放行), 也不补排整理.
    await repo.upsert_metadata(number="DDD-001", runtime=None)
    summary = await check_durations(repo, DEFAULT, [meta_id])
    assert (summary.cleared, summary.organize_tasks) == (0, [])
    kept = await _dur(repo, media_id)
    assert kept is not None and (kept.status, kept.resolution) == (IdentityReviewStatus.PENDING, None)


@pytest.mark.asyncio
async def test_settings_change_recheck_withdraws_and_adds(repo: Repository, tmp_path: Path) -> None:
    """改容差后按已存的时长与标称片长重判: 不再超出的撤掉, 新超出的补建, 人工确认过的不动."""
    _, (a,) = await _film(repo, tmp_path, "EEE-001", 100, [112 * 60.0])  # 默认 (10 分) 超出, 宽到 15% 不超
    _, (b,) = await _film(repo, tmp_path, "EEE-002", 100, [108 * 60.0])  # 默认不超, 严到 5% / 3 分 超出
    _, (c,) = await _film(repo, tmp_path, "EEE-003", 100, [150 * 60.0])  # 一直超出; 人工确认过
    await check_durations(repo, DEFAULT)
    review_c = await _dur(repo, c)
    assert review_c is not None and review_c.id is not None
    confirmed = await repo.resolve_identity(review_c.id, IdentityResolution.CONFIRMED)
    assert confirmed is not None
    confirmed_at = confirmed.updated_at
    assert (await repo.pending_duration_metadata_ids()) == {(await repo.get_media_file(a)).metadata_id}  # type: ignore[union-attr]

    loose = VideoInfoConfig(duration_tolerance_percent=15)
    summary = await check_durations(repo, loose)
    assert (summary.created, summary.cleared) == (0, 1)
    review_a = await _dur(repo, a)
    assert review_a is not None and review_a.resolution is IdentityResolution.RECHECKED

    tight = VideoInfoConfig(duration_tolerance_percent=5, duration_tolerance_minutes=3)
    summary = await check_durations(repo, tight)
    assert summary.created == 2  # a (112 vs 100) 重新转待审, b (108 vs 100) 新建
    assert (await _dur(repo, b)) is not None
    # 人工确认过的 c 一直不动: 不因容差变化改动或重新转待审.
    kept = await _dur(repo, c)
    assert kept is not None
    assert (kept.status, kept.resolution) == (IdentityReviewStatus.RESOLVED, IdentityResolution.CONFIRMED)
    assert kept.updated_at == confirmed_at
    loosest = VideoInfoConfig(duration_tolerance_percent=100)
    await check_durations(repo, loosest)
    after = await _dur(repo, c)
    assert after is not None and after.resolution is IdentityResolution.CONFIRMED


@pytest.mark.asyncio
async def test_two_kinds_are_stored_apart_and_each_managed_alone(repo: Repository, tmp_path: Path) -> None:
    """同一个文件可以同时有旧 NFO 审核与片长审核: 各存一行, 门卡两种都查, 确认 / 撤销各管各的."""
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
    assert (await check_durations(repo, DEFAULT)).created == 1  # 旧 NFO 的待审不再挡住片长审核的建立
    nfo = await repo.get_identity_review_by_media(media_id)
    duration = await _dur(repo, media_id)
    assert nfo is not None and nfo.kind is IdentityReviewKind.NFO and nfo.verdict is IdentityVerdict.NO
    assert duration is not None and duration.kind is IdentityReviewKind.DURATION
    assert nfo.id != duration.id
    assert (await repo.list_identity_reviews())[1] == 2
    media = await repo.get_media_file(media_id)
    assert media is not None
    held = await identity_gate(repo, media)
    assert held is not None and held.kind is IdentityReviewKind.NFO

    # 旧 NFO 导入「通过」只清旧 NFO 审核; 门卡转而由片长审核拦着.
    await record_identity(repo, media_id, meta_id, None)
    cleared = await repo.get_identity_review_by_media(media_id)
    assert cleared is not None and cleared.resolution is IdentityResolution.RECHECKED
    still = await identity_gate(repo, media)
    assert still is not None and still.kind is IdentityReviewKind.DURATION

    # 片长审核人工确认只放行片长; 旧 NFO 审核再次判不是同一部时仍会重新拦下.
    assert duration.id is not None
    await repo.resolve_identity(duration.id, IdentityResolution.CONFIRMED)
    assert await identity_gate(repo, media) is None
    await repo.hold_identity(
        media_id,
        meta_id,
        verdict=IdentityVerdict.UNDECIDED,
        confidence=None,
        reason="",
        file_duration=None,
        difference_reasons=[],
        differences=[],
    )
    again = await identity_gate(repo, media)
    assert again is not None and again.kind is IdentityReviewKind.NFO

    # 重判撤掉片长审核不碰旧 NFO 审核.
    await repo.update_media_file(media_id, duration=100 * 60.0)
    await check_durations(repo, DEFAULT, [meta_id])
    assert (await repo.get_identity_review_by_media(media_id)).status is IdentityReviewStatus.PENDING  # type: ignore[union-attr]
    # 不进大模型重试 (只重试旧 NFO 那一种).
    assert [r.kind for r in await repo.list_pending_identity_reviews()] == [IdentityReviewKind.NFO]


@pytest.mark.asyncio(loop_scope="function")
async def test_organize_blocked_by_duration_after_nfo_review_cleared(
    repo: Repository, resource_store: ResourceStore, tmp_path: Path
) -> None:
    """旧 NFO 审核清掉后、整理前, 仍由门卡拦住片长不符 (整理走门卡, 不绕过); 片长确认后才放行."""
    root = tmp_path / "lib"
    root.mkdir()
    video = root / "FFG-001.mp4"
    video.write_bytes(b"v")
    lib = await repo.create_library(video_template=NUMBER_ONLY_TEMPLATE, name="t", path=str(root))
    meta = await repo.upsert_metadata(number="FFG-001", title="标题", runtime=100)
    assert lib.id is not None and meta.id is not None
    media = await repo.create_media_file(
        lib.id,
        path=str(video),
        number="FFG-001",
        status=MediaFileStatus.SCRAPED,
        metadata_id=meta.id,
        duration=130 * 60.0,
    )
    assert media.id is not None
    await check_durations(repo, DEFAULT)
    nfo = await repo.hold_identity(
        media.id,
        meta.id,
        verdict=IdentityVerdict.UNAVAILABLE,
        confidence=None,
        reason="",
        file_duration=None,
        difference_reasons=["actors_disjoint"],
        differences=[],
    )
    assert nfo.id is not None
    await repo.resolve_identity(nfo.id, IdentityResolution.CONFIRMED)  # 与 resolve 路由 / 重试通过同一结果

    async def organize():
        handler = OrganizeHandler(repo, HotSettings(), resource_store, cast("WebClient", object()))
        result = await handler.handle(OrganizePayload(library_id=lib.id or 0, media_file_ids=[media.id or 0]))
        assert result.success is True and result.result is not None
        return result.result

    blocked = await organize()
    assert (blocked.organized, blocked.conflicted) == (0, 1)
    assert [c.reason for c in blocked.conflicts] == [OrganizeConflictReason.identity_unconfirmed]
    assert video.exists()

    review = await _dur(repo, media.id)
    assert review is not None and review.id is not None
    await repo.resolve_identity(review.id, IdentityResolution.CONFIRMED)
    released = await organize()
    assert (released.organized, released.conflicted) == (1, 0)


# --- 一份副本: 分组判定 ---


@pytest.mark.asyncio
async def test_each_copy_is_judged_alone_never_summed(repo: Repository, tmp_path: Path) -> None:
    """普通 / 无码 / 破解等多份副本 (文件名没有 cd) 各判各的, 不相加; 只拦不符的那份."""
    lib = await repo.create_library(video_template=NUMBER_ONLY_TEMPLATE, name="t", path=str(tmp_path))
    meta = await repo.upsert_metadata(number="HHH-001", runtime=100)
    assert lib.id is not None and meta.id is not None
    ids = {}
    for name, minutes in (("HHH-001.mp4", 100.0), ("HHH-001-U.mp4", 100.0), ("HHH-001-C.mp4", 150.0)):
        media = await repo.create_media_file(
            lib.id, path=str(tmp_path / name), number="HHH-001", metadata_id=meta.id, duration=minutes * 60
        )
        assert media.id is not None
        ids[name] = media.id
    summary = await check_durations(repo, DEFAULT)
    assert summary.created == 1  # 只有 150 分钟那份; 100 + 100 不会被相加成 200
    assert await _dur(repo, ids["HHH-001-C.mp4"]) is not None
    assert await _dur(repo, ids["HHH-001.mp4"]) is None and await _dur(repo, ids["HHH-001-U.mp4"]) is None
    for name, media_id in ids.items():
        media = await repo.get_media_file(media_id)
        assert media is not None
        assert (await identity_gate(repo, media) is not None) is (name == "HHH-001-C.mp4")


@pytest.mark.asyncio
async def test_cd_parts_group_by_library_and_directory(repo: Repository, tmp_path: Path) -> None:
    """带 cd 编号的按 (库, 父目录) 分组相加: 同目录两段合计相符; 另一个目录 / 另一个库里的同片是另一份副本."""
    lib_a = await repo.create_library(video_template=NUMBER_ONLY_TEMPLATE, name="a", path=str(tmp_path / "a"))
    lib_b = await repo.create_library(video_template=NUMBER_ONLY_TEMPLATE, name="b", path=str(tmp_path / "b"))
    meta = await repo.upsert_metadata(number="III-001", runtime=120)
    assert lib_a.id is not None and lib_b.id is not None and meta.id is not None

    async def add(library_id: int, path: Path, minutes: float) -> int:
        media = await repo.create_media_file(
            library_id, path=str(path), number="III-001", metadata_id=meta.id, duration=minutes * 60
        )
        assert media.id is not None
        return media.id

    a1 = await add(lib_a.id, tmp_path / "a" / "x" / "III-001-cd1.mp4", 60)
    a2 = await add(lib_a.id, tmp_path / "a" / "x" / "III-001-cd2.mp4", 60)  # 与 a1 合计 120: 相符
    other_dir = await add(lib_a.id, tmp_path / "a" / "y" / "III-001-cd1.mp4", 60)  # 另一目录: 单独 60 分, 不符
    other_lib = await add(lib_b.id, tmp_path / "b" / "x" / "III-001-cd1.mp4", 60)  # 另一个库: 单独 60 分, 不符
    summary = await check_durations(repo, DEFAULT)
    assert summary.created == 2
    assert await _dur(repo, other_dir) is not None and await _dur(repo, other_lib) is not None
    assert await _dur(repo, a1) is None and await _dur(repo, a2) is None
    for media_id, held in ((a1, False), (a2, False), (other_dir, True), (other_lib, True)):
        media = await repo.get_media_file(media_id)
        assert media is not None
        assert (await identity_gate(repo, media) is not None) is held


@pytest.mark.asyncio
async def test_multi_part_group_blocked_per_group_only(repo: Repository, tmp_path: Path) -> None:
    """多段: 不符的那份副本里所有分段都被拦, 同影片相符的另一份副本不受影响."""
    lib = await repo.create_library(video_template=NUMBER_ONLY_TEMPLATE, name="t", path=str(tmp_path))
    meta = await repo.upsert_metadata(number="JJJ-001", runtime=120)
    assert lib.id is not None and meta.id is not None
    ids: dict[str, int] = {}
    for name, minutes in (
        ("bad/JJJ-001-cd1.mp4", 30),
        ("bad/JJJ-001-cd2.mp4", 30),
        ("good/JJJ-001-cd1.mp4", 60),
        ("good/JJJ-001-cd2.mp4", 60),
    ):
        media = await repo.create_media_file(
            lib.id, path=str(tmp_path / name), number="JJJ-001", metadata_id=meta.id, duration=minutes * 60
        )
        assert media.id is not None
        ids[name] = media.id
    await check_durations(repo, DEFAULT)
    for name, media_id in ids.items():
        media = await repo.get_media_file(media_id)
        assert media is not None
        assert (await identity_gate(repo, media) is not None) is name.startswith("bad")
    assert await _dur(repo, ids["bad/JJJ-001-cd1.mp4"]) is not None
    assert await _dur(repo, ids["bad/JJJ-001-cd2.mp4"]) is None  # 审核只挂在副本的第一个文件上


# --- 撤销或确认后补排整理 ---


@pytest.mark.asyncio
async def test_cleared_group_gets_organize_for_unorganized_files(repo: Repository, tmp_path: Path) -> None:
    from amane.db.models import MediaFileStatus, TaskType

    lib = await repo.create_library(
        video_template=NUMBER_ONLY_TEMPLATE, name="t", path=str(tmp_path), auto_organize=True
    )
    plain = await repo.create_library(
        video_template=NUMBER_ONLY_TEMPLATE, name="p", path=str(tmp_path / "p"), auto_organize=False
    )
    meta = await repo.upsert_metadata(number="KKK-001", runtime=120)
    assert lib.id is not None and plain.id is not None and meta.id is not None
    ids = []
    for index, minutes in enumerate((30, 30), start=1):
        media = await repo.create_media_file(
            lib.id,
            path=str(tmp_path / f"KKK-001-cd{index}.mp4"),
            number="KKK-001",
            metadata_id=meta.id,
            duration=minutes * 60,
            status=MediaFileStatus.SCRAPED,
        )
        assert media.id is not None
        ids.append(media.id)
    pending_file = await repo.create_media_file(
        plain.id,
        path=str(tmp_path / "p" / "KKK-001-cd1.mp4"),
        metadata_id=meta.id,
        duration=60,
        status=MediaFileStatus.SCRAPED,
    )
    assert pending_file.id is not None
    summary = await check_durations(repo, DEFAULT)
    assert summary.created == 2 and summary.organize_tasks == []  # 新建不排整理

    # 第二段读到更长的时长, 这份副本相符: 撤掉待审, 该副本两个文件都补排整理 (一个任务); 自动整理关着的库不排.
    await repo.update_media_file(ids[1], duration=90 * 60.0)
    summary = await check_durations(repo, DEFAULT)
    assert sorted(summary.cleared_files) == sorted(ids)
    assert len(summary.organize_tasks) == 1
    tasks = await repo.list_tasks(task_types=[TaskType.ORGANIZE])
    assert len(tasks) == 1 and tasks[0].payload["media_file_ids"] == sorted(ids)
    # 已有排队中的整理任务的文件不再重复排 (统一入口复用既有任务, 返回它的 id).
    await repo.update_media_file(ids[1], duration=30 * 60.0)
    await check_durations(repo, DEFAULT)
    await repo.update_media_file(ids[1], duration=90 * 60.0)
    again = await check_durations(repo, DEFAULT)
    assert sorted(again.cleared_files) == sorted(ids) and again.organize_tasks == [tasks[0].id]
    assert len(await repo.list_tasks(task_types=[TaskType.ORGANIZE])) == 1


# --- 补读任务 ---


@pytest.mark.asyncio
async def test_backfill_skips_existing_and_limits_concurrency(
    repo: Repository, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    names = [f"V-{i}.mp4" for i in range(8)]
    probe = _Probe({name: _size(6000.0) for name in names}, delay=0.02)
    _patch(monkeypatch, probe)
    lib = await repo.create_library(video_template=NUMBER_ONLY_TEMPLATE, name="t", path=str(tmp_path))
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
    lib = await repo.create_library(video_template=NUMBER_ONLY_TEMPLATE, name="a", path=str(tmp_path / "a"))
    other = await repo.create_library(video_template=NUMBER_ONLY_TEMPLATE, name="b", path=str(tmp_path / "b"))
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
    sizes: dict[str, VideoSize | None] = {f"X-{i}.mp4": _size(100.0) for i in range(6)}
    _patch(monkeypatch, _StopsAfterThree(sizes))
    lib = await repo.create_library(video_template=NUMBER_ONLY_TEMPLATE, name="t", path=str(tmp_path))
    assert lib.id is not None
    for i in range(6):
        await repo.create_media_file(lib.id, path=str(tmp_path / f"X-{i}.mp4"))
    handler = VideoInfoBackfillHandler(repo, HotSettings(video_info=VideoInfoConfig(probe_concurrency=1)))
    task = asyncio.create_task(handler.handle(VideoInfoBackfillPayload()))

    async def some_stored() -> bool:
        return any(m.duration is not None for m in await repo.list_media_files(limit=None))

    await wait_until(some_stored)
    task.cancel()
    with pytest.raises(asyncio.CancelledError):
        await task
    stored = [m.duration for m in await repo.list_media_files(limit=None)]
    got = sum(d is not None for d in stored)
    assert 1 <= got < 6

    probe = _Probe(sizes)
    _patch(monkeypatch, probe)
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

    review = await _dur(repo, ids[0])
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

    lib = await repo.create_library(video_template=NUMBER_ONLY_TEMPLATE, name="t", path=str(tmp_path))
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
    review = await _dur(repo, media.id)
    assert review is not None and review.verdict is IdentityVerdict.DURATION
    assert review.status is IdentityReviewStatus.PENDING
    assert review.reason == "片长不符：标称 100 分 / 实际 130 分"

    await scrape(125)
    cleared = await _dur(repo, media.id)
    assert cleared is not None and cleared.resolution is IdentityResolution.RECHECKED


# --- 其余审核项 ---


def test_zero_tolerance_reason_uses_one_decimal() -> None:
    strict = VideoInfoConfig(duration_tolerance_percent=0, duration_tolerance_minutes=0)
    precise = judge_duration(100, [6001.0], strict)
    assert precise is not None and precise.reason == "片长不符：标称 100 分 / 实际 100.0 分"
    assert precise.actual_minutes == 100.0
    rounded = judge_duration(
        100, [6001.0], VideoInfoConfig(duration_tolerance_percent=0, duration_tolerance_minutes=0.01)
    )
    assert rounded is not None and rounded.reason == "片长不符：标称 100 分 / 实际 100 分"


@pytest.mark.asyncio
async def test_sync_judges_inside_the_write_transaction(repo: Repository, tmp_path: Path) -> None:
    """判定读写事务里的标称与时长: 批量筛选用的素材过期时 (筛完后被改了) 以库里当下的值为准."""
    meta_id, (media_id,) = await _film(repo, tmp_path, "MMM-001", 100, [130 * 60.0])
    stale = await repo.duration_facts([meta_id])
    await repo.update_media_file(media_id, duration=100 * 60.0)  # 筛选之后被改成相符
    result = await repo.sync_duration_review(meta_id, tolerance_percent=10, tolerance_minutes=5)
    assert result.created == 0 and await _dur(repo, media_id) is None
    assert stale[meta_id].files[0].duration == 130 * 60.0

    await repo.update_media_file(media_id, duration=130 * 60.0)
    result = await repo.sync_duration_review(meta_id, tolerance_percent=10, tolerance_minutes=5)
    assert result.created == 1
    # 设置作为参数传入: 放宽后撤掉.
    result = await repo.sync_duration_review(meta_id, tolerance_percent=50, tolerance_minutes=5)
    assert result.cleared_files == [media_id]


@pytest.mark.asyncio
async def test_withdraw_duration_review_archives_finding_and_clears_columns(repo: Repository, tmp_path: Path) -> None:
    """Q183: 片长审核撤回 (放宽后相符) 同样把旧结论追加进 prior_findings, 本行判定 / 理由 / 片长清空."""
    meta_id, (media_id,) = await _film(repo, tmp_path, "WWW-001", 100, [130 * 60.0])
    await repo.sync_duration_review(meta_id, tolerance_percent=10, tolerance_minutes=5)
    held = await _dur(repo, media_id)
    assert held is not None and held.verdict is IdentityVerdict.DURATION and held.reason
    old_reason = held.reason
    result = await repo.sync_duration_review(meta_id, tolerance_percent=50, tolerance_minutes=5)
    assert result.cleared_files == [media_id]
    review = await _dur(repo, media_id)
    assert review is not None and review.resolution is IdentityResolution.RECHECKED
    assert review.status is IdentityReviewStatus.RESOLVED
    assert review.verdict is None and review.reason == "" and review.file_duration is None
    assert review.difference_reasons == [] and review.differences == []
    assert review.prior_findings is not None and len(review.prior_findings) == 1
    prior = review.prior_findings[0]
    assert prior["verdict"] == "duration" and prior["reason"] == old_reason and prior["settled_at"]


@pytest.mark.asyncio
async def test_scan_clears_duration_on_size_change_and_rechecks(
    repo: Repository, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """文件大小变了先把片长作废, 读成功再覆盖; 扫描结束时对时长变了的影片重新核对."""
    probe = _Probe({"NNN-001.mp4": _size(130 * 60.0)})
    _patch(monkeypatch, probe)
    lib = await repo.create_library(video_template=NUMBER_ONLY_TEMPLATE, name="t", path=str(tmp_path), write_nfo=False)
    meta = await repo.upsert_metadata(number="NNN-001", runtime=100)
    assert lib.id is not None and meta.id is not None
    (tmp_path / "NNN-001.mp4").write_bytes(b"\x00" * 10)
    media = await repo.create_media_file(
        lib.id,
        path=str(tmp_path / "NNN-001.mp4"),
        size=5,
        metadata_id=meta.id,
        duration=100 * 60.0,
        video_width=1920,
        video_height=1080,
    )
    assert media.id is not None
    handler = RefreshHandler(repo=repo, video_info=VideoInfoConfig())
    await handler.handle(RefreshPayload(library_id=lib.id, path=str(tmp_path), scrape=set()))
    stored = await repo.get_media_file(media.id)
    assert stored is not None and stored.duration == 130 * 60.0
    review = await _dur(repo, media.id)  # 新时长与标称不符: 扫描结束就核对出来
    assert review is not None and review.status is IdentityReviewStatus.PENDING

    # 内容又换了而新文件读不出: 旧片长先作废, 不留着旧值; 时长缺失不判, 待审保持 (不当成「相符」放行).
    await repo.update_media_file(media.id, size=7)
    probe.sizes.clear()
    await handler.handle(RefreshPayload(library_id=lib.id, path=str(tmp_path), scrape=set()))
    cleared = await repo.get_media_file(media.id)
    assert cleared is not None and cleared.duration is None
    kept = await _dur(repo, media.id)
    assert kept is not None and (kept.status, kept.resolution) == (IdentityReviewStatus.PENDING, None)


@pytest.mark.asyncio
async def test_refresh_video_info_rechecks_when_duration_changes(
    repo: Repository, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    probe = _Probe({"OOO-001.mp4": _size(130 * 60.0)})
    _patch(monkeypatch, probe)
    lib = await repo.create_library(video_template=NUMBER_ONLY_TEMPLATE, name="t", path=str(tmp_path))
    meta = await repo.upsert_metadata(number="OOO-001", runtime=100)
    assert lib.id is not None and meta.id is not None
    media = await repo.create_media_file(lib.id, path=str(tmp_path / "OOO-001.mp4"), metadata_id=meta.id)
    await refresh_video_info(repo, media, VideoInfoConfig())
    assert media.id is not None and await _dur(repo, media.id) is not None
    probe.sizes["OOO-001.mp4"] = _size(100 * 60.0)
    await refresh_video_info(repo, media, VideoInfoConfig())
    assert (await _dur(repo, media.id)).resolution is IdentityResolution.RECHECKED  # type: ignore[union-attr]


@pytest.mark.asyncio(loop_scope="function")
async def test_scrape_does_not_fail_open_when_check_breaks(
    repo: Repository, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """片长核对出错: 这次不排自动整理后继 (不 fail-open), 刮削本身仍成功; 核对正常时照常排."""
    from unittest.mock import AsyncMock

    from amane.config import ScrapingConfig
    from amane.crawlers.factory import CrawlerFactory
    from amane.crawlers.models import MediaMetadata
    from amane.db.models import TaskType
    from amane.handlers import ScrapeHandler, ScrapePayload
    from tests.handlers.test_scrape_chain import FakeCrawler

    lib = await repo.create_library(
        video_template=NUMBER_ONLY_TEMPLATE, name="t", path=str(tmp_path), auto_organize=True
    )
    assert lib.id is not None
    media = await repo.create_media_file(lib.id, path=str(tmp_path / "PPP-001.mp4"), duration=100 * 60.0)
    assert media.id is not None
    metadata = MediaMetadata.model_validate({"number": "PPP-001", "title": "T", "runtime": 100})
    factory = AsyncMock(spec=CrawlerFactory)
    factory.get_crawlers.return_value = {"javdb": FakeCrawler(metadata)}
    handler = ScrapeHandler(repo, factory, AsyncMock(), HotSettings(scraping=ScrapingConfig(field_priority={})))

    ok = await handler.handle(ScrapePayload(number="PPP-001", media_file_id=media.id, use_cache=set()))
    assert ok.success and [f.task_type for f in ok.followups if f.task_type is TaskType.ORGANIZE]
    assert ok.result is not None and ok.result.duration_check_failed is False
    assert "duration_check_failed" not in ok.result.model_dump(mode="json", exclude_none=True)  # 没出错时载荷里不出现

    async def boom(*_args: object, **_kwargs: object) -> None:
        raise RuntimeError("db down")

    monkeypatch.setattr("amane.handlers.scrape.check_durations", boom)
    broken = await handler.handle(ScrapePayload(number="PPP-001", media_file_id=media.id, use_cache=set()))
    assert broken.success
    assert not [f for f in broken.followups if f.task_type is TaskType.ORGANIZE]
    assert (
        broken.result is not None and broken.result.duration_check_failed is True
    )  # 结果里体现: 片长核对出错, 未排整理
    assert broken.result.model_dump(mode="json")["duration_check_failed"] is True


def _fake_media_info(monkeypatch: pytest.MonkeyPatch, *, fmt: str | None, general: object, video: object) -> None:
    from types import SimpleNamespace

    info = SimpleNamespace(
        video_tracks=[SimpleNamespace(width=1920, height=1080, frame_rate="25", duration=video)],
        general_tracks=[SimpleNamespace(format=fmt, duration=general)],
    )
    monkeypatch.setattr("amane.media.video_probe.MediaInfo.parse", lambda *_a, **_k: info)


@pytest.mark.parametrize(
    ("fmt", "general", "video", "expected"),
    [
        pytest.param("MPEG-4", 5_400_000, 5_400_000, 5400.0, id="mp4 一致"),
        pytest.param("Matroska", "5400000.000000", None, 5400.0, id="视频轨没有时长: 不交叉"),
        pytest.param("MPEG-TS", 5_400_000, 5_400_000, None, id="TS: 不取"),
        pytest.param("MPEG-PS", 5_400_000, None, None, id="PS: 不取"),
        pytest.param("BDAV", 5_400_000, None, None, id="BDAV: 不取"),
        pytest.param("MPEG-4", 5_400_000, 2_000_000, None, id="与视频轨对不上: 不取"),
        pytest.param("MPEG-4", 5_400_000, 5_402_000, 5400.0, id="差在容差内: 取"),
        pytest.param(None, 5_400_000, None, 5400.0, id="没有格式名: 取"),
    ],
)
@pytest.mark.asyncio
async def test_probe_trusts_duration_by_container_format(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    fmt: str | None,
    general: object,
    video: object,
    expected: float | None,
) -> None:
    """按 General 轨的格式判可信 (不看后缀): 名为 .mp4 的传输流照样不取."""
    from amane.media.video_probe import probe_video_size as real_probe

    path = tmp_path / "x.mp4"
    path.write_bytes(b"\x00" * 16)
    _fake_media_info(monkeypatch, fmt=fmt, general=general, video=video)
    size = await real_probe(path)
    assert size is not None and size.duration == expected


@pytest.mark.asyncio
async def test_backfill_skips_untrusted_formats_without_reading(
    repo: Repository, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    probe = _Probe({"A.mp4": _size(100.0)})
    _patch(monkeypatch, probe)
    lib = await repo.create_library(video_template=NUMBER_ONLY_TEMPLATE, name="t", path=str(tmp_path))
    assert lib.id is not None
    for name in ("A.mp4", "B.ts", "C.m2ts", "D.mpg", "E.VOB"):
        await repo.create_media_file(lib.id, path=str(tmp_path / name))
    result = await VideoInfoBackfillHandler(repo, HotSettings()).handle(VideoInfoBackfillPayload())
    assert result.result is not None
    assert (result.result.probed, result.result.untrusted, result.result.unreadable) == (1, 4, 0)
    assert probe.calls == ["A.mp4"]  # 传输流 / 节目流不读盘


@pytest.mark.asyncio
async def test_backfill_uses_task_group_and_cancels_siblings_on_error(
    repo: Repository, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    lib = await repo.create_library(video_template=NUMBER_ONLY_TEMPLATE, name="t", path=str(tmp_path))
    assert lib.id is not None
    for i in range(6):
        await repo.create_media_file(lib.id, path=str(tmp_path / f"G-{i}.mp4"))
    calls: list[str] = []

    async def failing(path: Path) -> VideoSize | None:
        calls.append(path.name)
        if path.name == "G-1.mp4":
            raise RuntimeError("disk gone")
        await asyncio.sleep(0.05)
        return _size(100.0)

    monkeypatch.setattr("amane.handlers.video_info_backfill.probe_video_size", failing)
    handler = VideoInfoBackfillHandler(repo, HotSettings(video_info=VideoInfoConfig(probe_concurrency=2)))
    with pytest.raises(ExceptionGroup) as raised:
        await handler.handle(VideoInfoBackfillPayload())
    assert any("disk gone" in str(e) for e in raised.value.exceptions)
    assert len(calls) < 6  # 一个 worker 出错, 另一个被取消, 后面的文件不再读


@pytest.mark.asyncio
async def test_copy_duration_for_legacy_nfo_uses_copy_total(repo: Repository, tmp_path: Path) -> None:
    """旧 NFO 的文件时长判据用整份副本的合计: 多段取合计, 带 cd 编号却没绑定影片时未知; 单文件取自己."""
    _, ids = await _film(repo, tmp_path, "QQQ-001", 120, [60 * 60.0, 55 * 60.0])
    assert await repo.copy_duration(ids[0]) == 115 * 60.0
    assert await repo.copy_duration(ids[1]) == 115 * 60.0
    await repo.update_media_file(ids[1], duration=None)
    assert await repo.copy_duration(ids[0]) is None  # 缺一段凑不出总长
    lib = (await repo.list_libraries())[0]
    assert lib.id is not None
    unbound_cd = await repo.create_media_file(lib.id, path=str(tmp_path / "RRR-001-cd1.mp4"), duration=60.0)
    unbound_single = await repo.create_media_file(lib.id, path=str(tmp_path / "RRR-002.mp4"), duration=90.0)
    assert unbound_cd.id is not None and unbound_single.id is not None
    assert await repo.copy_duration(unbound_cd.id) is None
    assert await repo.copy_duration(unbound_single.id) == 90.0
    assert await repo.copy_duration(99999) is None


async def _film_with_raw(
    repo: Repository, tmp_path: Path, number: str, runtime: int, duration: float, site_runtimes: dict[str, int | None]
):
    meta_id, (media_id,) = await _film(repo, tmp_path, number, runtime, [duration])
    await repo.upsert_metadata(number=number, raw={site: {"runtime": value} for site, value in site_runtimes.items()})
    return meta_id, media_id


def _gap(review) -> dict | None:
    """审核行里的差距说明 (各来源分钟数那一条另算)."""
    return next((d for d in review.differences if d.get("context") == "duration_gap"), None)


@pytest.mark.asyncio
async def test_duration_review_carries_gap_note_when_every_site_is_near_and_same_direction(
    repo: Repository, tmp_path: Path
) -> None:
    _, media_id = await _film_with_raw(repo, tmp_path, "GAP-001", 120, 135 * 60.0, {"a": 120, "b": 118})
    await check_durations(repo, DEFAULT)
    review = await _dur(repo, media_id)
    assert review is not None
    assert review.verdict is IdentityVerdict.DURATION and review.status is IdentityReviewStatus.PENDING
    assert review.differences == [
        {"field": "runtime", "nfo": 120, "online": 135},
        {"context": "duration_gap", "kind": "likely_extra", "minutes": 15},
        {"context": "site_runtimes", "text": "文件 135 分; 各来源: a 120、b 118 分; 像是加长"},  # (fork) 各来源分钟数
    ]
    rows, _ = await repo.list_identity_reviews()
    assert rows[0].review.id == review.id


@pytest.mark.asyncio
async def test_duration_review_has_no_gap_note_when_a_site_is_far_or_directions_differ(
    repo: Repository, tmp_path: Path
) -> None:
    _, far_id = await _film_with_raw(repo, tmp_path, "GAP-002", 120, 135 * 60.0, {"a": 120, "b": 60})
    _, mixed_id = await _film_with_raw(repo, tmp_path, "GAP-003", 120, 135 * 60.0, {"a": 120, "b": 150})
    await check_durations(repo, DEFAULT)
    for media_id in (far_id, mixed_id):
        review = await _dur(repo, media_id)
        assert review is not None and review.status is IdentityReviewStatus.PENDING  # 判定不受说明影响
        assert _gap(review) is None


@pytest.mark.asyncio
async def test_gap_note_ignores_barred_sites_and_refreshes_pending_review(repo: Repository, tmp_path: Path) -> None:
    _, media_id = await _film_with_raw(repo, tmp_path, "GAP-004", 120, 135 * 60.0, {"a": 120})
    await check_durations(repo, DEFAULT)
    first = await _dur(repo, media_id)
    assert first is not None and _gap(first) == {"context": "duration_gap", "kind": "likely_extra", "minutes": 15}
    # 另一个站被身份核对排除 (带 _identity 标记) 且片长差很远: 它不算数, 说明不变.
    await repo.upsert_metadata(
        number="GAP-004",
        merge_raw=True,
        raw={"a": {"runtime": 120}, "c": {"runtime": 30, "_identity": {"state": "excluded"}}},
    )
    summary = await check_durations(repo, DEFAULT)
    assert summary.refreshed == 0
    # 有效站的片长变了: 待确认的说明跟着刷新.
    await repo.upsert_metadata(
        number="GAP-004",
        merge_raw=True,
        raw={"a": {"runtime": 110}, "c": {"runtime": 30, "_identity": {"state": "excluded"}}},
    )
    summary = await check_durations(repo, DEFAULT)
    # 标称与实际都没变, 只是说明变了: 就地更新说明, 不算刷新, 更新时间与分组都不动.
    assert (summary.refreshed, summary.created) == (0, 0)
    second = await _dur(repo, media_id)
    assert second is not None and _gap(second) == {
        "context": "duration_gap",
        "kind": "likely_extra",
        "minutes": 25,
    }
    assert (second.id, second.updated_at, second.group_id) == (first.id, first.updated_at, first.group_id)
    assert second.status is IdentityReviewStatus.PENDING


@pytest.mark.asyncio
async def test_confirmed_review_stays_confirmed_when_only_gap_note_changes(repo: Repository, tmp_path: Path) -> None:
    meta_id, media_id = await _film_with_raw(repo, tmp_path, "GAP-005", 120, 135 * 60.0, {"a": 120})
    await check_durations(repo, DEFAULT)
    review = await _dur(repo, media_id)
    assert review is not None and review.id is not None
    await repo.resolve_identity(review.id, IdentityResolution.CONFIRMED)
    confirmed = await _dur(repo, media_id)
    assert confirmed is not None
    await repo.upsert_metadata(number="GAP-005", merge_raw=True, raw={"a": {"runtime": 110}})
    # 预筛会跳过这种已确认且数字没变的: 直接调写事务里的核对.
    synced = await repo.sync_duration_review(
        meta_id,
        tolerance_percent=DEFAULT.duration_tolerance_percent,
        tolerance_minutes=DEFAULT.duration_tolerance_minutes,
    )
    assert (synced.created, synced.refreshed) == (0, 0)
    after = await _dur(repo, media_id)
    assert after is not None and (after.status, after.resolution) == (
        IdentityReviewStatus.RESOLVED,
        IdentityResolution.CONFIRMED,
    )
    # 状态与更新时间不动, 展示用的说明跟着更新.
    assert after.updated_at == confirmed.updated_at
    assert _gap(after) == {"context": "duration_gap", "kind": "likely_extra", "minutes": 25}


@pytest.mark.asyncio
async def test_gap_note_ignores_legacy_nfo_and_demoted_or_disputed_sites(repo: Repository, tmp_path: Path) -> None:
    """旧 NFO 是用户文件这边的证据, 不算站 (它与文件吻合也不影响说明); 降级站是另一个商品、存疑站片长不可靠, 片长都不进计算."""
    _, nfo_id = await _film_with_raw(
        repo, tmp_path, "GAP-006", 120, 135 * 60.0, {"dmm": 120, "javbus": 118, "local_nfo": 135}
    )
    _, demoted_id = await _film_with_raw(repo, tmp_path, "GAP-007", 120, 135 * 60.0, {"dmm": 120, "javbus": 118})
    await repo.upsert_metadata(
        number="GAP-007",
        merge_raw=True,
        raw={
            "dmm": {"runtime": 120},
            "javbus": {"runtime": 118},
            "r18dev": {"runtime": 49, "_identity": {"state": "demoted"}},
            "javdb": {"runtime": 30, "_identity": {"state": "disputed"}},
        },
    )
    await check_durations(repo, DEFAULT)
    for media_id in (nfo_id, demoted_id):
        review = await _dur(repo, media_id)
        assert review is not None
        assert _gap(review) == {"context": "duration_gap", "kind": "likely_extra", "minutes": 15}

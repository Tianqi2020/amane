"""片长核对第二轮: 分集号与分组 (弱后缀 / 父目录 CDn / 中字副本)、改番号重刮、确认快照、删文件重判、未挂上的分段延后、补排整理去重."""

from __future__ import annotations

from pathlib import Path
from typing import TYPE_CHECKING

import pytest

from amane.config import VideoInfoConfig
from amane.db.models import (
    IdentityResolution,
    IdentityReviewKind,
    IdentityReviewStatus,
    MediaFileStatus,
    TaskType,
)
from amane.handlers.duration_review import check_durations, recheck_after_removal
from amane.handlers.identity import identity_gate
from amane.parsing import CopyFile, copy_groups

if TYPE_CHECKING:
    from amane.db.repository import Repository

DEFAULT = VideoInfoConfig()
MIN = 60.0


async def _dur(repo: Repository, media_id: int):
    return await repo.get_identity_review_by_media(media_id, IdentityReviewKind.DURATION)


async def _add(repo: Repository, library_id: int, path: Path, minutes: float | None, metadata_id: int | None, **kw):
    media = await repo.create_media_file(
        library_id,
        path=str(path),
        metadata_id=metadata_id,
        duration=None if minutes is None else minutes * MIN,
        **kw,
    )
    assert media.id is not None
    return media.id


async def _lib(repo: Repository, tmp_path: Path, **kw):
    lib = await repo.create_library(name="t", path=str(tmp_path), **kw)
    assert lib.id is not None
    return lib.id


def _groups(*paths: str) -> list[tuple[list[int], bool]]:
    files = [CopyFile(i + 1, 1, p, 60.0) for i, p in enumerate(paths)]
    return [([f.id for f in g], g.ambiguous) for g in copy_groups(files)]


# --- M-d: 分集号与分组 ---


def test_grouping_by_stripped_name_makes_subtitled_copy_its_own_group() -> None:
    """-C 中字副本与普通副本同目录同为 cd1 / cd2: 各自成组, 不会混着相加."""
    assert _groups("/a/X-cd1.mp4", "/a/X-cd2.mp4", "/a/X-C-cd1.mp4", "/a/X-C-cd2.mp4") == [
        ([1, 2], False),
        ([3, 4], False),
    ]


def test_grouping_parent_dir_cd_groups_by_grandparent() -> None:
    """分集号来自父目录 (CD1 / CD2 / PART1) 时按祖父目录分组; 同名文件在不同祖父目录下是不同副本."""
    assert _groups("/a/CD1/X.mp4", "/a/CD2/X.mp4", "/b/CD1/X.mp4", "/b/PART2/X.mp4") == [
        ([1, 2], False),
        ([3, 4], False),
    ]
    # 同祖父目录下另一个文件名 (中字) 是另一份副本.
    assert _groups("/a/CD1/X.mp4", "/a/CD2/X.mp4", "/a/CD1/X-C.mp4") == [([1, 2], False), ([3], False)]


def test_grouping_duplicate_or_gappy_numbers_are_ambiguous_not_summed() -> None:
    assert _groups("/a/X-cd1.mp4", "/a/X-cd1.mkv") == [([1, 2], True)]  # 分集号重复
    assert _groups("/a/X-3.mp4", "/a/X-4.mp4") == [([1, 2], True)]  # 弱后缀不是从 1 起连续
    assert _groups("/a/X-A.mp4", "/a/X-A.mkv") == [([1, 2], True)]


def test_grouping_weak_suffix_is_not_mistaken_for_parts() -> None:
    """-A / -B / -1 / -2 弱后缀: 两个一组且从 1 起连续才当分段; 孤立的一个、或与无后缀文件并存时是独立副本 (KEEP_BOTH / 重名后缀)."""
    assert _groups("/a/X-A.mp4", "/a/X-B.mp4") == [([1, 2], False)]
    assert _groups("/a/X-1.mp4", "/a/X-2.mp4") == [([1, 2], False)]
    assert _groups("/a/X-1.mp4") == [([1], False)]
    assert _groups("/a/X.mp4", "/a/X-1.mp4") == [([1], False), ([2], False)]


def test_grouping_weak_digit_followed_by_markers() -> None:
    """分集号后跟中字 / 破解标记 (X-1-U): 与解析器同口径算分段; 标记留在分组键里, 不同标记的副本各自成组."""
    assert _groups("/a/X-1-U.mp4", "/a/X-2-U.mp4", "/a/X-1.mp4", "/a/X-2.mp4") == [
        ([1, 2], False),
        ([3, 4], False),
    ]
    assert _groups("/a/X-1-C.mp4", "/a/X-2-UC.mp4") == [([1], False), ([2], False)]


@pytest.mark.asyncio
async def test_two_subtitled_and_plain_copies_each_judged_alone(repo: Repository, tmp_path: Path) -> None:
    lib = await _lib(repo, tmp_path)
    meta = await repo.upsert_metadata(number="GGG-001", runtime=120)
    assert meta.id is not None
    plain = [await _add(repo, lib, tmp_path / f"GGG-001-cd{i}.mp4", 60, meta.id) for i in (1, 2)]
    sub = [await _add(repo, lib, tmp_path / f"GGG-001-C-cd{i}.mp4", 30, meta.id) for i in (1, 2)]  # 合计 60 分: 不符
    summary = await check_durations(repo, DEFAULT)
    assert summary.created == 1
    assert await _dur(repo, sub[0]) is not None and await _dur(repo, plain[0]) is None
    for media_id in plain + sub:
        media = await repo.get_media_file(media_id)
        assert media is not None
        assert (await identity_gate(repo, media) is not None) is (media_id in sub)


@pytest.mark.asyncio
async def test_ambiguous_group_is_not_judged_and_copy_duration_unknown(repo: Repository, tmp_path: Path) -> None:
    lib = await _lib(repo, tmp_path)
    meta = await repo.upsert_metadata(number="HHH-002", runtime=120)
    assert meta.id is not None
    a = await _add(repo, lib, tmp_path / "HHH-002-cd1.mp4", 10, meta.id)
    await _add(repo, lib, tmp_path / "HHH-002-cd1.mkv", 10, meta.id)
    assert (await check_durations(repo, DEFAULT)).created == 0  # 分集号重复: 不判 (放行方向, 见文档)
    assert await repo.copy_duration(a) is None  # 旧 NFO 的文件时长判据同样不用


@pytest.mark.asyncio
async def test_copy_duration_uses_same_grouping_for_legacy_nfo(repo: Repository, tmp_path: Path) -> None:
    """L4: 旧 NFO 的文件时长按同一套分组: 中字副本不与普通副本相加, 父目录 CDn 分段相加."""
    lib = await _lib(repo, tmp_path)
    meta = await repo.upsert_metadata(number="III-002", runtime=120)
    assert meta.id is not None
    plain = await _add(repo, lib, tmp_path / "III-002-cd1.mp4", 60, meta.id)
    await _add(repo, lib, tmp_path / "III-002-cd2.mp4", 60, meta.id)
    sub = await _add(repo, lib, tmp_path / "III-002-C-cd1.mp4", 30, meta.id)
    assert await repo.copy_duration(plain) == 120 * MIN
    assert await repo.copy_duration(sub) == 30 * MIN
    (tmp_path / "d1").mkdir()
    (tmp_path / "d2").mkdir()
    d1 = await _add(repo, lib, tmp_path / "d1" / "CD1" / "III-002.mp4", 50, meta.id)
    d2 = await _add(repo, lib, tmp_path / "d1" / "CD2" / "III-002.mp4", 40, meta.id)
    assert await repo.copy_duration(d1) == await repo.copy_duration(d2) == 90 * MIN


# --- LOW3: 同目录还有没挂上影片的分段先不判 ---


@pytest.mark.asyncio
async def test_group_deferred_while_sibling_part_unscraped(repo: Repository, tmp_path: Path) -> None:
    lib = await _lib(repo, tmp_path)
    meta = await repo.upsert_metadata(number="JJJ-002", runtime=120)
    assert meta.id is not None
    first = await _add(repo, lib, tmp_path / "JJJ-002-cd1.mp4", 60, meta.id)
    second = await _add(repo, lib, tmp_path / "JJJ-002-cd2.mp4", 60, None)  # 还没刮削 / 没挂上影片
    assert (await check_durations(repo, DEFAULT)).created == 0  # cd1 单独看是 60 分, 不能判不符
    await repo.update_media_file(second, metadata_id=meta.id)
    assert (await check_durations(repo, DEFAULT, [meta.id])).created == 0  # 凑齐后合计 120 分: 相符
    assert await _dur(repo, first) is None
    # 别的目录里同名的未刮削文件不算同伴: cd1 照常单独判 (60 分对 120 分: 不符).
    (tmp_path / "other").mkdir()
    await _add(repo, lib, tmp_path / "other" / "JJJ-003-cd2.mp4", 60, None)
    meta3 = await repo.upsert_metadata(number="JJJ-003", runtime=120)
    assert meta3.id is not None
    alone = await _add(repo, lib, tmp_path / "JJJ-003-cd1.mp4", 60, meta3.id)
    assert (await check_durations(repo, DEFAULT, [meta3.id])).created == 1 and await _dur(repo, alone) is not None
    meta4 = await repo.upsert_metadata(number="JJJ-004", runtime=200)
    assert meta4.id is not None
    await _add(repo, lib, tmp_path / "JJJ-004.mp4", 60, meta4.id)
    assert (await check_durations(repo, DEFAULT, [meta4.id])).created == 1  # 不带分集号的不延后


# --- H-a: 改番号重刮后旧审核撤销 ---


@pytest.mark.asyncio
async def test_rescrape_to_matching_metadata_withdraws_old_review_and_organizes(
    repo: Repository, tmp_path: Path
) -> None:
    lib = await _lib(repo, tmp_path, auto_organize=True)
    old = await repo.upsert_metadata(number="KKK-002", runtime=100)
    new = await repo.upsert_metadata(number="KKK-002B", runtime=130)
    assert old.id is not None and new.id is not None
    media_id = await _add(repo, lib, tmp_path / "KKK-002.mp4", 130, old.id, status=MediaFileStatus.SCRAPED)
    assert (await check_durations(repo, DEFAULT)).created == 1
    review = await _dur(repo, media_id)
    assert review is not None and review.metadata_id == old.id

    # 改番号重刮: 文件改挂到标称 130 分的影片. 只重判新影片 (刮削钩子的做法) 也要撤掉旧审核并补排整理.
    await repo.update_media_file(media_id, metadata_id=new.id)
    summary = await check_durations(repo, DEFAULT, [new.id])
    after = await _dur(repo, media_id)
    assert after is not None and after.status is IdentityReviewStatus.RESOLVED
    assert after.resolution is IdentityResolution.RECHECKED and after.metadata_id == new.id
    assert summary.cleared_files == [media_id] and len(summary.organize_tasks) == 1
    media = await repo.get_media_file(media_id)
    assert media is not None and await identity_gate(repo, media) is None


@pytest.mark.asyncio
async def test_rescrape_to_still_mismatching_metadata_updates_review_metadata(repo: Repository, tmp_path: Path) -> None:
    lib = await _lib(repo, tmp_path)
    old = await repo.upsert_metadata(number="KKK-003", runtime=100)
    new = await repo.upsert_metadata(number="KKK-003B", runtime=60)
    assert old.id is not None and new.id is not None
    media_id = await _add(repo, lib, tmp_path / "KKK-003.mp4", 130, old.id)
    await check_durations(repo, DEFAULT)
    await repo.update_media_file(media_id, metadata_id=new.id)
    await check_durations(repo, DEFAULT, [new.id])
    review = await _dur(repo, media_id)
    assert review is not None and review.status is IdentityReviewStatus.PENDING
    assert review.metadata_id == new.id and review.differences[0]["nfo"] == 60
    # 旧影片这头 (全库重判) 不会再动它.
    await check_durations(repo, DEFAULT)
    again = await _dur(repo, media_id)
    assert again is not None and again.status is IdentityReviewStatus.PENDING and again.metadata_id == new.id


@pytest.mark.asyncio
async def test_unbound_file_review_withdrawn_via_old_metadata(repo: Repository, tmp_path: Path) -> None:
    """文件不再挂任何影片 (撤销绑定): 审核记的旧影片那头把它撤掉."""
    lib = await _lib(repo, tmp_path)
    meta = await repo.upsert_metadata(number="KKK-004", runtime=100)
    assert meta.id is not None
    media_id = await _add(repo, lib, tmp_path / "KKK-004.mp4", 130, meta.id)
    await check_durations(repo, DEFAULT)
    await repo.update_media_file(media_id, metadata_id=None)
    summary = await check_durations(repo, DEFAULT)
    after = await _dur(repo, media_id)
    assert after is not None and after.resolution is IdentityResolution.RECHECKED
    assert summary.cleared_files == [media_id]


# --- M-a: 确认过的片长审核 ---


@pytest.mark.asyncio
async def test_confirmed_stays_only_for_same_metadata_and_snapshot(repo: Repository, tmp_path: Path) -> None:
    lib = await _lib(repo, tmp_path)
    meta = await repo.upsert_metadata(number="LLL-002", runtime=100)
    other = await repo.upsert_metadata(number="LLL-002B", runtime=100)
    assert meta.id is not None and other.id is not None
    media_id = await _add(repo, lib, tmp_path / "LLL-002.mp4", 130, meta.id)
    await check_durations(repo, DEFAULT)
    review = await _dur(repo, media_id)
    assert review is not None and review.id is not None
    await repo.resolve_identity(review.id, IdentityResolution.CONFIRMED)
    assert (await check_durations(repo, DEFAULT)).created == 0  # 同影片同数字: 保持确认
    assert (await _dur(repo, media_id)).resolution is IdentityResolution.CONFIRMED  # type: ignore[union-attr]

    # 标称片长变了 (重刮): 确认作废, 转回待审.
    await repo.upsert_metadata(number="LLL-002", runtime=70)
    assert (await check_durations(repo, DEFAULT)).created == 1
    back = await _dur(repo, media_id)
    assert back is not None and back.status is IdentityReviewStatus.PENDING and back.differences[0]["nfo"] == 70
    await repo.resolve_identity(back.id or 0, IdentityResolution.CONFIRMED)

    # 实际时长变了: 转回待审.
    await repo.update_media_file(media_id, duration=150 * MIN)
    assert (await check_durations(repo, DEFAULT)).created == 1
    again = await _dur(repo, media_id)
    assert again is not None and again.status is IdentityReviewStatus.PENDING
    await repo.resolve_identity(again.id or 0, IdentityResolution.CONFIRMED)

    # 改挂另一部影片 (同样不符): 确认不跟过去.
    await repo.update_media_file(media_id, metadata_id=other.id)
    assert (await check_durations(repo, DEFAULT, [other.id])).created == 1
    moved = await _dur(repo, media_id)
    assert moved is not None and moved.status is IdentityReviewStatus.PENDING and moved.metadata_id == other.id


@pytest.mark.asyncio
async def test_confirmed_unchanged_does_not_open_write_transaction(
    repo: Repository, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """LOW5: 预筛排除确认过且没变的影片, 不为它调 sync_duration_review."""
    lib = await _lib(repo, tmp_path)
    meta = await repo.upsert_metadata(number="LLL-003", runtime=100)
    assert meta.id is not None
    media_id = await _add(repo, lib, tmp_path / "LLL-003.mp4", 130, meta.id)
    await check_durations(repo, DEFAULT)
    await repo.resolve_identity((await _dur(repo, media_id)).id or 0, IdentityResolution.CONFIRMED)  # type: ignore[union-attr]
    calls: list[int] = []
    original = repo.sync_duration_review

    async def spy(metadata_id: int, **kwargs: float):
        calls.append(metadata_id)
        return await original(metadata_id, **kwargs)

    monkeypatch.setattr(repo, "sync_duration_review", spy)
    await check_durations(repo, DEFAULT)
    assert calls == []


# --- M-b: 删文件后重判 / 门卡查整组 ---


@pytest.mark.asyncio
async def test_removing_primary_part_rechecks_remaining_group(repo: Repository, tmp_path: Path) -> None:
    """审核挂在组内编号最小的文件上; 它被删 (级联删审核) 后, 剩下的分段要重判并重新挂上审核, 门卡仍拦着."""
    lib = await _lib(repo, tmp_path)
    meta = await repo.upsert_metadata(number="MMM-001", runtime=120)
    assert meta.id is not None
    first = await _add(repo, lib, tmp_path / "MMM-001-cd1.mp4", 30, meta.id)
    second = await _add(repo, lib, tmp_path / "MMM-001-cd2.mp4", 30, meta.id)
    third = await _add(repo, lib, tmp_path / "MMM-001-cd3.mp4", 30, meta.id)
    await check_durations(repo, DEFAULT)
    assert await _dur(repo, first) is not None
    assert await repo.delete_media_file(
        first
    )  # 生产库外键开着, 审核随行级联删除; 测试库外键关着, 记录残留 (两种都要对)
    media = await repo.get_media_file(second)
    assert media is not None and await identity_gate(repo, media) is None  # 记录随行删了, 在重判前门卡是空的
    await recheck_after_removal(repo, DEFAULT, [meta.id])
    review = await _dur(repo, second)
    assert review is not None and review.status is IdentityReviewStatus.PENDING
    for media_id in (second, third):
        media = await repo.get_media_file(media_id)
        assert media is not None and await identity_gate(repo, media) is not None


@pytest.mark.asyncio
async def test_removing_part_that_completes_the_copy_clears_review(repo: Repository, tmp_path: Path) -> None:
    """删掉多出来的那份副本后, 剩下的一份相符: 撤掉待审并补排整理."""
    lib = await _lib(repo, tmp_path, auto_organize=True)
    meta = await repo.upsert_metadata(number="MMM-002", runtime=100)
    assert meta.id is not None
    good = await _add(repo, lib, tmp_path / "MMM-002.mp4", 100, meta.id, status=MediaFileStatus.SCRAPED)
    bad = await _add(repo, lib, tmp_path / "MMM-002-U.mp4", 200, meta.id, status=MediaFileStatus.SCRAPED)
    await check_durations(repo, DEFAULT)
    assert await _dur(repo, bad) is not None and await _dur(repo, good) is None
    assert await repo.delete_media_file(bad)
    await recheck_after_removal(repo, DEFAULT, [meta.id])
    leftover = await _dur(repo, bad)  # 外键开着时已随行删除; 关着时残留, 也要被撤掉
    assert leftover is None or leftover.status is IdentityReviewStatus.RESOLVED
    media = await repo.get_media_file(good)
    assert media is not None and await identity_gate(repo, media) is None


@pytest.mark.asyncio
async def test_gate_checks_every_file_id_in_group(repo: Repository, tmp_path: Path) -> None:
    """记录挂在组内非第一个文件上 (旧数据 / 组成变化) 时, 门卡照样拦整组."""
    lib = await _lib(repo, tmp_path)
    meta = await repo.upsert_metadata(number="MMM-003", runtime=120)
    assert meta.id is not None
    first = await _add(repo, lib, tmp_path / "MMM-003-cd1.mp4", 30, meta.id)
    second = await _add(repo, lib, tmp_path / "MMM-003-cd2.mp4", 30, meta.id)
    await check_durations(repo, DEFAULT)
    review = await _dur(repo, first)
    assert review is not None and review.id is not None
    # 把记录改挂到第二段上 (模拟组成变化后的残留).
    async with repo._write_session() as session:
        row = await session.get(type(review), review.id)
        assert row is not None
        row.media_file_id = second
        session.add(row)
        await session.commit()
    for media_id in (first, second):
        media = await repo.get_media_file(media_id)
        assert media is not None and await identity_gate(repo, media) is not None


# --- M-c / LOW1: 每部影片判完立刻补排, 已排队的不重复 ---


@pytest.mark.asyncio
async def test_organize_enqueued_per_metadata_not_after_whole_batch(
    repo: Repository, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    lib = await _lib(repo, tmp_path, auto_organize=True)
    metas = []
    for n in ("NNN-001", "NNN-002"):
        m = await repo.upsert_metadata(number=n, runtime=100)
        assert m.id is not None
        metas.append(m.id)
        media_id = await _add(repo, lib, tmp_path / f"{n}.mp4", 130, m.id, status=MediaFileStatus.SCRAPED)
        assert media_id
    await check_durations(repo, DEFAULT)
    for meta_id in metas:
        await repo.update_media_file((await repo.get_media_by_metadata_id(meta_id))[0].id or 0, duration=100 * MIN)
    events: list[str] = []
    sync = repo.sync_duration_review
    enqueue = repo.enqueue_organize

    async def spy_sync(metadata_id: int, **kw: float):
        events.append(f"sync{metadata_id}")
        return await sync(metadata_id, **kw)

    async def spy_task(payload, priority: int = 0, **kw: int | None):
        events.append("organize")
        return await enqueue(payload, priority, **kw)

    monkeypatch.setattr(repo, "sync_duration_review", spy_sync)
    monkeypatch.setattr(repo, "enqueue_organize", spy_task)
    await check_durations(repo, DEFAULT)
    assert events == [f"sync{metas[0]}", "organize", f"sync{metas[1]}", "organize"]


@pytest.mark.asyncio
async def test_organize_not_requeued_for_files_with_queued_task_and_exclusion(repo: Repository, tmp_path: Path) -> None:
    from amane.handlers.duration_review import enqueue_organize_for_files

    lib = await _lib(repo, tmp_path, auto_organize=True)
    meta = await repo.upsert_metadata(number="NNN-003", runtime=100)
    assert meta.id is not None
    ids = [
        await _add(repo, lib, tmp_path / f"NNN-003-cd{i}.mp4", 50, meta.id, status=MediaFileStatus.SCRAPED)
        for i in (1, 2, 3)
    ]
    first = await enqueue_organize_for_files(repo, ids, exclude=[ids[0]])
    assert len(first) == 1
    assert (await repo.list_tasks(task_types=[TaskType.ORGANIZE]))[0].payload["media_file_ids"] == ids[1:]
    again = await enqueue_organize_for_files(repo, ids)
    assert len(again) == 2  # 既有任务 (复用) + 为 ids[0] 新建的
    payloads = sorted(t.payload["media_file_ids"] for t in await repo.list_tasks(task_types=[TaskType.ORGANIZE]))
    assert payloads == [[ids[0]], ids[1:]]
    await enqueue_organize_for_files(repo, ids)  # 全都已排队: 不再新建
    assert len(await repo.list_tasks(task_types=[TaskType.ORGANIZE])) == 2


@pytest.mark.asyncio
async def test_organize_not_enqueued_while_test_mode_undo_pending(repo: Repository, tmp_path: Path) -> None:
    from amane.handlers.duration_review import enqueue_organize_for_files, release_completed_copy

    lib = await _lib(repo, tmp_path, auto_organize=True)
    meta = await repo.upsert_metadata(number="NNN-004", runtime=100)
    assert meta.id is not None
    ids = [
        await _add(repo, lib, tmp_path / f"NNN-004-cd{i}.mp4", 50, meta.id, status=MediaFileStatus.SCRAPED)
        for i in (1, 2)
    ]
    undo = await repo.create_task(TaskType.TEST_MODE_UNDO, {})
    assert undo.id is not None
    assert await enqueue_organize_for_files(repo, ids) == []
    assert await release_completed_copy(repo, ids[0]) == []
    assert await repo.list_tasks(task_types=[TaskType.ORGANIZE]) == []
    await repo.delete_task(undo.id)  # 撤回不在排队 / 运行了: 照常补排
    assert len(await enqueue_organize_for_files(repo, ids)) == 1


@pytest.mark.asyncio
async def test_failed_unbound_sibling_does_not_defer_group(repo: Repository, tmp_path: Path) -> None:
    lib = await _lib(repo, tmp_path)
    meta = await repo.upsert_metadata(number="JJJ-005", runtime=120)
    assert meta.id is not None
    first = await _add(repo, lib, tmp_path / "JJJ-005-cd1.mp4", 60, meta.id)
    second = await _add(repo, lib, tmp_path / "JJJ-005-cd2.mp4", 60, None, status=MediaFileStatus.PENDING)
    assert await repo.duration_segments_pending(first)  # 还没刮完: 暂缓
    await repo.update_media_file(second, status=MediaFileStatus.FAILED)
    assert not await repo.duration_segments_pending(first)  # 刮失败了: 不再等它


# --- 删文件路径接入重判 ---


@pytest.mark.asyncio
async def test_refresh_and_cleanup_removal_recheck_durations(repo: Repository, tmp_path: Path) -> None:
    from amane.handlers import CleanupHandler, CleanupPayload, RefreshHandler, RefreshPayload
    from amane.handlers.models import ScanMode

    lib = await _lib(repo, tmp_path)
    meta = await repo.upsert_metadata(number="OOO-010", runtime=100)
    assert meta.id is not None
    keep = tmp_path / "OOO-010.mp4"
    keep.write_bytes(b"x")
    keep_id = await _add(repo, lib, keep, 100, meta.id, size=1)
    gone_id = await _add(repo, lib, tmp_path / "OOO-010-U.mp4", 200, meta.id)  # 盘上没有: 不符的那份副本
    await check_durations(repo, DEFAULT)
    assert (await _dur(repo, gone_id)).status is IdentityReviewStatus.PENDING  # type: ignore[union-attr]

    handler = RefreshHandler(repo=repo, video_info=DEFAULT)
    await handler.handle(
        RefreshPayload(library_id=lib, path=str(tmp_path), scrape=set(), scan={ScanMode.add, ScanMode.remove})
    )
    assert await repo.get_media_file(gone_id) is None
    leftover = await _dur(repo, gone_id)
    assert leftover is None or leftover.status is IdentityReviewStatus.RESOLVED
    assert await repo.get_media_file(keep_id) is not None

    # 清理任务: 同样删完重判.
    gone2 = await _add(repo, lib, tmp_path / "OOO-010-LEAK.mp4", 200, meta.id)
    await check_durations(repo, DEFAULT)
    assert (await _dur(repo, gone2)).status is IdentityReviewStatus.PENDING  # type: ignore[union-attr]
    from amane.media import ResourceStore  # noqa: F401

    cleanup = CleanupHandler(repo=repo, resource_store=None, video_info=DEFAULT)  # type: ignore[arg-type]
    result = await cleanup.handle(CleanupPayload(remove_missing_files=True, remove_unreferenced_resources=False))
    assert result.success
    leftover2 = await _dur(repo, gone2)
    assert leftover2 is None or leftover2.status is IdentityReviewStatus.RESOLVED


@pytest.mark.asyncio
async def test_runtime_from_old_nfo_only_is_not_judged_and_old_review_is_withdrawn(
    repo: Repository, tmp_path: Path
) -> None:
    """Q407: 标称片长只来自旧 NFO 时不判「片长不符」; 以前据此挂的待审撤掉."""
    lib = await _lib(repo, tmp_path)
    meta = await repo.upsert_metadata(number="KKK-007", runtime=999, field_sources={"runtime": "dmm"})
    assert meta.id is not None
    media_id = await _add(repo, lib, tmp_path / "KKK-007.mp4", 30, meta.id, status=MediaFileStatus.SCRAPED)
    assert (await check_durations(repo, DEFAULT)).created == 1

    await repo.upsert_metadata(number="KKK-007", field_sources={"runtime": "local_nfo"})
    summary = await check_durations(repo, DEFAULT)

    after = await _dur(repo, media_id)
    assert after is not None and after.resolution is IdentityResolution.RECHECKED
    assert summary.cleared_files == [media_id]
    assert (await check_durations(repo, DEFAULT)).created == 0

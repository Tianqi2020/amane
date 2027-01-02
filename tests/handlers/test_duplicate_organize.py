"""ORGANIZE 的重复影片检查: 库里已有同番号同版本的文件时不整理并记待确认项."""

from pathlib import Path
from typing import TYPE_CHECKING, cast

import pytest

from amane.config import HotSettings, NfoConfig
from amane.db.models import DuplicateResolution, DuplicateReviewStatus, MediaFile, MediaFileStatus
from amane.handlers import OrganizeHandler, OrganizePayload
from amane.handlers import duplicates as duplicate_handlers
from amane.handlers.file import record_nfo_version_as_mosaic
from amane.media import ResourceStore
from amane.observability.models import OrganizeConflictReason
from amane.organize import duplicates as duplicates_module
from amane.organize.duplicates import is_amane_nfo as real_is_amane_nfo
from amane.organize.worklog import WorkResult
from amane.parsing import Mosaic, version_folders
from amane.parsing.nfo_files import is_nfo_backup
from tests.helpers import NUMBER_ONLY_TEMPLATE

if TYPE_CHECKING:
    from amane.db.repository import Repository
    from amane.net.http import WebClient

NUMBER = "AIAV-001"


@pytest.fixture(autouse=True)
def amane_nfo(monkeypatch: pytest.MonkeyPatch) -> None:
    """视频旁的 (非备份) NFO 当成 Amane 写的 (版本标记只读 Amane 写的 NFO); 旧 NFO 不读的用例自己还原."""
    monkeypatch.setattr(duplicates_module, "is_amane_nfo", lambda path: not is_nfo_backup(path))


async def _library(repo: Repository, tmp_path: Path, name: str = "lib") -> tuple[int, Path]:
    root = tmp_path / name
    root.mkdir()
    lib = await repo.create_library(
        video_template=NUMBER_ONLY_TEMPLATE, name=name, path=str(root), write_nfo=False, copy_resources=[]
    )
    assert lib.id is not None
    return lib.id, root


async def _file(
    repo: Repository, lib_id: int, root: Path, meta_id: int, relative: str, *, on_disk: bool = True
) -> tuple[int, Path]:
    video = root / relative
    video.parent.mkdir(parents=True, exist_ok=True)
    if on_disk:
        video.write_bytes(b"v")
    media = await repo.create_media_file(
        lib_id, path=str(video), number=NUMBER, status=MediaFileStatus.SCRAPED, metadata_id=meta_id
    )
    assert media.id is not None
    return media.id, video


async def _metadata(repo: Repository) -> int:
    meta = await repo.upsert_metadata(number=NUMBER)
    assert meta.id is not None
    return meta.id


async def _run(repo: Repository, store: ResourceStore, lib_id: int, *media_ids: int, check: bool = True):
    handler = OrganizeHandler(repo, HotSettings(nfo=NfoConfig(duplicate_check=check)), store, cast("WebClient", None))
    result = await handler.handle(OrganizePayload(library_id=lib_id, media_file_ids=list(media_ids)))
    assert result.success is True and result.result is not None
    return result.result


async def _media(repo: Repository, media_id: int) -> MediaFile:
    media = await repo.get_media_file(media_id)
    assert media is not None
    return media


@pytest.mark.asyncio(loop_scope="function")
async def test_switch_off_organizes_as_usual(repo: Repository, resource_store: ResourceStore, tmp_path: Path) -> None:
    lib_id, root = await _library(repo, tmp_path)
    meta_id = await _metadata(repo)
    await _file(repo, lib_id, root, meta_id, f"old/{NUMBER}.mp4")
    new_id, video = await _file(repo, lib_id, root, meta_id, f"inbox/{NUMBER} a.mp4")
    result = await _run(repo, resource_store, lib_id, new_id, check=False)
    assert (result.organized, result.conflicted) == (1, 0)
    assert not video.exists()
    assert await repo.get_duplicate_review_by_media(new_id) is None


@pytest.mark.asyncio(loop_scope="function")
async def test_duplicate_holds_file(repo: Repository, resource_store: ResourceStore, tmp_path: Path) -> None:
    lib_id, root = await _library(repo, tmp_path)
    meta_id = await _metadata(repo)
    old_id, old = await _file(repo, lib_id, root, meta_id, f"old/{NUMBER}.mp4")
    new_id, video = await _file(repo, lib_id, root, meta_id, f"inbox/{NUMBER} a.mp4")
    result = await _run(repo, resource_store, lib_id, new_id)
    assert (result.organized, result.conflicted) == (0, 1)
    conflict = result.conflicts[0]
    assert (conflict.reason, conflict.path, conflict.target) == (
        OrganizeConflictReason.duplicate,
        str(video),
        str(old),
    )
    # 不移动, 不写 NFO, 不放图片.
    assert video.exists() and (await _media(repo, new_id)).path == str(video)
    assert sorted(p.name for p in video.parent.iterdir()) == [video.name]
    review = await repo.get_duplicate_review_by_media(new_id)
    assert review is not None
    assert (review.status, review.other_media_file_id, review.path, review.other_path) == (
        DuplicateReviewStatus.PENDING,
        old_id,
        str(video),
        str(old),
    )


@pytest.mark.asyncio(loop_scope="function")
async def test_same_batch_holds_only_one(repo: Repository, resource_store: ResourceStore, tmp_path: Path) -> None:
    lib_id, root = await _library(repo, tmp_path)
    meta_id = await _metadata(repo)
    first, _ = await _file(repo, lib_id, root, meta_id, f"inbox/{NUMBER} a.mp4")
    second, _ = await _file(repo, lib_id, root, meta_id, f"inbox/{NUMBER} b.mp4")
    result = await _run(repo, resource_store, lib_id, first, second)
    assert (result.organized, result.conflicted) == (1, 1)
    held = [i for i in (first, second) if await repo.get_duplicate_review_by_media(i) is not None]
    assert held == [first]


@pytest.mark.asyncio(loop_scope="function")
async def test_existing_file_in_other_library_holds(
    repo: Repository, resource_store: ResourceStore, tmp_path: Path
) -> None:
    lib_id, root = await _library(repo, tmp_path)
    other_lib, other_root = await _library(repo, tmp_path, "other")
    meta_id = await _metadata(repo)
    old_id, _ = await _file(repo, other_lib, other_root, meta_id, f"{NUMBER}.mp4")
    new_id, _ = await _file(repo, lib_id, root, meta_id, f"inbox/{NUMBER} a.mp4")
    result = await _run(repo, resource_store, lib_id, new_id)
    assert result.conflicted == 1
    review = await repo.get_duplicate_review_by_media(new_id)
    assert review is not None and review.other_media_file_id == old_id


@pytest.mark.asyncio(loop_scope="function")
@pytest.mark.parametrize(
    ("existing", "on_disk"),
    [
        (f"old/{NUMBER}-U.mp4", True),  # 破解版与有码版不是同一版本
        (f"old/{NUMBER}-CD2.mp4", True),  # 新文件是 CD1
        (f"old/{NUMBER}.mp4", False),  # 行还在, 磁盘上已没有
        (f".amane_trash/20260101-000000/{NUMBER}.mp4", True),  # 保留目录
    ],
)
async def test_non_duplicate_organizes(
    repo: Repository, resource_store: ResourceStore, tmp_path: Path, existing: str, on_disk: bool
) -> None:
    lib_id, root = await _library(repo, tmp_path)
    meta_id = await _metadata(repo)
    await _file(repo, lib_id, root, meta_id, existing, on_disk=on_disk)
    new_id, _ = await _file(repo, lib_id, root, meta_id, f"inbox/{NUMBER}-CD1.mp4")
    result = await _run(repo, resource_store, lib_id, new_id)
    assert (result.organized, result.conflicted) == (1, 0)
    assert await repo.get_duplicate_review_by_media(new_id) is None


@pytest.mark.asyncio(loop_scope="function")
async def test_keep_both_passes_until_third_copy(
    repo: Repository, resource_store: ResourceStore, tmp_path: Path
) -> None:
    lib_id, root = await _library(repo, tmp_path)
    meta_id = await _metadata(repo)
    old_id, _ = await _file(repo, lib_id, root, meta_id, f"old/{NUMBER}.mp4")
    new_id, _ = await _file(repo, lib_id, root, meta_id, f"inbox/{NUMBER} a.mp4")
    await _run(repo, resource_store, lib_id, new_id)
    review = await repo.get_duplicate_review_by_media(new_id)
    assert review is not None and review.id is not None
    await repo.resolve_duplicate(review.id, DuplicateResolution.KEEP_BOTH, [old_id])

    result = await _run(repo, resource_store, lib_id, new_id)
    assert (result.organized, result.conflicted) == (1, 0)

    # 已批准并存的一对, 之后整理旧文件时不反向拦下; 撞名的按多版本名落盘 (「两个都留」).
    result = await _run(repo, resource_store, lib_id, old_id)
    assert (result.organized, result.conflicted) == (1, 0)
    kept = [await repo.get_media_file(i) for i in (new_id, old_id)]
    assert len({m.path for m in kept if m is not None}) == 2
    assert await repo.get_duplicate_review_by_media(old_id) is None

    # 出现第三份, 候选超出批准范围, 再次拦下并回到待确认.
    third_id, _ = await _file(repo, lib_id, root, meta_id, f"inbox/{NUMBER} c.mp4")
    third = await _run(repo, resource_store, lib_id, third_id)
    assert third.conflicted == 1
    held = await repo.get_duplicate_review_by_media(third_id)
    assert held is not None and held.status is DuplicateReviewStatus.PENDING

    # 第一份的批准只记了当时的候选: 它自己再被整理时, 第三份已在待确认中, 不算候选.
    again = await repo.get_duplicate_review_by_media(new_id)
    assert again is not None and again.approved_other_ids == [old_id]


@pytest.mark.asyncio(loop_scope="function")
async def test_existing_file_removed_marks_source_changed(
    repo: Repository, resource_store: ResourceStore, tmp_path: Path
) -> None:
    lib_id, root = await _library(repo, tmp_path)
    meta_id = await _metadata(repo)
    old_id, _ = await _file(repo, lib_id, root, meta_id, f"old/{NUMBER}.mp4")
    new_id, video = await _file(repo, lib_id, root, meta_id, f"inbox/{NUMBER} a.mp4")
    await _run(repo, resource_store, lib_id, new_id)
    assert await repo.delete_media_file(old_id)

    result = await _run(repo, resource_store, lib_id, new_id)
    assert (result.organized, result.conflicted) == (1, 0)
    assert not video.exists()
    review = await repo.get_duplicate_review_by_media(new_id)
    assert review is not None
    assert (review.status, review.resolution) == (DuplicateReviewStatus.RESOLVED, DuplicateResolution.SOURCE_CHANGED)


def _nfo(video: Path, tag: str | None) -> None:
    body = f"<tag>{tag}</tag>" if tag else ""
    video.with_suffix(".nfo").write_text(f"<movie><title>t</title>{body}</movie>", encoding="utf-8")


@pytest.mark.asyncio(loop_scope="function")
@pytest.mark.parametrize(
    ("new_tag", "old_tag", "held"),
    [
        ("流出", None, False),  # NFO 标流出与普通版不是同一版本
        ("流出", "leaked", True),
        (None, None, True),  # 都没有标记
        ("无码", "破解", True),  # 只写无码、没写流出的是破解
        ("无码", "流出", False),
        ("AI破解", None, True),  # 整部片的标签, 不当作这一份的标记
    ],
)
async def test_version_from_nfo_across_libraries(
    repo: Repository,
    resource_store: ResourceStore,
    tmp_path: Path,
    new_tag: str | None,
    old_tag: str | None,
    held: bool,
) -> None:
    lib_id, root = await _library(repo, tmp_path, "new")
    other_lib, other_root = await _library(repo, tmp_path, "old")
    meta_id = await _metadata(repo)
    _, old_video = await _file(repo, other_lib, other_root, meta_id, f"{NUMBER}.mp4")
    _nfo(old_video, old_tag)
    new_id, new_video = await _file(repo, lib_id, root, meta_id, f"inbox/{NUMBER} a.mp4")
    _nfo(new_video, new_tag)
    result = await _run(repo, resource_store, lib_id, new_id)
    assert result.conflicted == int(held)
    assert (await repo.get_duplicate_review_by_media(new_id) is not None) is held


@pytest.mark.asyncio(loop_scope="function")
@pytest.mark.parametrize(("new_minutes", "held"), [(50, True), (118, False)])
async def test_different_version_held_only_when_duration_differs(
    repo: Repository, resource_store: ResourceStore, tmp_path: Path, new_minutes: int, held: bool
) -> None:
    """版本不同: 实测时长差得很多 (内容明显不同) 才拦, 时长相近不拦; NFO 里的演员不参与比对."""
    lib_id, root = await _library(repo, tmp_path)
    meta_id = await _metadata(repo)
    old_id, old_video = await _file(repo, lib_id, root, meta_id, f"old/{NUMBER}.mp4")
    _nfo(old_video, "流出")
    await repo.update_media_file(old_id, duration=120 * 60.0)
    new_id, new_video = await _file(repo, lib_id, root, meta_id, f"inbox/{NUMBER} a.mp4")
    new_video.with_suffix(".nfo").write_text("<movie><actor><name>乙</name></actor></movie>", encoding="utf-8")
    await repo.update_media_file(new_id, duration=new_minutes * 60.0)
    result = await _run(repo, resource_store, lib_id, new_id)
    assert result.conflicted == int(held)
    assert (await repo.get_duplicate_review_by_media(new_id) is not None) is held


@pytest.mark.asyncio(loop_scope="function")
async def test_old_nfo_version_mark_does_not_split_versions(
    repo: Repository, resource_store: ResourceStore, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """库里已有文件旁是旧 NFO (不是 Amane 写的) 标了「流出」: 不算版本, 两份仍是同一版本, 照常拦成重复."""
    monkeypatch.setattr(duplicates_module, "is_amane_nfo", real_is_amane_nfo)  # 还原成真判断 (成果清单里没有这份 NFO)
    lib_id, root = await _library(repo, tmp_path)
    meta_id = await _metadata(repo)
    _, old_video = await _file(repo, lib_id, root, meta_id, f"old/{NUMBER}.mp4")
    _nfo(old_video, "流出")
    new_id, _ = await _file(repo, lib_id, root, meta_id, f"inbox/{NUMBER} a.mp4")
    result = await _run(repo, resource_store, lib_id, new_id)
    assert result.conflicted == 1


@pytest.mark.asyncio(loop_scope="function")
async def test_sibling_entries_do_not_hold_each_other(
    repo: Repository, resource_store: ResourceStore, tmp_path: Path
) -> None:
    """同号两部片分属两个条目 (兄弟条目): 互不算重复."""
    lib_id, root = await _library(repo, tmp_path)
    main_id = await _metadata(repo)
    other = await repo.upsert_metadata(number=NUMBER, variant="2009")
    assert other.id is not None
    await _file(repo, lib_id, root, main_id, f"old/{NUMBER}.mp4")
    new_id, _ = await _file(repo, lib_id, root, other.id, f"inbox/{NUMBER} a.mp4")
    result = await _run(repo, resource_store, lib_id, new_id)
    assert (result.organized, result.conflicted) == (1, 0)
    assert await repo.get_duplicate_review_by_media(new_id) is None


@pytest.mark.asyncio(loop_scope="function")
@pytest.mark.parametrize(("name", "held"), [(f"{NUMBER}-流出.mp4", True), (f"{NUMBER}.mp4", False)])
async def test_source_folder_version_at_organize(
    repo: Repository,
    resource_store: ResourceStore,
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    name: str,
    held: bool,
) -> None:
    """片源文件夹定为破解: 文件名写着流出的暂缓待人工确认; 否则照常整理, 版本记在文件上 (移出片源文件夹后仍在)."""
    monkeypatch.setattr(version_folders, "_folders", ())
    lib_id, root = await _library(repo, tmp_path)
    version_folders.register_version_folders([(str(root / "src-a"), "cracked")])
    meta_id = await _metadata(repo)
    media_id, video = await _file(repo, lib_id, root, meta_id, f"src-a/{name}")
    result = await _run(repo, resource_store, lib_id, media_id)
    assert (result.organized, result.conflicted) == (int(not held), int(held))
    assert video.exists() is held
    if held:
        assert result.conflicts[0].reason is OrganizeConflictReason.version_mismatch
    else:
        assert (await _media(repo, media_id)).mosaic is Mosaic.CRACKED


@pytest.mark.asyncio(loop_scope="function")
async def test_mark_recorded_like_organize_used_it(
    repo: Repository, resource_store: ResourceStore, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """「普通」片源文件夹里叫「无码」的子文件夹: 整理按普通, 库里原记的无码也清掉."""
    monkeypatch.setattr(version_folders, "_folders", ())
    lib_id, root = await _library(repo, tmp_path)
    version_folders.register_version_folders([(str(root / "src-a"), "normal")])
    meta_id = await _metadata(repo)
    media_id, _ = await _file(repo, lib_id, root, meta_id, f"src-a/无码/{NUMBER}.mp4")
    await repo.update_media_file(media_id, mosaic=Mosaic.UNCENSORED)
    result = await _run(repo, resource_store, lib_id, media_id)
    assert result.organized == 1
    assert (await _media(repo, media_id)).mosaic is None


@pytest.mark.asyncio(loop_scope="function")
async def test_outside_source_folders_keeps_the_stored_mark(
    repo: Repository, resource_store: ResourceStore, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """不在片源文件夹下: 整理前不读 NFO 记版本, 库里的原始标记原样保留."""
    monkeypatch.setattr(version_folders, "_folders", ())

    def _unexpected(*args: object, **kwargs: object) -> None:
        raise AssertionError("不该读 NFO")

    lib_id, root = await _library(repo, tmp_path)
    meta_id = await _metadata(repo)
    media_id, _ = await _file(repo, lib_id, root, meta_id, f"inbox/{NUMBER}.mp4")
    await repo.update_media_file(media_id, mosaic=Mosaic.UNCENSORED)
    with monkeypatch.context() as patched:  # 整理本身判版本也走 file_version, 只在记版本这一步拦
        patched.setattr("amane.handlers.file.file_version", _unexpected)
        await record_nfo_version_as_mosaic(repo, await _media(repo, media_id), None)
    result = await _run(repo, resource_store, lib_id, media_id)
    assert result.organized == 1
    assert (await _media(repo, media_id)).mosaic is Mosaic.UNCENSORED


@pytest.mark.asyncio(loop_scope="function")
async def test_review_handled_during_check_is_not_reported_as_duplicate(
    repo: Repository, resource_store: ResourceStore, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """(fork, Q415) 查重算完、用户先处理: 不整理, 不记「重复」冲突, 整理记录如实写; 审核行保持用户的处理."""
    lib_id, root = await _library(repo, tmp_path)
    meta_id = await _metadata(repo)
    old_id, _ = await _file(repo, lib_id, root, meta_id, f"old/{NUMBER}.mp4")
    new_id, new_video = await _file(repo, lib_id, root, meta_id, f"new/{NUMBER}.mp4")
    old = await _media(repo, old_id)
    held = await repo.hold_duplicate(new_id, old_id, meta_id, str(new_video), old.path)
    assert held.id is not None
    target_root = tmp_path / "done"  # 整理记录只在整理到别的库时写
    target_root.mkdir()
    target = await repo.create_library(name="done", path=str(target_root))
    await repo.update_library(lib_id, organize_target_id=target.id)

    async def found_then_user_resolves(*_args: object, **_kwargs: object) -> list[MediaFile]:
        assert held.id is not None
        await repo.resolve_duplicate(held.id, DuplicateResolution.REPLACE)
        return [old]

    monkeypatch.setattr(duplicate_handlers, "find_duplicates", found_then_user_resolves)
    result = await _run(repo, resource_store, lib_id, new_id)

    assert not result.conflicts
    assert new_video.exists()
    review = await repo.get_duplicate_review(held.id)
    assert review is not None
    assert (review.status, review.resolution) == (DuplicateReviewStatus.RESOLVED, DuplicateResolution.REPLACE)
    records = "".join(path.read_text(encoding="utf-8-sig") for path in target_root.glob("*整理记录.csv"))
    assert WorkResult.REVIEW_HANDLED.value in records
    assert WorkResult.DUPLICATE.value not in records

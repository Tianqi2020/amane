"""(fork) 待弃置: 内容已在库的可弃置候选整理时单独放, 标记撤掉后移回来源库."""

import os
import threading
from datetime import UTC, datetime
from pathlib import Path
from typing import Any

import pytest

from amane.compilation.kinds import (
    CompilationKind,
    LinkLevel,
    OverlapBasis,
    OverlapPresence,
    OverlapRelation,
)
from amane.compilation.models import CompilationFilm, Judgment, Overlap
from amane.compilation.placement import DiscardProblem, discard_overview
from amane.config import HotSettings
from amane.config.manager import CompilationConfig
from amane.db.models import Library, MediaFileStatus
from amane.db.repository import Repository
from amane.enums import LibrarySeriesKind, MoveMode
from amane.handlers import OrganizeHandler, OrganizePayload
from amane.handlers.models import OrganizeResult
from amane.handlers.protocol import TaskResult
from amane.library.rules import WORK_LOG_FILENAME
from amane.media import ResourceStore


class _Env:
    def __init__(self, repo: Repository, store: ResourceStore, tmp_path: Path) -> None:
        self.repo = repo
        self.store = store
        self.tmp = tmp_path
        self.root = tmp_path / "2D单集"
        self.discard = tmp_path / "待弃置单集"
        self.discard_series = tmp_path / "待弃置系列"
        self.compilations = tmp_path / "总集编"
        self.source_id = 0
        """内容在库的原片: 不在任何媒体库里放文件."""

    @property
    def folders(self) -> dict[str, Any]:
        return {"discard_folder": str(self.discard), "discard_series_folder": str(self.discard_series)}

    async def film(self, number: str, **values: Any) -> int:
        meta = await self.repo.upsert_metadata(number, **values)
        assert meta.id is not None
        return meta.id

    async def library(self, **values: Any) -> Library:
        self.source_id = await self.film("SRC-001")
        self.root.mkdir()
        return await self.repo.create_library(
            name="2D单集", path=str(self.root), video_template="{number}/{number}.{ext}", write_nfo=False, **values
        )

    async def add(self, library: Library, number: str, *, series: str | None = None, root: Path | None = None) -> int:
        """返回影片 id."""
        assert library.id is not None
        path = (root or self.root) / f"{number}.mp4"
        path.write_bytes(b"v")
        metadata_id = await self.film(number, series=series)
        await self.repo.create_media_file(
            library.id, path=str(path), number=number, status=MediaFileStatus.SCRAPED, metadata_id=metadata_id
        )
        return metadata_id

    async def mark(
        self,
        *ids: int,
        presence: OverlapPresence = OverlapPresence.CANDIDATE,
        compilations: tuple[CompilationFilm, ...] = (),
    ) -> None:
        """整批换掉标记: ``ids`` 这些片的内容在原片里."""
        overlaps = tuple(
            Overlap(item, self.source_id, "SRC-001", presence, OverlapRelation.RECUT_OF, OverlapBasis.USER)
            for item in ids
        )
        await self.repo.replace_compilations(Judgment(films=compilations, overlaps=overlaps))

    async def organize(self, library: Library, **settings: Any) -> TaskResult[OrganizeResult]:
        assert library.id is not None
        hot = HotSettings(compilation=CompilationConfig(**(settings or self.folders)))
        handler = OrganizeHandler(self.repo, hot, self.store, None, safe_dirs=[self.tmp])
        return await handler.handle(OrganizePayload(library_id=library.id, path=library.path))

    async def named(self, name: str) -> Library:
        return next(lib for lib in await self.repo.list_libraries() if lib.name == name)

    async def film_paths(self) -> dict[str, str]:
        return {
            media.number or "": Path(media.path).relative_to(self.tmp).as_posix()
            for library in await self.repo.list_libraries()
            for media in await self.repo.list_media_files(library_id=library.id, limit=None)
        }

    def log(self, root: Path) -> str:
        return (root / WORK_LOG_FILENAME).read_text("utf-8-sig")


@pytest.fixture
def env(repo: Repository, resource_store: ResourceStore, tmp_path: Path) -> _Env:
    return _Env(repo, resource_store, tmp_path)


@pytest.mark.asyncio(loop_scope="function")
async def test_candidates_leave_before_compilations(env: _Env) -> None:
    library = await env.library()
    single = await env.add(library, "XYZ-001")
    series_one = await env.add(library, "XYZ-002", series="某系列")
    await env.add(library, "XYZ-003", series="某系列")
    compiled = await env.add(library, "XYZ-004")
    await env.mark(
        single,
        series_one,
        compiled,
        compilations=tuple(
            CompilationFilm(item, CompilationKind.CLIPS, 2, 0, LinkLevel.STATED) for item in (compiled,)
        ),
    )
    result = await env.organize(library, folder=str(env.compilations), **env.folders)
    assert result.result is not None, result.error
    assert (result.result.organized, result.result.misfit, result.result.failed) == (4, 0, 0)
    assert await env.film_paths() == {
        "XYZ-001": "待弃置单集/XYZ-001/XYZ-001.mp4",
        "XYZ-002": "待弃置系列/某系列/XYZ-002/XYZ-002.mp4",
        "XYZ-003": "2D单集/XYZ-003/XYZ-003.mp4",
        "XYZ-004": "待弃置单集/XYZ-004/XYZ-004.mp4",
    }
    assert "到 待弃置; 剪自 SRC-001" in env.log(env.root)


@pytest.mark.parametrize("presence", [OverlapPresence.SAME, OverlapPresence.POSSIBLE])
@pytest.mark.asyncio(loop_scope="function")
async def test_same_and_possible_stay(env: _Env, presence: OverlapPresence) -> None:
    library = await env.library()
    await env.mark(await env.add(library, "XYZ-001"), presence=presence)
    result = await env.organize(library)
    assert result.success is True, result.error
    assert await env.film_paths() == {"XYZ-001": "2D单集/XYZ-001/XYZ-001.mp4"}


@pytest.mark.asyncio(loop_scope="function")
async def test_discard_only_for_move_libraries(env: _Env) -> None:
    library = await env.library(move_mode=MoveMode.HARDLINK)
    await env.mark(await env.add(library, "XYZ-001"))
    result = await env.organize(library)
    assert result.success is True, result.error
    assert (env.root / "XYZ-001" / "XYZ-001.mp4").exists() and not env.discard.exists()
    assert len(await env.repo.list_libraries()) == 1


@pytest.mark.asyncio(loop_scope="function")
async def test_discard_works_without_compilation_folders(env: _Env) -> None:
    library = await env.library()
    await env.mark(await env.add(library, "XYZ-001"), await env.add(library, "XYZ-002", series="某系列"))
    await env.add(library, "XYZ-003", series="某系列")
    result = await env.organize(library, discard_folder=str(env.discard), folder_kinds=[])
    assert result.success is True, result.error
    paths = await env.film_paths()
    # 系列文件夹没设: 系列片也进单集的那个.
    assert paths["XYZ-001"] == "待弃置单集/XYZ-001/XYZ-001.mp4"
    assert paths["XYZ-002"].startswith("待弃置单集/")


@pytest.mark.asyncio(loop_scope="function")
async def test_unmarked_film_returns_to_the_library_it_came_from(env: _Env) -> None:
    library = await env.library()
    film = await env.add(library, "XYZ-001")
    await env.mark(film)
    assert (await env.organize(library)).success is True
    discard = await env.named("待弃置")

    # 标记还在: 再整理待弃置库不动.
    again = await env.organize(discard)
    assert again.success is True and (await env.film_paths())["XYZ-001"].startswith("待弃置单集/")

    await env.mark()
    result = await env.organize(discard)
    assert result.result is not None, result.error
    assert (result.result.organized, result.result.misfit) == (0, 1)
    assert await env.film_paths() == {"XYZ-001": "2D单集/XYZ-001/XYZ-001.mp4"}
    assert "纠错移出" in env.log(env.discard)


@pytest.mark.asyncio(loop_scope="function")
async def test_return_traces_back_through_the_single_discard_folder(env: _Env) -> None:
    library = await env.library()
    film = await env.add(library, "XYZ-001", series="某系列")
    await env.mark(film)
    assert (await env.organize(library)).success is True
    # 系列后来激活: 从单集待弃置挪到系列待弃置.
    await env.film("XYZ-002", series="某系列")
    assert (await env.organize(await env.named("待弃置"))).success is True
    assert (await env.film_paths())["XYZ-001"].startswith("待弃置系列/")

    await env.mark()
    result = await env.organize(await env.named("待弃置系列"))
    assert result.result is not None, result.error
    assert result.result.misfit == 1
    assert (await env.film_paths())["XYZ-001"] == "2D单集/XYZ-001/XYZ-001.mp4"


@pytest.mark.asyncio(loop_scope="function")
async def test_return_traces_back_through_the_compilation_folder(env: _Env) -> None:
    library = await env.library()
    film = await env.add(library, "XYZ-001")
    compiled = (CompilationFilm(film, CompilationKind.CLIPS, 2, 0, LinkLevel.STATED),)
    settings = {"folder": str(env.compilations), **env.folders}
    await env.mark(compilations=compiled)
    assert (await env.organize(library, **settings)).success is True
    await env.mark(film, compilations=compiled)
    assert (await env.organize(await env.named("总集编"), **settings)).success is True
    assert (await env.film_paths())["XYZ-001"].startswith("待弃置单集/")

    await env.mark()
    result = await env.organize(await env.named("待弃置"), **settings)
    assert result.result is not None, result.error
    assert result.result.misfit == 1
    assert (await env.film_paths())["XYZ-001"] == "2D单集/XYZ-001/XYZ-001.mp4"


@pytest.mark.asyncio(loop_scope="function")
async def test_return_follows_source_misfit_target(env: _Env) -> None:
    (env.tmp / "2D系列").mkdir()
    misfits = await env.repo.create_library(
        name="2D系列", path=str(env.tmp / "2D系列"), video_template="{series}/{number}.{ext}", write_nfo=False
    )
    library = await env.library(series_kind=LibrarySeriesKind.SINGLE, misfit_target_id=misfits.id)
    film = await env.add(library, "XYZ-001", series="某系列")
    await env.add(library, "XYZ-002", series="某系列")
    await env.mark(film)
    assert (await env.organize(library)).success is True
    await env.mark()
    result = await env.organize(await env.named("待弃置系列"))
    assert result.success is True, result.error
    assert (await env.film_paths())["XYZ-001"] == "2D系列/某系列/XYZ-001.mp4"


@pytest.mark.asyncio(loop_scope="function")
async def test_unmarked_film_without_history_stays_with_note(env: _Env) -> None:
    library = await env.library()
    env.discard.mkdir()
    discard = await env.repo.create_library(
        name="待弃置", path=str(env.discard), video_template="{number}/{number}.{ext}", write_nfo=False
    )
    await env.add(discard, "XYZ-001", root=env.discard)
    result = await env.organize(discard)
    assert result.result is not None, result.error
    assert result.result.misfit == 0
    assert (await env.film_paths())["XYZ-001"] == "待弃置单集/XYZ-001/XYZ-001.mp4"
    assert "标记已撤, 找不到原来的媒体库, 留在待弃置文件夹" in env.log(env.discard)
    assert not (env.root / "XYZ-001").exists() and library.id != discard.id


@pytest.mark.asyncio(loop_scope="function")
async def test_overview_lists_entering_and_leaving_without_creating_libraries(env: _Env) -> None:
    library = await env.library()
    first = await env.add(library, "XYZ-001")
    await env.mark(first)
    config = CompilationConfig(**env.folders)
    assert await discard_overview(env.repo, CompilationConfig()) is None

    overview = await discard_overview(env.repo, config)
    assert overview is not None and overview.leaving == ()
    (entering,) = overview.entering
    assert (entering.metadata_id, entering.number) == (first, "XYZ-001")
    assert entering.overlap is not None and entering.overlap.other_number == "SRC-001"
    assert len(await env.repo.list_libraries()) == 1 and not env.discard.exists()

    assert (await env.organize(library)).success is True
    discard = await env.named("待弃置")
    await env.add(discard, "XYZ-002", root=env.discard)
    await env.mark()
    libraries = len(await env.repo.list_libraries())
    overview = await discard_overview(env.repo, config)
    assert overview is not None and overview.entering == ()
    assert [(item.number, item.home) for item in overview.leaving] == [("XYZ-001", library.path), ("XYZ-002", None)]
    assert len(await env.repo.list_libraries()) == libraries


@pytest.mark.asyncio(loop_scope="function")
async def test_discarded_source_releases_the_candidate(env: _Env) -> None:
    library = await env.library()
    await env.mark(await env.add(library, "XYZ-001"))
    async with env.repo._write_session() as session:
        source = await env.repo.get_metadata(env.source_id)
        assert source is not None
        source.discarded_at = datetime.now(UTC)
        session.add(source)
        await session.commit()
    result = await env.organize(library)
    assert result.success is True, result.error
    assert await env.film_paths() == {"XYZ-001": "2D单集/XYZ-001/XYZ-001.mp4"}


@pytest.mark.asyncio(loop_scope="function")
async def test_overview_never_touches_the_disk(env: _Env, monkeypatch: pytest.MonkeyPatch) -> None:
    """网络盘没响应时系统调用不返回: 页面上的概览只比库记录里存的路径."""
    library = await env.library()
    film = await env.add(library, "XYZ-001")
    await env.mark(film)
    assert (await env.organize(library)).success is True
    await env.mark()

    def hung(*_: object, **__: object) -> str:
        raise AssertionError("访问了磁盘")

    monkeypatch.setattr(os.path, "realpath", hung)
    monkeypatch.setattr(Path, "is_dir", hung)
    overview = await discard_overview(env.repo, CompilationConfig(**env.folders))
    assert overview is not None
    assert [(item.number, item.home) for item in overview.leaving] == [("XYZ-001", library.path)]


@pytest.mark.asyncio(loop_scope="function")
async def test_overview_knows_a_mapped_drive_folder_by_its_share(env: _Env, monkeypatch: pytest.MonkeyPatch) -> None:
    """设置里写映射盘, 库记录存的是 UNC."""
    library = await env.library()
    env.discard.mkdir()
    discard = await env.repo.create_library(name="待弃置", path=str(env.discard), write_nfo=False)
    await env.add(discard, "XYZ-001", root=env.discard)
    monkeypatch.setattr(
        "amane.compilation.placement.stored_forms",
        lambda raw: (raw, str(env.discard)) if raw == "mapped" else (raw,),
    )
    overview = await discard_overview(env.repo, CompilationConfig(discard_folder="mapped"))
    assert overview is not None and [item.number for item in overview.leaving] == ["XYZ-001"]
    assert library.id != discard.id


@pytest.mark.parametrize("setting", ["discard_folder", "discard_series_folder"])
@pytest.mark.parametrize("used", ["organize_target", "misfit_target"])
@pytest.mark.asyncio(loop_scope="function")
async def test_a_library_in_use_is_not_taken_as_discard_folder(env: _Env, setting: str, used: str) -> None:
    (env.tmp / "去向").mkdir()
    other = await env.repo.create_library(name="去向", path=str(env.tmp / "去向"), write_nfo=False)
    values: dict[str, Any] = {
        "organize_target": {"organize_target_id": other.id},
        # 设了系列口径的库必带「纠错到」
        "misfit_target": {"series_kind": LibrarySeriesKind.SINGLE, "misfit_target_id": other.id},
    }[used]
    library = await env.library(**values)
    await env.add(library, "XYZ-001")
    settings: dict[str, Any] = {setting: str(env.root)}
    result = await env.organize(library, **settings)
    assert result.success is False and "不能当待弃置文件夹" in (result.error or "")
    assert (env.root / "XYZ-001.mp4").exists()
    overview = await discard_overview(env.repo, CompilationConfig(**settings))
    assert overview is not None and (overview.entering, overview.leaving) == ((), ())
    assert (overview.problem, overview.problem_libraries) == (DiscardProblem.LIBRARY_IN_USE, ("2D单集",))


@pytest.mark.parametrize("used", ["organize_target_id", "misfit_target_id"])
@pytest.mark.asyncio(loop_scope="function")
async def test_another_librarys_target_is_not_taken_as_discard_folder(env: _Env, used: str) -> None:
    (env.tmp / "去向").mkdir()
    target = await env.repo.create_library(name="去向", path=str(env.tmp / "去向"), write_nfo=False)
    values: dict[str, Any] = {used: target.id}
    if used == "misfit_target_id":
        values["series_kind"] = LibrarySeriesKind.SINGLE
    library = await env.library(**values)
    await env.add(target, "XYZ-001", root=env.tmp / "去向")
    settings: dict[str, Any] = {"discard_folder": str(env.tmp / "去向")}
    for organized in (target, library):
        result = await env.organize(organized, **settings)
        assert result.success is False and "不能当待弃置文件夹" in (result.error or "")
    assert (env.tmp / "去向" / "XYZ-001.mp4").exists()
    overview = await discard_overview(env.repo, CompilationConfig(**settings))
    assert overview is not None and overview.leaving == ()
    assert (overview.problem, overview.problem_libraries) == (DiscardProblem.LIBRARY_IN_USE, ("去向",))


@pytest.mark.asyncio(loop_scope="function")
async def test_an_extra_folder_of_a_library_in_use_is_not_taken_as_discard_folder(env: _Env) -> None:
    (env.tmp / "去向").mkdir()
    (env.tmp / "额外").mkdir()
    target = await env.repo.create_library(name="去向", path=str(env.tmp / "去向"), write_nfo=False)
    busy = await env.repo.create_library(
        name="在用", path=str(env.tmp / "在用"), extra_paths=[str(env.tmp / "额外")], organize_target_id=target.id
    )
    library = await env.library()
    settings: dict[str, Any] = {"discard_folder": str(env.tmp / "额外")}
    result = await env.organize(library, **settings)
    assert result.success is False and "在用" in (result.error or "")
    assert len(await env.repo.list_libraries()) == 3
    overview = await discard_overview(env.repo, CompilationConfig(**settings))
    assert overview is not None and overview.problem_libraries == (busy.name,)


@pytest.mark.parametrize("extra", ["外层/待弃置", "外层", "外层/待弃置/里层"])
@pytest.mark.asyncio(loop_scope="function")
async def test_an_extra_folder_of_a_plain_library_is_not_taken_as_discard_folder(env: _Env, extra: str) -> None:
    folder = env.tmp / "外层" / "待弃置"
    (folder / "里层").mkdir(parents=True)
    (env.tmp / "普通").mkdir()
    plain = await env.repo.create_library(
        name="普通", path=str(env.tmp / "普通"), extra_paths=[str(env.tmp / extra)], write_nfo=False
    )
    library = await env.library()
    await env.mark(await env.add(library, "XYZ-001"))
    settings: dict[str, Any] = {"discard_folder": str(folder)}
    result = await env.organize(library, **settings)
    assert result.success is False and "普通" in (result.error or "")
    assert len(await env.repo.list_libraries()) == 2
    assert (env.root / "XYZ-001.mp4").exists()
    overview = await discard_overview(env.repo, CompilationConfig(**settings))
    assert overview is not None and overview.entering == ()
    assert (overview.problem, overview.problem_libraries) == (DiscardProblem.LIBRARY_IN_USE, (plain.name,))


@pytest.mark.asyncio(loop_scope="function")
async def test_overview_looks_up_mapped_drives_once_and_gives_up_when_stuck(
    env: _Env, monkeypatch: pytest.MonkeyPatch
) -> None:
    library = await env.library()
    film = await env.add(library, "XYZ-001")
    await env.mark(film)
    release = threading.Event()
    asked: list[str] = []

    def stuck(raw: str) -> tuple[str, ...]:
        asked.append(raw)
        release.wait(10)
        return (raw,)

    monkeypatch.setattr("amane.compilation.placement.stored_forms", stuck)
    monkeypatch.setattr("amane.compilation.placement._MAPPED_S", 0.05)
    try:
        overview = await discard_overview(env.repo, CompilationConfig(**env.folders))
        assert overview is not None and [item.number for item in overview.entering] == ["XYZ-001"]
        assert overview.problem is DiscardProblem.MAPPING_TIMEOUT
        assert len(asked) == 1  # 第一个就卡住了, 没有在事件循环里另查
    finally:
        release.set()

"""总集编单独放: 哪些片算, 整理时放进哪个文件夹."""

from itertools import combinations
from pathlib import Path
from typing import Any

import pytest
from pydantic import ValidationError

from amane.compilation.kinds import CompilationKind, LinkLevel
from amane.compilation.models import CompilationFilm, Judgment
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

SELECTION, CLIPS, RECUT = CompilationKind.SELECTION, CompilationKind.CLIPS, CompilationKind.RECUT


async def _add(repo: Repository, number: str, **values: Any) -> int:
    meta = await repo.upsert_metadata(number, **values)
    assert meta.id is not None
    return meta.id


@pytest.mark.asyncio(loop_scope="function")
async def test_which_films_are_kept_apart(repo: Repository) -> None:
    listed = await _add(repo, "XYZ-001")
    confirmed = await _add(repo, "XYZ-002")
    inferred = await _add(repo, "XYZ-003")
    inferred_titled = await _add(repo, "XYZ-004", tags=["合集"])
    titled = await _add(repo, "XYZ-005", tags=["合集", "人妻"])
    clips = await _add(repo, "XYZ-006", tags=["合集"])
    recut = await _add(repo, "XYZ-007")
    await _add(repo, "XYZ-008", tags=["人妻"])
    await repo.replace_compilations(
        Judgment(
            films=(
                CompilationFilm(listed, SELECTION, 3, 1, LinkLevel.STATED),
                CompilationFilm(confirmed, SELECTION, 3, 3, LinkLevel.CONFIRMED),
                CompilationFilm(inferred, SELECTION, 3, 3, LinkLevel.INFERRED),
                CompilationFilm(inferred_titled, SELECTION, 3, 3, LinkLevel.INFERRED),
                CompilationFilm(clips, CLIPS, 4, 0, LinkLevel.STATED),
                CompilationFilm(recut, RECUT, 1, 1, LinkLevel.STATED),
            )
        )
    )
    assert await repo.compilations_apart([SELECTION]) == {listed, confirmed, inferred_titled, titled}
    assert await repo.compilations_apart([SELECTION], [listed, inferred, titled]) == {listed, titled}
    assert await repo.compilations_apart([CLIPS, RECUT]) == {clips, recut}
    assert await repo.compilations_apart([]) == set()


@pytest.mark.parametrize(
    ("first", "second"), list(combinations(("folder", "series_folder", "discard_folder", "discard_series_folder"), 2))
)
@pytest.mark.parametrize(
    ("one", "other"), [("/a/x", "/a/x"), ("/a/x", "/a/x/y"), ("/a/x/y", "/a/x"), ("/a/x", "/a/x/ ")]
)
def test_folders_must_not_overlap(first: str, second: str, one: str, other: str) -> None:
    with pytest.raises(ValidationError, match="不能相同"):
        CompilationConfig.model_validate({first: one, second: other})


class _Env:
    def __init__(self, repo: Repository, store: ResourceStore, tmp_path: Path) -> None:
        self.repo = repo
        self.store = store
        self.root = tmp_path / "2D单集"
        self.single = tmp_path / "总集编"
        self.series = tmp_path / "总集编系列"
        self.safe: list[Path] = [tmp_path]

    async def library(self, **values: Any) -> Library:
        self.root.mkdir()
        return await self.repo.create_library(
            name="2D单集", path=str(self.root), video_template="{number}/{number}.{ext}", write_nfo=False, **values
        )

    async def add(self, library: Library, number: str, *, series: str | None = None, tag: bool = True) -> int:
        assert library.id is not None
        path = self.root / f"{number}.mp4"
        path.write_bytes(b"v")
        metadata_id = await _add(self.repo, number, series=series, tags=["合集"] if tag else [])
        media = await self.repo.create_media_file(
            library.id, path=str(path), number=number, status=MediaFileStatus.SCRAPED, metadata_id=metadata_id
        )
        assert media.id is not None
        return media.id

    async def organize(self, library: Library, **settings: Any) -> TaskResult[OrganizeResult]:
        assert library.id is not None
        hot = HotSettings(compilation=CompilationConfig(**settings))
        handler = OrganizeHandler(self.repo, hot, self.store, None, safe_dirs=self.safe)
        return await handler.handle(OrganizePayload(library_id=library.id, path=library.path))

    async def film_paths(self) -> dict[str, str]:
        root = self.root.parent
        return {
            media.number or "": Path(media.path).relative_to(root).as_posix()
            for library in await self.repo.list_libraries()
            for media in await self.repo.list_media_files(library_id=library.id, limit=None)
        }


@pytest.fixture
def env(repo: Repository, resource_store: ResourceStore, tmp_path: Path) -> _Env:
    return _Env(repo, resource_store, tmp_path)


async def _four_films(env: _Env, library: Library) -> None:
    await env.add(library, "ABC-001", tag=False)
    await env.add(library, "XYZ-001")
    await env.add(library, "XYZ-002", series="精选系列")
    await env.add(library, "XYZ-003", series="精选系列")
    await env.add(library, "XYZ-004", series="只有一部的系列")


@pytest.mark.asyncio(loop_scope="function")
async def test_compilations_leave_for_their_own_folders(env: _Env) -> None:
    library = await env.library()
    await _four_films(env, library)
    result = await env.organize(library, folder=str(env.single), series_folder=str(env.series))
    assert result.result is not None, result.error
    assert (result.result.organized, result.result.misfit, result.result.failed) == (5, 0, 0)
    expected = {
        "ABC-001": "2D单集/ABC-001/ABC-001.mp4",
        "XYZ-001": "总集编/XYZ-001/XYZ-001.mp4",
        "XYZ-002": "总集编系列/精选系列/XYZ-002/XYZ-002.mp4",
        "XYZ-003": "总集编系列/精选系列/XYZ-003/XYZ-003.mp4",
        "XYZ-004": "总集编/XYZ-004/XYZ-004.mp4",
    }
    assert await env.film_paths() == expected
    created = {lib.name: lib for lib in await env.repo.list_libraries() if lib.id != library.id}
    assert set(created) == {"总集编", "总集编系列"}
    assert all(lib.organize_target_id is None and not lib.auto_organize for lib in created.values())
    log = (env.root / WORK_LOG_FILENAME).read_text("utf-8-sig")
    assert "XYZ-001" in log and "总集编" in log

    # 再整理总集编的库: 已在该在的地方, 不动; 也不再建库.
    again = await env.organize(created["总集编"], folder=str(env.single), series_folder=str(env.series))
    assert again.success is True and await env.film_paths() == expected
    assert len(await env.repo.list_libraries()) == 3


@pytest.mark.parametrize(
    ("settings", "moved"),
    [
        ({}, {"XYZ-001", "XYZ-002"}),
        ({"folder_kinds": [CLIPS]}, {"XYZ-002"}),
        ({"folder_kinds": [SELECTION, CLIPS, RECUT]}, {"XYZ-001", "XYZ-002", "XYZ-003"}),
    ],
    ids=["默认不单独放重新剪辑", "只放选中的", "三种都放"],
)
@pytest.mark.asyncio(loop_scope="function")
async def test_kinds_that_leave(env: _Env, settings: dict[str, Any], moved: set[str]) -> None:
    library = await env.library()
    films: list[CompilationFilm] = []
    for number, kind in (("XYZ-001", SELECTION), ("XYZ-002", CLIPS), ("XYZ-003", RECUT)):
        await env.add(library, number, tag=False)
        film = await env.repo.get_metadata_by_number(number)
        assert film is not None and film.id is not None
        films.append(CompilationFilm(film.id, kind, 2, 0, LinkLevel.STATED))
    await env.repo.replace_compilations(Judgment(films=tuple(films)))
    result = await env.organize(library, folder=str(env.single), **settings)
    assert result.success is True, result.error
    assert {number for number, path in (await env.film_paths()).items() if path.startswith("总集编/")} == moved


@pytest.mark.asyncio(loop_scope="function")
async def test_series_compilations_share_the_folder_when_only_one_is_set(env: _Env) -> None:
    env.series.mkdir()
    misfits = await env.repo.create_library(name="2D系列", path=str(env.series))
    library = await env.library(series_kind=LibrarySeriesKind.SINGLE, misfit_target_id=misfits.id)
    await _four_films(env, library)
    result = await env.organize(library, folder=str(env.single))
    assert result.success is True, result.error
    paths = await env.film_paths()
    assert paths["XYZ-002"] == "总集编/XYZ-002/XYZ-002.mp4" and paths["ABC-001"] == "2D单集/ABC-001/ABC-001.mp4"


@pytest.mark.parametrize(
    ("library", "settings"),
    [
        ({}, {}),
        ({"move_mode": MoveMode.HARDLINK}, {"folder": "总集编"}),
        ({}, {"folder": "总集编", "folder_kinds": []}),
    ],
)
@pytest.mark.asyncio(loop_scope="function")
async def test_nothing_is_split_off(env: _Env, library: dict[str, Any], settings: dict[str, Any]) -> None:
    source = await env.library(**library)
    await env.add(source, "XYZ-001")
    if "folder" in settings:
        settings = {**settings, "folder": str(env.single)}
    result = await env.organize(source, **settings)
    assert result.success is True, result.error
    assert (env.root / "XYZ-001" / "XYZ-001.mp4").exists() and not env.single.exists()


@pytest.mark.asyncio(loop_scope="function")
async def test_unusable_folder_stops_before_moving(env: _Env, tmp_path: Path) -> None:
    library = await env.library()
    await env.add(library, "XYZ-001")
    nested = await env.organize(library, folder=str(env.root / "总集编"))
    assert nested.success is False and "互相嵌套" in (nested.error or "")
    env.safe = [env.root]
    outside = await env.organize(library, folder=str(env.single))
    assert outside.success is False and "不在允许访问的目录里" in (outside.error or "")
    env.safe = [tmp_path]
    env.single.write_bytes(b"")
    blocked = await env.organize(library, folder=str(env.single))
    assert blocked.success is False and "总集编" in (blocked.error or "")
    assert (env.root / "XYZ-001.mp4").exists() and len(await env.repo.list_libraries()) == 1
    env.single.unlink()
    assert (await env.organize(library, folder=str(env.single))).success is True
    (env.single / "XYZ-001" / "XYZ-001.mp4").unlink()
    (env.single / "XYZ-001").rmdir()
    env.single.rename(tmp_path / "别处")
    gone = await env.organize(library, folder=str(env.single))
    assert gone.success is False and "不存在" in (gone.error or "")

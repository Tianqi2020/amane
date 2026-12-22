"""归档位置: 分组匹配顺序、系列名作文件夹名、归档依据 (片库与系列补全清单), 以及换位置时整部片一起移."""

from __future__ import annotations

from typing import TYPE_CHECKING, Any

import pytest

from amane.cloud115.classify import Classifier, match_key
from amane.cloud115.layout import ArchiveLayout, FilmFacts, film_facts
from amane.cloud115.plan import Cloud115PlanKind
from amane.cloud115.scan import Scanner
from amane.cloud115.scope import Scope
from amane.config.manager import Cloud115Config
from amane.db.models import Series, SeriesCatalog, SeriesCatalogLink, SeriesCatalogWork
from amane.db.repos.cloud115 import LibraryFilm
from amane.handlers.cloud115 import current_plan
from amane.parsing import ContentType

from .fake import FakeCloud115

if TYPE_CHECKING:
    from amane.db.repository import Repository

LIBRARY = FilmFacts(in_library=True, content_type=ContentType.CENSORED, series="")
GROUPS: dict[str, Any] = {
    "archive_root": "库",
    "unsorted_folder": "其它",
    "archive_groups": [
        {"folder": "FC2", "types": ["fc2"], "split_by": "none"},
        {"folder": "无码/系列", "types": ["uncensored"], "series": "series", "split_by": "series"},
        {"folder": "有系列", "series": "series", "split_by": "prefix"},
    ],
}


@pytest.mark.parametrize(
    ("changes", "number", "facts", "expected"),
    [
        ({}, "ssis-001", LIBRARY, "Amane/单集/SSIS/SSIS-001"),
        ({}, "SSIS-001", FilmFacts(True, ContentType.CENSORED, "某系列"), "Amane/系列/某系列/SSIS-001"),
        ({}, "SSIS-001", FilmFacts(series="某系列"), "Amane/系列/某系列/SSIS-001"),
        ({}, "SSIS-001", FilmFacts(), "Amane/未分类/SSIS/SSIS-001"),
        ({}, "FC2-1234567", FilmFacts(), "Amane/未分类/FC2/FC2-1234567"),
        # 系列名里的非法字符与末尾的点按本机整理的写法处理; 剩不下字符时按不知道系列.
        ({}, "SSIS-001", FilmFacts(True, None, ' A/B: "C"?.. '), "Amane/系列/A B  C/SSIS-001"),
        ({}, "SSIS-001", FilmFacts(True, None, "??"), "Amane/未分类/SSIS/SSIS-001"),
        (GROUPS, "FC2-1234567", FilmFacts(), "库/FC2/FC2-1234567"),
        (GROUPS, "X-1", FilmFacts(True, ContentType.UNCENSORED, "某系列"), "库/无码/系列/某系列/X-1"),
        (GROUPS, "SSIS-001", FilmFacts(True, ContentType.CENSORED, "某系列"), "库/有系列/SSIS/SSIS-001"),
        (GROUPS, "SSIS-001", LIBRARY, "库/其它/SSIS/SSIS-001"),
    ],
)
def test_folders_follow_the_groups_in_settings(
    changes: dict[str, Any], number: str, facts: FilmFacts, expected: str
) -> None:
    layout = ArchiveLayout.from_config(Cloud115Config.model_validate(changes))
    assert "/".join(layout.folders(number, facts)) == expected


def test_long_series_name_fits_the_115_limit() -> None:
    layout = ArchiveLayout.from_config(Cloud115Config())
    name = layout.folders("SSIS-001", FilmFacts(True, None, "長" * 120))[2]
    assert 100 < len(name.encode()) <= 255 and name.startswith("長長")


def test_film_facts_prefer_library_and_drop_conflicts() -> None:
    def film(metadata_id: int, series: str, content_type: ContentType = ContentType.CENSORED) -> LibraryFilm:
        return LibraryFilm(metadata_id, "x", False, content_type, series)

    facts = film_facts(
        {
            "a1": [film(1, "甲")],
            "a2": [film(2, "甲"), film(3, "")],
            "a3": [film(4, "", ContentType.FC2), film(5, "")],
        },
        {"a1": "清单里的名字", "b1": "乙", "b2": None},
    )
    assert facts == {
        "a1": FilmFacts(True, ContentType.CENSORED, "甲"),
        "a2": FilmFacts(True, ContentType.CENSORED, None),
        "a3": FilmFacts(True, None, ""),
        "b1": FilmFacts(False, None, "乙"),
        "b2": FilmFacts(False, None, None),
    }


async def _catalog(repo: Repository, dmm_id: str, name: str, numbers: list[str], *, linked: str | None = None) -> None:
    async with repo._write_session() as session:
        catalog = SeriesCatalog(dmm_series_id=dmm_id, name=name)
        session.add(catalog)
        await session.flush()
        assert catalog.id is not None
        session.add_all(SeriesCatalogWork(catalog_id=catalog.id, number=number) for number in numbers)
        if linked is not None:
            series = Series(name=linked)
            session.add(series)
            await session.flush()
            assert series.id is not None
            session.add(SeriesCatalogLink(series_id=series.id, catalog_id=catalog.id))
        await session.commit()


@pytest.mark.asyncio(loop_scope="function")
async def test_series_of_films_missing_from_the_library_comes_from_catalogs(repo: Repository) -> None:
    await _catalog(repo, "1", "清单名", ["SSIS-001", "SSIS-002"], linked="片库里的名字")
    await _catalog(repo, "2", "没关联的", ["SSIS-002", "ABP-001"])
    assert await repo.cloud115_listed_series() == {
        match_key("SSIS-001"): "片库里的名字",
        match_key("SSIS-002"): None,
        match_key("ABP-001"): "没关联的",
    }


@pytest.mark.asyncio(loop_scope="function")
async def test_archived_film_moves_with_its_whole_folder(repo: Repository) -> None:
    fake = FakeCloud115()
    old = "/Amane/未分类/SSIS/SSIS-001"
    fake.add(f"{old}/SSIS-001.mp4", size=900, sha1="A" * 40)
    fake.add(f"{old}/SSIS-001.zh.srt", size=1)
    fake.add(f"{old}/SSIS-001.data.rar", size=9, sha1="B" * 40)
    fake.add("/Amane/未分类/SSIS/SSIS-002/SSIS-002.mp4", size=900, sha1="C" * 40)
    fake.add("/Amane/未分类/SSIS/SSIS-002/SSIS-002.srt", size=1)
    fake.add("/下载/杂/SSIS-003.mp4", size=900, sha1="D" * 40)
    fake.add("/下载/杂/别的.srt", size=1)
    # 文件夹里还有视频留在原处 (多片源): 字幕不带走.
    fake.add("/Amane/未分类/ABP/ABP-009/ABP-009.mp4", size=900, sha1="E" * 40)
    fake.add("/Amane/未分类/ABP/ABP-009/ABP-010.mp4", size=900, sha1="F" * 40)
    fake.add("/Amane/未分类/ABP/ABP-009/ABP-010 4K.mp4", size=901, sha1="9" * 40)
    fake.add("/Amane/未分类/ABP/ABP-009/ABP-009.srt", size=1)
    await repo.upsert_metadata("SSIS-001", series="某系列")
    await repo.upsert_metadata("ABP-009", series="某系列")
    cfg = Cloud115Config(include_paths=["/下载"], trusted_paths=["/下载"], junk_keyword_max_mb=0)
    await Scanner(fake, repo, Classifier.from_config(cfg), scope=Scope.from_config(cfg), page_size=100).run()

    plan = await current_plan(repo, cfg, await repo.cloud115_library_films())
    new = "/Amane/系列/某系列/SSIS-001"
    assert {(step.file.path, step.target_path, step.kind) for step in plan.moves} == {
        (f"{old}/{name}", f"{new}/{name}", Cloud115PlanKind.ORGANIZE_LIBRARY)
        for name in ("SSIS-001.mp4", "SSIS-001.zh.srt", "SSIS-001.data.rar")
    } | {
        (
            "/Amane/未分类/ABP/ABP-009/ABP-009.mp4",
            "/Amane/系列/某系列/ABP-009/ABP-009.mp4",
            Cloud115PlanKind.ORGANIZE_LIBRARY,
        ),
        (
            "/下载/杂/SSIS-003.mp4",
            "/Amane/未分类/SSIS/SSIS-003/SSIS-003.mp4",
            Cloud115PlanKind.ORGANIZE_OTHER,
        ),
    }
    assert plan.in_place == 1

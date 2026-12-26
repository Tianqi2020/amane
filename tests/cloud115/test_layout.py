"""归档位置: 分组匹配顺序、系列名作文件夹名、归档依据 (片库与系列补全清单), 以及换位置时整部片一起移."""

from __future__ import annotations

from typing import TYPE_CHECKING, Any

import pytest
from sqlmodel import select

from amane.cloud115.classify import Classifier, match_key
from amane.cloud115.holds import HoldsUnavailable
from amane.cloud115.layout import ArchiveLayout, FilmFacts, film_facts
from amane.cloud115.plan import Cloud115PlanKind
from amane.cloud115.scan import Scanner
from amane.cloud115.scope import Scope
from amane.config.manager import Cloud115Config
from amane.crawlers.series_facets import WorkFormat
from amane.db.holds import ProcessingHoldUnavailable
from amane.db.models import Series, SeriesCatalog, SeriesCatalogLink, SeriesCatalogWork, SeriesWorkKind
from amane.db.repos import HoldEntry
from amane.db.repos.cloud115 import LibraryFilm, ListedWork
from amane.handlers.cloud115 import current_plan
from amane.parsing import ContentType

from .fake import FakeCloud115

if TYPE_CHECKING:
    from amane.db.holds import ProcessingHoldSnapshot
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
        ({}, "DSVR-001", FilmFacts(True, None, "", WorkFormat.VR), "Amane/VR/单集/DSVR/DSVR-001"),
        ({}, "DSVR-001", FilmFacts(True, None, "某系列", WorkFormat.VR), "Amane/VR/系列/某系列/DSVR-001"),
        (
            {},
            "300MAAN-1",
            FilmFacts(True, ContentType.AMATEUR, "", WorkFormat.FLAT),
            "Amane/素人/单集/300MAAN/300MAAN-1",
        ),
        ({}, "DSVR-001", FilmFacts(), "Amane/未分类/DSVR/DSVR-001"),
        ({}, "FC2-1234567", FilmFacts(), "Amane/FC2/未知卖家/FC2-1234567"),
        ({}, "FC2-1234567", FilmFacts(True, ContentType.FC2, "", seller="卖/家"), "Amane/FC2/卖 家/FC2-1234567"),
        # 总集编排在最前: VR、FC2、素人的也归它; 不知道是不是总集编的不猜.
        ({}, "XYZ-001", FilmFacts(True, None, "", compilation=True), "Amane/总集编/单集/XYZ/XYZ-001"),
        ({}, "XYZ-001", FilmFacts(True, None, None, compilation=True), "Amane/总集编/单集/XYZ/XYZ-001"),
        (
            {},
            "DSVR-001",
            FilmFacts(True, None, "精选", WorkFormat.VR, compilation=True),
            "Amane/总集编/系列/精选/DSVR-001",
        ),
        (
            {},
            "FC2-1234567",
            FilmFacts(True, ContentType.FC2, "", compilation=True),
            "Amane/总集编/单集/FC2/FC2-1234567",
        ),
        ({}, "XYZ-001", FilmFacts(True, None, "精选", compilation=None), "Amane/未分类/XYZ/XYZ-001"),
        (GROUPS, "XYZ-001", FilmFacts(True, None, "精选", compilation=True), "库/总集编/系列/精选/XYZ-001"),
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


@pytest.mark.parametrize(
    ("number", "facts", "seller", "expected"),
    [
        ("SSIS-001", LIBRARY, None, "Amane/未核实/SSIS/SSIS-001"),
        ("FC2-1234567", FilmFacts(), "甲", "Amane/未核实/FC2/甲/FC2-1234567"),
        ("FC2-1234567", FilmFacts(seller="乙"), "甲", "Amane/未核实/FC2/甲/FC2-1234567"),
        ("FC2-1234567", FilmFacts(seller="乙"), None, "Amane/未核实/FC2/乙/FC2-1234567"),
        ("FC2-1234567", FilmFacts(), "??", "Amane/未核实/FC2/未知卖家/FC2-1234567"),
    ],
)
def test_unverified_folders(number: str, facts: FilmFacts, seller: str | None, expected: str) -> None:
    layout = ArchiveLayout.from_config(Cloud115Config())
    assert "/".join(layout.unverified_folders(number, facts, seller)) == expected


def test_long_series_name_fits_the_115_limit() -> None:
    layout = ArchiveLayout.from_config(Cloud115Config())
    name = layout.folders("SSIS-001", FilmFacts(True, None, "長" * 120))[2]
    assert 100 < len(name.encode()) <= 255 and name.startswith("長長")


def test_film_facts_prefer_library_and_drop_conflicts() -> None:
    def film(metadata_id: int, series: str, content_type: ContentType = ContentType.CENSORED) -> LibraryFilm:
        return LibraryFilm(metadata_id, "x", False, content_type, series, "某片商")

    facts = film_facts(
        {
            "a1": [film(1, "甲")],
            "a2": [film(2, "甲"), film(3, "")],
            "a3": [film(4, "", ContentType.FC2), film(5, "")],
            "a4": [film(6, "", ContentType.FC2)],
            "a5": [film(7, "")],
            "a6": [film(8, ""), film(9, "")],
        },
        {1, 4},
        {
            "a1": ListedWork("清单里的名字", WorkFormat.FLAT),
            "b1": ListedWork("乙", WorkFormat.VR),
            "b2": ListedWork("乙", WorkFormat.FLAT, compilation=True),
        },
        {7, 8},
    )
    assert facts == {
        "a1": FilmFacts(True, ContentType.CENSORED, "甲", WorkFormat.VR),
        "a2": FilmFacts(True, ContentType.CENSORED, None, WorkFormat.FLAT),
        "a3": FilmFacts(True, None, "", None, "某片商"),
        "a4": FilmFacts(True, ContentType.FC2, "", WorkFormat.FLAT, "某片商"),
        "a5": FilmFacts(True, ContentType.CENSORED, "", WorkFormat.FLAT, compilation=True),
        "a6": FilmFacts(True, ContentType.CENSORED, "", WorkFormat.FLAT, compilation=None),
        "b1": FilmFacts(False, None, "乙", WorkFormat.VR),
        "b2": FilmFacts(False, None, "乙", WorkFormat.FLAT, compilation=True),
    }


def test_saved_groups_gain_the_compilation_groups_once() -> None:
    old = Cloud115Config.model_validate({"archive_groups": [{"folder": "甲"}, {"folder": "总集编/单集"}]})
    assert [group.folder for group in old.archive_groups] == ["总集编/系列", "甲", "总集编/单集"]
    saved = old.model_dump(mode="json")
    saved["archive_groups"] = saved["archive_groups"][1:]
    assert [group.folder for group in Cloud115Config.model_validate(saved).archive_groups] == ["甲", "总集编/单集"]
    assert Cloud115Config.model_validate({"archive_groups": []}).archive_groups == []


async def _catalog(
    repo: Repository, dmm_id: str, name: str, numbers: list[str], *, linked: str | None = None, prefix: str = ""
) -> None:
    async with repo._write_session() as session:
        catalog = SeriesCatalog(dmm_series_id=dmm_id, name=name)
        session.add(catalog)
        await session.flush()
        assert catalog.id is not None
        session.add_all(
            SeriesCatalogWork(catalog_id=catalog.id, number=number, title=f"{prefix}片名") for number in numbers
        )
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
    await _catalog(repo, "2", "没关联的", ["SSIS-002", "ABP-001"], prefix="【VR】")
    assert await repo.cloud115_listed_works() == {
        match_key("SSIS-001"): ListedWork("片库里的名字", WorkFormat.FLAT),
        match_key("SSIS-002"): ListedWork(None, None),
        match_key("ABP-001"): ListedWork("没关联的", WorkFormat.VR),
    }
    async with repo._write_session() as session:
        work = (await session.exec(select(SeriesCatalogWork).where(SeriesCatalogWork.number == "SSIS-001"))).one()
        work.kind = SeriesWorkKind.COMPILATION
        session.add(work)
        await session.commit()
    assert (await repo.cloud115_listed_works())[match_key("SSIS-001")].compilation is True
    assert (await repo.cloud115_listed_works([]))[match_key("SSIS-001")].compilation is False
    tagged = await repo.upsert_metadata("DSVR-001", tags=["VR専用"])
    titled = await repo.upsert_metadata("DSVR-002", title="【VR】片名")
    await repo.upsert_metadata("SVR-003", title="片名")
    assert await repo.cloud115_vr_films() == {tagged.id, titled.id}


@pytest.mark.usefixtures("holds_ready")
@pytest.mark.asyncio(loop_scope="function")
async def test_packed_originals_go_into_their_source_folder_unrenamed(repo: Repository) -> None:
    fake = FakeCloud115()
    fake.add("/好/原版 - DMM/SSIS-001_8K.rar", size=9, sha1="A" * 40)
    fake.add("/好/原版 - R18/SSIS-001.rar", size=8, sha1="B" * 40)
    fake.add("/好/原版 - IKOA/ABP-001.part1.rar", size=7, sha1="C" * 40)
    fake.add("/好/原版 - IKOA/ABP-001.part2.rar", size=6, sha1="D" * 40)
    fake.add("/好/没写来源/ABP-002.rar", size=3, sha1="1" * 40)
    fake.add("/好/外挂字幕/SSIS-001.srt", size=1)
    fake.add("/好/外挂字幕/SSIS-001/简体.ass", size=1)
    fake.add("/好/外挂字幕/ABP-009.rar", size=1, sha1="2" * 40)
    fake.add("/网上/SSIS-001.srt", size=1)
    fake.add("/网上/SSIS-001.zip", size=5, sha1="E" * 40)
    fake.add("/网上/DATA-001.zip", size=4, sha1="F" * 40)
    await repo.upsert_metadata("SSIS-001", series="某系列")
    cfg = Cloud115Config(include_paths=["/好", "/网上"], trusted_paths=["/好"])
    await Scanner(fake, repo, Classifier.from_config(cfg), scope=Scope.from_config(cfg), page_size=100).run()
    plan = await current_plan(repo, cfg, await repo.cloud115_library_films())
    # 番号查不到的压缩包 (DATA-001) 又没核实过: 多半不是影片, 不动.
    assert {(step.kind, step.target_path) for step in plan.moves} == {
        (Cloud115PlanKind.ORGANIZE_LIBRARY, "/Amane/系列/某系列/SSIS-001/DMM-原版/SSIS-001_8K.rar"),
        (Cloud115PlanKind.ORGANIZE_LIBRARY, "/Amane/系列/某系列/SSIS-001/R18-原版/SSIS-001.rar"),
        # 单独存放的字幕: 不论打没打包都放「字幕」; 没核实过的文件夹里的不动 (旁边有影片时跟着影片).
        (Cloud115PlanKind.ORGANIZE_LIBRARY, "/Amane/系列/某系列/SSIS-001/字幕/SSIS-001.srt"),
        (Cloud115PlanKind.ORGANIZE_LIBRARY, "/Amane/系列/某系列/SSIS-001/字幕/SSIS-001 简体.ass"),
        (Cloud115PlanKind.ORGANIZE_OTHER, "/Amane/未分类/ABP/ABP-009/字幕/ABP-009.rar"),
        (Cloud115PlanKind.ORGANIZE_OTHER, "/Amane/未分类/ABP/ABP-001/IKOA-原版/ABP-001.part1.rar"),
        (Cloud115PlanKind.ORGANIZE_OTHER, "/Amane/未分类/ABP/ABP-001/IKOA-原版/ABP-001.part2.rar"),
        (Cloud115PlanKind.ORGANIZE_UNVERIFIED, "/Amane/未核实/SSIS/SSIS-001/SSIS-001.zip"),
        (Cloud115PlanKind.ORGANIZE_UNVERIFIED, "/Amane/未核实/SSIS/SSIS-001/SSIS-001.srt"),
        (Cloud115PlanKind.REVIEW, "/Amane/待审核/好/没写来源/ABP-002.rar"),
    }
    assert plan.blocked == []


@pytest.mark.usefixtures("holds_ready")
@pytest.mark.asyncio(loop_scope="function")
async def test_loose_subtitles_with_the_same_name(repo: Repository) -> None:
    """同名的单独字幕: 内容相同的留一份 (已经归档的那份也算), 内容不同的都留, 后面的加序号."""
    fake = FakeCloud115()
    archived = "/Amane/未分类/ABP/ABP-009/字幕"
    fake.add(f"{archived}/ABP-009.srt", size=5, sha1="A" * 40)
    fake.add("/好/字幕一/ABP-009.srt", size=5, sha1="A" * 40)
    fake.add("/好/字幕二/ABP-009.srt", size=5, sha1="B" * 40)
    fake.add("/好/字幕三/ABP-009.srt", size=6, sha1="C" * 40)
    fake.add("/好/字幕四/ABP-009.srt", size=5, sha1="B" * 40)
    fake.add("/好/字幕五/ABP-009.srt", size=0)
    fake.add("/好/字幕六/ABP-009.srt", size=0)
    cfg = Cloud115Config(include_paths=["/好"], trusted_paths=["/好"], archive_mode="move")
    await Scanner(fake, repo, Classifier.from_config(cfg), scope=Scope.from_config(cfg), page_size=100).run()
    plan = await current_plan(repo, cfg, await repo.cloud115_library_films())
    moved = {step.target_path.removeprefix(f"{archived}/"): step.file.sha1 for step in plan.moves}
    assert {name: sha1 for name, sha1 in moved.items() if sha1} == {
        "ABP-009-2.srt": "B" * 40,
        "ABP-009-3.srt": "C" * 40,
    }
    assert len(moved) == 4  # 空文件没有内容可比, 都留
    kept = {(step.file.sha1, step.keeper.sha1 if step.keeper else None) for step in plan.deletes}
    assert kept == {("A" * 40, "A" * 40), ("B" * 40, "B" * 40)} and len(plan.deletes) == 2
    assert plan.blocked == []


@pytest.mark.usefixtures("holds_ready")
@pytest.mark.asyncio(loop_scope="function")
async def test_archived_film_moves_with_its_whole_folder(repo: Repository) -> None:
    fake = FakeCloud115()
    old = "/Amane/未分类/SSIS/SSIS-001"
    names = [
        "DMM-原版/SSIS-001.mp4",
        "DMM-原版/SSIS-001.zh.srt",
        "DMM-原版/预览/1.jpg",
        "DMM-NAS版/SSIS-001.mkv",
        "DMM-NAS版/poster.jpg",
        "字幕/SSIS-001.ass",
        "SSIS-001.nfo",
        "SSIS-001.data",
        "SSIS-001.internal.part1.rar",
    ]
    for index, name in enumerate(names):
        fake.add(f"{old}/{name}", size=900 + index, sha1=f"{index}" * 40)
    fake.add("/Amane/未分类/SSIS/SSIS-002/DMM-原版/SSIS-002.mp4", size=800, sha1="C" * 40)
    fake.add("/Amane/未分类/SSIS/SSIS-002/DMM-原版/SSIS-002.srt", size=1)
    fake.add("/Amane/未分类/SSIS/SSIS-002/SSIS-002.data.rar", size=1, sha1="8" * 40)
    fake.add("/下载/DMM/SSIS-003.mp4", size=800, sha1="D" * 40)
    fake.add("/下载/DMM/别的.srt", size=1)
    fake.add("/下载/DMM/SSIS-003.internal", size=7, sha1="9" * 40)
    # 有一个来源定不了、留在原处: 番号文件夹里的包不带走, 各来源旁边的照跟.
    fake.add("/Amane/未分类/ABP/ABP-009/DMM-原版/ABP-009.mp4", size=800, sha1="E" * 40)
    fake.add("/Amane/未分类/ABP/ABP-009/DMM-原版/ABP-009.srt", size=1)
    fake.add("/Amane/未分类/ABP/ABP-009/旧/ABP-009 4K.mp4", size=801, sha1="F" * 40)
    fake.add("/Amane/未分类/ABP/ABP-009/旧/ABP-009.srt", size=1)
    fake.add("/Amane/未分类/ABP/ABP-009/ABP-009.data.rar", size=1, sha1="7" * 40)
    await repo.upsert_metadata("SSIS-001", series="某系列")
    await repo.upsert_metadata("ABP-009", series="某系列")
    cfg = Cloud115Config(include_paths=["/下载"], trusted_paths=["/下载"], junk_keyword_max_mb=0)
    await Scanner(fake, repo, Classifier.from_config(cfg), scope=Scope.from_config(cfg), page_size=100).run()

    plan = await current_plan(repo, cfg, await repo.cloud115_library_films())
    library, other = Cloud115PlanKind.ORGANIZE_LIBRARY, Cloud115PlanKind.ORGANIZE_OTHER
    moves = {(step.file.path, step.target_path, step.kind) for step in plan.moves}
    assert moves == {(f"{old}/{name}", f"/Amane/系列/某系列/SSIS-001/{name}", library) for name in names} | {
        (f"/Amane/未分类/ABP/ABP-009/{name}", f"/Amane/系列/某系列/ABP-009/{name}", library)
        for name in ("DMM-原版/ABP-009.mp4", "DMM-原版/ABP-009.srt")
    } | {("/下载/DMM/SSIS-003.mp4", "/Amane/未分类/SSIS/SSIS-003/DMM-原版/SSIS-003.mp4", other)}
    assert plan.in_place == 2


@pytest.mark.asyncio
async def test_paused_films_are_left_alone_with_everything_beside_them(repo: Repository) -> None:
    fake = FakeCloud115()
    for path, sha1 in {
        "/下载/DMM/SSIS-001/SSIS-001.mp4": "A",
        "/下载/DMM/SSIS-001/SSIS-001.srt": "1",
        "/下载/DMM/SSIS-001/广告.url": "2",
        "/下载/DMM/手动认领的.mp4": "B",
        "/下载/DMM/认错的 ABP-777.mp4": "C",
        # 文件名认成别的番号, 只有文件夹名对得上.
        "/下载/DMM/ABP-777 合集/IPX-555.mp4": "E",
        # 与暂停的那部内容相同、番号不同的几份: 不知道哪份对, 都不删.
        "/下载/R18/IPX-100.mp4": "A",
        "/下载/R18/IPX-100(1).mp4": "A",
        "/下载/DMM/SSIS-002/SSIS-002.mp4": "D",
        "/下载/DMM/SSIS-002/广告.url": "3",
    }.items():
        fake.add(path, size=900, sha1=sha1 * 40)
    cfg = Cloud115Config(include_paths=["/下载"], trusted_paths=["/下载"], junk_keyword_max_mb=0)
    await Scanner(fake, repo, Classifier.from_config(cfg), scope=Scope.from_config(cfg), page_size=100).run()
    ids = {row.name: row.id for row in await repo.cloud115_files()}
    await repo.cloud115_annotate(ids["手动认领的.mp4"], manual_number="SSIS-001")
    await repo.cloud115_annotate(ids["认错的 ABP-777.mp4"], manual_number="ABP-778")

    with pytest.raises(HoldsUnavailable, match="还没导入"):
        await current_plan(repo, cfg, {})
    await repo.add_processing_holds([HoldEntry("ssis001"), HoldEntry("ABP-777")], initialize=True)
    plan = await current_plan(repo, cfg, {})
    assert plan.paused == 4
    assert {step.file.path for step in plan.deletes} == {"/下载/DMM/SSIS-002/广告.url"}
    assert {step.number for step in plan.moves} == {"SSIS-002", "IPX-100"}
    assert all("SSIS-001" not in step.target_path and "ABP" not in step.target_path for step in plan.moves)


@pytest.mark.asyncio
async def test_unreadable_marks_are_not_taken_for_no_marks(repo: Repository, monkeypatch: pytest.MonkeyPatch) -> None:
    async def fail() -> ProcessingHoldSnapshot:
        raise ProcessingHoldUnavailable("database is locked")

    monkeypatch.setattr(repo, "processing_hold_snapshot", fail)
    with pytest.raises(HoldsUnavailable, match=r"读不出.*先不执行"):
        await current_plan(repo, Cloud115Config(include_paths=["/下载"]), {})

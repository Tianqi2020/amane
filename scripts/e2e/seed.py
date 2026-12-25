"""(fork) 浏览器测试 (web/e2e/) 的数据目录模板: 截图用的合成数据集, 加上测试要用的状态与一份期望清单.

在 ``scripts/docs_screenshots/seed.py`` 的数据之上补:

- 一部精选与一部短片合并 (``seed_compilations.py``), 让合集识别的页签、角标与筛选有内容;
- 收藏 (影片、演员、系列) 与一部已弃置的影片, 让收藏按钮、弃置筛选有内容;
- 一份已订阅的系列作品清单 (含库里没有的新片), 让系列补全页与顶栏的新片提醒有内容;
- ``config.toml``: 所有任务类型留队不认领 (测试里点出的任务只入队、不真去刮站), 启动时不询问上次没做完的任务,
  并填好弃置要用的文件夹;
- ``manifest.json``: 每部影片的分类、媒体库、收藏与弃置状态, 以及各分类名对应的 id.
  组合筛选测试按这份清单算期望的番号集合, 不拿接口返回的条数当判据.

不访问网络. 用法: uv run python -m scripts.e2e.seed --data-dir <空目录> [--font <CJK 字体>] [--bulk <部数>]

``--bulk`` 另加这么多部只有基本信息的影片 (番号 ``BULK-00001`` 起), 测大片库时的翻页、排序与搜索; 它们单独列在期望清单的 ``bulk`` 里.
"""

from __future__ import annotations

import argparse
import asyncio
import json
import logging
import sys
from datetime import UTC, date, datetime, timedelta
from pathlib import Path

from sqlmodel import col, select
from sqlmodel.ext.asyncio.session import AsyncSession

from amane.config.manager import HotSettings
from amane.db.discard import DiscardRecord
from amane.db.engine import create_async_engine_from_path
from amane.db.models import (
    Actor,
    Director,
    Library,
    MediaFile,
    Metadata,
    Publisher,
    Series,
    SeriesCatalog,
    SeriesCatalogLink,
    SeriesCatalogWork,
    Studio,
    Tag,
)
from amane.db.repository import Repository
from amane.enums import TaskType
from amane.parsing.file_info import ContentType
from scripts.docs_screenshots.seed import ACTORS, MOVIES, VR_NUMBERS, find_font, seed
from scripts.e2e.seed_cloud115 import CLOUD115, add_originals, cloud115_config
from scripts.e2e.seed_compilations import COMPILATIONS, add_compilations
from scripts.e2e.seed_reviews import DEDUP_NAMES, FORUM_NUMBER, REVIEWS, TRACKED_NUMBER, add_reviews
from scripts.e2e.seed_transcode import TRANSCODE, add_transcodes, transcode_folders

logger = logging.getLogger("e2e.seed")

#: ``--bulk`` 所加影片的番号前缀.
BULK_PREFIX = "BULK-"
#: 收藏的影片、演员、系列; 数量都少于全部, 收藏按钮按下后应只剩这些.
FAVORITE_NUMBERS: tuple[str, ...] = ("ABC-001", "ABC-004", "XYZ-002")
FAVORITE_ACTORS: tuple[str, ...] = ("演员 A", "演员 C")
FAVORITE_SERIES: tuple[str, ...] = ("系列 2",)
#: 已弃置的影片 (挂着媒体库文件); 片库不加筛选时不列出, 搜索或选「已弃置」才列出.
DISCARDED_NUMBERS: tuple[str, ...] = ("ABC-014",)
#: 已订阅的系列清单: 系列名, (番号, 是否新片); 库里没有的番号在系列补全页算缺片.
SERIES_CATALOG: tuple[str, tuple[tuple[str, bool], ...]] = (
    "系列 1",
    (("ABC-001", False), ("ABC-013", False), ("ABC-090", False), ("ABC-091", True)),
)

FACET_MODELS: dict[str, type[Studio] | type[Publisher] | type[Series] | type[Tag] | type[Director] | type[Actor]] = {
    "studio": Studio,
    "publisher": Publisher,
    "series": Series,
    "tag": Tag,
    "director": Director,
    "actor": Actor,
}


def _config_toml(data_dir: Path) -> str:
    held = ", ".join(json.dumps(t.value) for t in TaskType)
    # 弃置的等待上传文件夹与 rar 程序: 没有时批量弃置提交不了. 任务都留队, 不会真去打包, rar 用解释器顶替.
    archive_root = json.dumps(str((data_dir / "archive").resolve()), ensure_ascii=False)
    cloud115 = cloud115_config()
    cloud115_paths = "\n".join(
        f"{key} = {json.dumps(paths, ensure_ascii=False)}"
        for key, paths in (("include_paths", cloud115.include_paths), ("trusted_paths", cloud115.trusted_paths))
    )
    places = {name: json.dumps(str(path), ensure_ascii=False) for name, path in transcode_folders(data_dir).items()}
    return (
        f'[worker]\nheld_types = [{held}]\nresume_on_start = "continue"\n\n'
        f"[discard]\narchive_root = {archive_root}\nrar_path = {json.dumps(sys.executable, ensure_ascii=False)}\n\n"
        f"[cloud115]\n{cloud115_paths}\nfetch_folder = {places['fetched']}\n\n"
        f"[transcode]\noutput_folder = {places['done']}\nreplaced_folder = {places['replaced']}\n"
    )


async def _apply_states(data_dir: Path, metadata_ids: dict[str, int]) -> None:
    engine = await create_async_engine_from_path(data_dir / "amane.db")
    try:
        repo = Repository(engine)
        favorite_tag = HotSettings().feature_tags.favorite
        await repo.apply_feature_user_tag(
            [metadata_ids[n] for n in FAVORITE_NUMBERS], name=favorite_tag, action="attach"
        )
        async with AsyncSession(engine, expire_on_commit=False) as session:
            actors = (await session.exec(select(Actor).where(col(Actor.name).in_(FAVORITE_ACTORS)))).all()
            actor_ids = [a.id for a in actors if a.id is not None]
            for series in (await session.exec(select(Series).where(col(Series.name).in_(FAVORITE_SERIES)))).all():
                series.is_favorite = True
                session.add(series)
            now = datetime.now(UTC)
            for number in DISCARDED_NUMBERS:
                row = await session.get(Metadata, metadata_ids[number])
                if row is None:
                    raise RuntimeError(f"影片未写入: {number}")
                row.discarded_at = now
                row.discard = DiscardRecord(reasons=["画质差"], comment="").model_dump(mode="json")
                session.add(row)
            session.add(await _series_catalog(session, now))
            await add_reviews(session, metadata_ids, (data_dir / "media").resolve())
            await session.commit()
        await repo.apply_feature_user_tag(actor_ids, name=favorite_tag, action="attach", scope="actor")
        await add_originals(engine, repo)
        await add_compilations(repo, metadata_ids)
        await add_transcodes(repo, data_dir)
    finally:
        await engine.dispose()


async def _series_catalog(session: AsyncSession, now: datetime) -> SeriesCatalogLink:
    name, works = SERIES_CATALOG
    series = (await session.exec(select(Series).where(Series.name == name))).first()
    if series is None or series.id is None:
        raise RuntimeError(f"系列未由影片写入: {name}")
    catalog = SeriesCatalog(
        dmm_series_id="e2e-series-1", name=name, refreshed_at=now, initialized=True, subscribed_at=now
    )
    session.add(catalog)
    await session.flush()
    if catalog.id is None:
        raise RuntimeError("系列清单没有写入")
    for index, (number, is_new) in enumerate(works):
        session.add(
            SeriesCatalogWork(
                catalog_id=catalog.id,
                number=number,
                title=f"清单作品 {index + 1}",
                release=f"2024-0{index + 1}-01",
                is_new=is_new,
                listed_on={"dmm": True},
            )
        )
    return SeriesCatalogLink(series_id=series.id, catalog_id=catalog.id, checked_at=now)


async def _manifest(data_dir: Path, metadata_ids: dict[str, int]) -> dict[str, object]:
    engine = await create_async_engine_from_path(data_dir / "amane.db")
    try:
        async with AsyncSession(engine, expire_on_commit=False) as session:
            facets = {
                kind: {row.name: row.id for row in (await session.exec(select(model))).all()}
                for kind, model in FACET_MODELS.items()
            }
            libraries = {lib.name: lib.id for lib in (await session.exec(select(Library))).all()}
            catalogs = {c.name: c.id for c in (await session.exec(select(SeriesCatalog))).all()}
            files = (await session.exec(select(MediaFile).where(col(MediaFile.metadata_id).is_not(None)))).all()
            bulk_query = select(Metadata).where(col(Metadata.number).startswith(BULK_PREFIX)).order_by(col(Metadata.id))
            bulk_rows = (await session.exec(bulk_query)).all()
    finally:
        await engine.dispose()
    libraries_of: dict[int, set[int]] = {}
    for file in files:
        if file.metadata_id is not None:
            libraries_of.setdefault(file.metadata_id, set()).add(file.library_id)
    movies = [
        {
            "id": metadata_ids[m.number],
            "number": m.number,
            "title": m.title,
            "release": m.release,
            "runtime": m.runtime,
            "score": m.score,
            "studio": m.studio,
            "publisher": m.publisher,
            "series": m.series,
            "directors": m.directors,
            "actors": m.actors,
            "tags": [*m.tags, "VR"] if m.number in VR_NUMBERS else m.tags,
            "vr": m.number in VR_NUMBERS,
            "library_ids": sorted(libraries_of.get(metadata_ids[m.number], set())),
            "favorite": m.number in FAVORITE_NUMBERS,
            "discarded": m.number in DISCARDED_NUMBERS,
            "compilation": COMPILATIONS.get(m.number),
        }
        for m in MOVIES
    ]
    # 按 id 升序: 后端排序键相同时按它定先后, 且都排在上面那些影片之后.
    bulk = [
        {
            "id": row.id,
            "number": row.number,
            "title": row.title,
            "release": row.release,
            "runtime": row.runtime,
            "score": 0,
            "studio": row.studio,
            "publisher": "",
            "series": None,
            "directors": [],
            "actors": [],
            "tags": [],
            "vr": False,
            "library_ids": [],
            "favorite": False,
            "discarded": False,
            "compilation": None,
        }
        for row in bulk_rows
    ]
    return {
        "movies": movies,
        "bulk": bulk,
        "actors": [{"name": a.name, "gender": a.gender.value, "favorite": a.name in FAVORITE_ACTORS} for a in ACTORS],
        "favorite_series": list(FAVORITE_SERIES),
        "facets": facets,
        "libraries": libraries,
        "series_catalogs": catalogs,
        "reviews": REVIEWS,
        "dedup_names": list(DEDUP_NAMES),
        "forum": {"number": FORUM_NUMBER, "tracked": TRACKED_NUMBER},
        "cloud115": CLOUD115,
        "transcode": TRANSCODE,
    }


async def _add_bulk(data_dir: Path, count: int) -> None:
    engine = await create_async_engine_from_path(data_dir / "amane.db")
    first = date(2000, 1, 1)
    try:
        async with AsyncSession(engine) as session:
            session.add_all(
                Metadata(
                    number=f"{BULK_PREFIX}{index:05d}",
                    content_type=ContentType.CENSORED,
                    title=f"大片库作品 {index}",
                    release=(first + timedelta(days=index % 9000)).isoformat(),
                    runtime=60 + index % 120,
                    studio=f"制作商 {index % 40}",
                )
                for index in range(1, count + 1)
            )
            await session.commit()
    finally:
        await engine.dispose()


async def build(data_dir: Path, font: Path, bulk: int) -> None:
    result = await seed(data_dir, font)
    await _apply_states(data_dir, result.metadata_ids)
    if bulk > 0:
        await _add_bulk(data_dir, bulk)
    manifest = await _manifest(data_dir, result.metadata_ids)
    (data_dir / "config.toml").write_text(_config_toml(data_dir), encoding="utf-8")
    (data_dir / "manifest.json").write_text(json.dumps(manifest, ensure_ascii=False, indent=1), encoding="utf-8")


def main() -> int:
    parser = argparse.ArgumentParser(description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter)
    parser.add_argument("--data-dir", type=Path, required=True)
    parser.add_argument("--font", type=Path, default=None)
    parser.add_argument("--bulk", type=int, default=0)
    args = parser.parse_args()
    logging.basicConfig(level=logging.INFO, format="%(message)s")
    data_dir: Path = args.data_dir
    if (data_dir / "amane.db").exists():
        raise SystemExit(f"{data_dir} 已有数据库; 只向全新目录写入")
    asyncio.run(build(data_dir, args.font or find_font(), args.bulk))
    return 0


if __name__ == "__main__":
    raise SystemExit(main())

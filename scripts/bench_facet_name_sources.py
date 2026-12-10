"""合成基准: 一个 N 部片的大标签, 待审页「带来源概要」要花多久 (``python scripts/bench_facet_name_sources.py [N]``).

在系统临时目录建一个空库, 灌 N 部带各站快照的影片, 量 ``facet_name_sources(limit=0)`` (计数) 与 ``facet_name_sites``
(判断语言用的 DISTINCT 站点集合). 跑完删掉临时库.
"""

import asyncio
import sys
import tempfile
import time
from pathlib import Path

from sqlalchemy.ext.asyncio import create_async_engine
from sqlmodel import SQLModel

from amane.db.models import FacetKind, Metadata, MetadataTag, Tag
from amane.db.repository import Repository

SITES = ["dmm", "javbus", "javdb", "javlibrary", "r18dev:jp", "r18dev:zh_cn", "official", "mgstage"]


async def main(films: int) -> None:
    with tempfile.TemporaryDirectory() as tmp:
        engine = create_async_engine(f"sqlite+aiosqlite:///{Path(tmp) / 'bench.db'}")
        async with engine.begin() as conn:
            await conn.run_sync(SQLModel.metadata.create_all)
        repo = Repository(engine)
        async with repo._write_session() as session:
            tag = Tag(name="Big Tag")
            session.add(tag)
            await session.flush()
            assert tag.id is not None
            for i in range(films):
                raw = {site: {"tags": ["Big Tag", f"x{i}"], "title": "t" * 200} for site in SITES}
                meta = Metadata(number=f"B-{i:05d}", tags=["Big Tag"], raw=raw, field_sources={"tags": "dmm"})
                session.add(meta)
                await session.flush()
                assert meta.id is not None
                session.add(MetadataTag(metadata_id=meta.id, tag_id=tag.id))
            await session.commit()
        for label, call in (
            ("counts  facet_name_sources(limit=0)", lambda: repo.facet_name_sources(FacetKind.TAG, "Big Tag", limit=0)),
            ("sites   facet_name_sites (DISTINCT) ", lambda: repo.facet_name_sites(FacetKind.TAG, "Big Tag")),
        ):
            started = time.perf_counter()
            result = await call()
            print(f"{label}: {time.perf_counter() - started:.3f}s ({films} films)", type(result).__name__)  # noqa: T201
        await engine.dispose()


if __name__ == "__main__":
    asyncio.run(main(int(sys.argv[1]) if len(sys.argv) > 1 else 10_000))

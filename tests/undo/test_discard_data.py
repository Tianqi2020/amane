"""(fork) 删除弃置片的数据: 缓存文件与第一、二层记录进修改记录, 整批恢复后都回来."""

from pathlib import Path

import pytest

from amane.db import raw_archive
from amane.db.repository import Repository
from amane.lineage.store import LineageStore
from amane.media import ResourceStore
from amane.media.discard_data import DeleteStores, delete_discarded_data, discard_film_resources
from amane.sources.pages import RawPageStore
from amane.sources.store import SourcesStore
from tests.media.test_discard_data import COVER, _gone, _put

pytestmark = pytest.mark.asyncio


async def test_deleted_discarded_data_comes_back(repo: Repository, tmp_path: Path) -> None:
    store = ResourceStore(engine=repo._engine, base_dir=tmp_path / "resources")
    lineage = LineageStore(tmp_path / "lineage.db")
    pages = RawPageStore(tmp_path / "pages.db")
    sources = SourcesStore(tmp_path / "sources.db", pages)
    raw_archive.set_archive_dir(tmp_path / "archive")
    try:
        meta = await _gone(repo)
        assert meta.id is not None
        await _put(store, COVER, b"cover")
        await discard_film_resources(repo, store, meta)
        row = await store.get_by_url(COVER)
        assert row is not None
        cached = store.full_path(row)
        await lineage.record_judgment(
            {"number": meta.number, "variant": "", "metadata_id": meta.id},
            [{"site_key": "dmm", "verdict": "ok"}],
            [{"field": "title", "value_hash": "h", "origin": "scrape", "value": '"t"'}],
            source="test",
        )
        sha = (await pages.put_many([(b"<page>", "text/html")]))[0]
        conn = await sources.connection()
        await conn.execute(
            "INSERT INTO snapshots (created_at, code_version, source, subject_kind, subject_key, metadata_id, site_key,"
            " payload_sha256, payload, detail_url, fetched_at, page_shas) VALUES ('2026-01-01', 'v', 't', 'movie', ?,"
            " ?, 'dmm', ?, ?, 'https://s/a', '2026-01-01', ?)",
            (meta.number, meta.id, sha, b"x", f'["{sha}"]'),
        )
        await conn.commit()

        report = await delete_discarded_data(repo, store, DeleteStores(lineage, sources), metadata_id=meta.id)

        assert report.deleted == 1 and report.lineage_error is None and report.sources_error is None
        assert not cached.exists() and await store.get_by_url(COVER) is None
        records, _ = await repo.list_undo_records()
        batch = records[0].batch
        assert batch and {r.batch for r in records} == {batch}

        result = await repo.restore_undo_batch(batch)

        assert result is not None and not result.missing
        assert await repo.get_metadata(meta.id) is not None
        assert cached.read_bytes() == b"cover" and await store.get_by_url(COVER) is not None
        assert await lineage.rows("identity_judgments", current=False)
        async with conn.execute("SELECT payload FROM snapshots") as cur:
            assert [r[0] async for r in cur] == [b"x"]
        assert await pages.list_shas(None, 10) == [sha]
    finally:
        raw_archive.set_archive_dir(None)
        await lineage.close()
        await sources.close()
        await pages.close()

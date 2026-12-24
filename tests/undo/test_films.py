"""(fork) 删影片、批量删、删弃置片数据、合并影片: 都能放回."""

import pytest
from sqlmodel import SQLModel, select

from amane.db.models import Comment, FacetFilmRule, FacetKind, MediaFile, Metadata, MetadataUserTag, UserTag
from amane.db.repository import Repository

pytestmark = pytest.mark.asyncio(loop_scope="function")


async def _all(repo: Repository, model: type[SQLModel]) -> list:
    async with repo._session() as session:
        return list((await session.exec(select(model))).all())


async def _add(repo: Repository, *rows: SQLModel) -> None:
    async with repo._write_session() as session:
        session.add_all(rows)
        await session.commit()


async def _film(repo: Repository, number: str, **fields: object) -> int:
    meta = await repo.upsert_metadata(number, **fields)  # type: ignore[arg-type]
    assert meta.id is not None
    await repo.create_comment(meta.id, f"评 {number}")
    return meta.id


async def _records(repo: Repository) -> list:
    return (await repo.list_undo_records(limit=200))[0]


async def test_deleted_film_comes_back_with_file_binding(repo: Repository) -> None:
    library = await repo.create_library(name="库", path="/lib")
    assert library.id is not None
    film = await _film(repo, "AAA-001", title="手改的标题")
    await _add(repo, MediaFile(path="/lib/a.mp4", path_key="/lib/a.mp4", library_id=library.id, metadata_id=film))
    await _add(repo, FacetFilmRule(kind=FacetKind.STUDIO, metadata_id=film, source_name="甲", target_name="乙"))
    before = (await _all(repo, MediaFile))[0]

    assert await repo.delete_metadata(film)
    [record] = await _records(repo)
    assert (record.kind, record.title, record.entity_id) == ("film_delete", "删除影片 AAA-001", film)
    result = await repo.restore_undo(record.id)

    assert result is not None and not result.missing and not result.skipped
    [meta] = await _all(repo, Metadata)
    assert (meta.id, meta.title) == (film, "手改的标题")
    [media] = await _all(repo, MediaFile)
    assert (media.metadata_id, media.status) == (film, before.status)
    assert len(await _all(repo, Comment)) == 1 and len(await _all(repo, FacetFilmRule)) == 1


async def test_batch_delete_is_recorded_per_chunk_and_restored_together(
    repo: Repository, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setattr("amane.db.repos.metadata.BATCH_SIZE", 2)
    films = [await _film(repo, f"AAA-00{i}", actors=["演员甲"]) for i in range(3)]
    assert await repo.batch_delete_metadata([*films, 999]) == (3, 1)
    records = await _records(repo)
    assert len(records) == 2 and len({r.batch for r in records}) == 1 and records[0].batch

    result = await repo.restore_undo_batch(records[0].batch)
    assert result is not None and not result.missing and not result.already
    assert sorted(m.id for m in await _all(repo, Metadata)) == films
    assert len(await _all(repo, Comment)) == 3
    again = await repo.restore_undo_batch(records[0].batch)
    assert again is not None and again.already and again.restored == 0


async def test_merge_can_be_undone(repo: Repository) -> None:
    target = await _film(repo, "AAA-001")
    source = await _film(repo, "BBB-002", raw={"javdb": {"title": "来源"}})
    await _add(repo, UserTag(id=1, name="标"))
    await _add(repo, MetadataUserTag(metadata_id=source, user_tag_id=1))

    await repo.merge_metadata_entries(target, [source])
    [record] = [r for r in await _records(repo) if r.kind == "film_merge"]
    result = await repo.restore_undo(record.id)

    assert result is not None and not result.missing and not result.skipped
    by_id = {m.id: m for m in await _all(repo, Metadata)}
    assert set(by_id) == {target, source} and not by_id[target].raw and by_id[source].raw
    assert {(c.metadata_id, c.body) for c in await _all(repo, Comment)} == {
        (target, "评 AAA-001"),
        (source, "评 BBB-002"),
    }
    assert [(t.metadata_id, t.user_tag_id) for t in await _all(repo, MetadataUserTag)] == [(source, 1)]

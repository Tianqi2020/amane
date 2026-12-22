"""(fork) 弃置时在 rar 旁放 ``.data`` 包 (项目数据 zip): 内容、命名、回退与撤销."""

from __future__ import annotations

import json
from typing import TYPE_CHECKING, Any

import pytest

from amane.db.discard import DiscardRecord
from amane.handlers import DiscardHandler, DiscardRestoreHandler, DiscardRestorePayload
from amane.library.discard_pack import FORMAT_VERSION, METADATA_NAME, NFO_NAME
from amane.library.pack_io import SUMS_NAME, PackDraft, write_draft
from tests.handlers.discard_packs import read_pack
from tests.handlers.test_discard import _make
from tests.media.test_discard_data import COVER, POSTER, _put

if TYPE_CHECKING:
    from pathlib import Path

    from amane.db.repository import Repository
    from amane.media import ResourceStore


def _packs(root: Path) -> list[Path]:
    return sorted(root.rglob("*.data"))


@pytest.mark.asyncio(loop_scope="function")
async def test_discard_writes_data_pack_next_to_rar(
    repo: Repository, resource_store: ResourceStore, tmp_path: Path, fake_rar: str
) -> None:
    case = await _make(repo, tmp_path, fake_rar)
    await repo.upsert_metadata(
        number="ABC-123",
        title="标题",
        plot="简介",
        actors=["演员甲"],
        studio="片商甲",
        publisher="厂牌甲",
        series="系列甲",
        tags=["标签甲"],
        directors=["导演甲"],
        thumb_urls=[COVER],
        poster_urls=[POSTER],
        field_sources={"title": "dmm", "plot": "javdb"},
    )
    actor = (await repo.get_actors_by_names(["演员甲"]))[0]
    assert actor.id is not None
    await repo.add_actor_alias(actor.id, "别名甲")
    await _put(resource_store, COVER, b"cover-bytes")
    await _put(resource_store, POSTER, b"poster-bytes")
    handler = DiscardHandler(case.repo, case.hot, resource_store=resource_store)

    result = await handler.handle(case.payload())

    assert result.success is True, result.error
    [archive] = case.archives()
    [pack] = _packs(case.root)
    assert pack.parent == archive.parent and pack.stem == archive.stem  # 紧挨 rar, 同名
    assert not [p for p in case.root.rglob("*") if ".partial" in p.name]
    members = read_pack(pack, fake_rar)
    assert sorted(members) == sorted([METADATA_NAME, NFO_NAME, "cover.jpg", "poster.jpg", SUMS_NAME])
    data = json.loads(members[METADATA_NAME])
    assert members["cover.jpg"] == b"cover-bytes" and members["poster.jpg"] == b"poster-bytes"
    nfo = members[NFO_NAME].decode("utf-8")
    fresh = await case.refreshed()
    assert fresh.discarded_at is not None
    assert data["format_version"] == FORMAT_VERSION
    assert data["number"] == "ABC-123" and data["title"] == "标题"
    assert data["project"] == "amane" and data["project_version"] and data["project_build"]
    assert data["field_sources"] == {"title": "dmm", "plot": "javdb"}
    assert data["fields"]["plot"] == "简介"
    assert data["actors"] == [{"name": "演员甲", "aliases": ["别名甲"]}]
    assert data["categories"] == {
        "tags": ["标签甲"],
        "studio": "片商甲",
        "publisher": "厂牌甲",
        "series": "系列甲",
        "directors": ["导演甲"],
    }
    assert data["discard"]["reasons"] == ["画质差"] and data["discard"]["comment"] == "不要了"
    assert data["discard"]["discarded_at"].startswith(fresh.discarded_at.strftime("%Y-%m-%dT%H:%M:%S"))
    assert "<num>ABC-123</num>" in nfo and "演员甲" in nfo
    record = DiscardRecord.model_validate(fresh.discard)
    assert record.archives[0].data_path == str(pack)


@pytest.mark.asyncio(loop_scope="function")
async def test_data_pack_without_resource_store_has_no_images(repo: Repository, tmp_path: Path, fake_rar: str) -> None:
    case = await _make(repo, tmp_path, fake_rar)

    result = await DiscardHandler(case.repo, case.hot).handle(case.payload())

    assert result.success is True, result.error
    [pack] = _packs(case.root)
    assert sorted(read_pack(pack, fake_rar)) == sorted([METADATA_NAME, NFO_NAME, SUMS_NAME])


@pytest.mark.asyncio(loop_scope="function")
async def test_multi_version_packs_are_named_like_their_rar(repo: Repository, tmp_path: Path, fake_rar: str) -> None:
    case = await _make(repo, tmp_path, fake_rar, stems=("ABC-123.cd1", "ABC-123.cd2"))

    result = await DiscardHandler(case.repo, case.hot).handle(case.payload())

    assert result.success is True, result.error
    assert [p.name for p in case.archives()] == ["ABC-123-CD1.rar", "ABC-123-CD2.rar"]
    assert [p.name for p in _packs(case.root)] == ["ABC-123-CD1.data", "ABC-123-CD2.data"]
    record = DiscardRecord.model_validate((await case.refreshed()).discard)
    assert sorted(a.data_path or "" for a in record.archives) == sorted(str(p) for p in _packs(case.root))


@pytest.mark.asyncio(loop_scope="function")
async def test_data_pack_failure_removes_rar_and_leaves_originals(
    repo: Repository, tmp_path: Path, fake_rar: str, monkeypatch: pytest.MonkeyPatch
) -> None:
    case = await _make(repo, tmp_path, fake_rar)

    def boom(draft: PackDraft, *args: Any, **kwargs: Any) -> None:
        if draft.path.suffix == ".data":
            raise OSError("disk full")
        write_draft(draft, *args, **kwargs)

    monkeypatch.setattr("amane.media.packs.write_draft", boom)

    result = await DiscardHandler(case.repo, case.hot).handle(case.payload())

    assert result.success is False and "disk full" in (result.error or "")
    case.untouched()
    assert case.archives() == [] and _packs(case.root) == []
    assert (await case.refreshed()).discarded_at is None


@pytest.mark.asyncio(loop_scope="function")
async def test_db_failure_after_packs_removes_both(
    repo: Repository, tmp_path: Path, fake_rar: str, monkeypatch: pytest.MonkeyPatch
) -> None:
    case = await _make(repo, tmp_path, fake_rar)

    async def none(*_a: object, **_k: object) -> None:
        return None

    monkeypatch.setattr(repo, "apply_metadata_discard", none)

    result = await DiscardHandler(case.repo, case.hot).handle(case.payload())

    assert result.success is False
    case.untouched()
    assert case.archives() == [] and _packs(case.root) == []


@pytest.mark.asyncio(loop_scope="function")
async def test_restore_keeps_rar_and_data_pack_side_by_side(repo: Repository, tmp_path: Path, fake_rar: str) -> None:
    """撤销弃置照 rar 的做法: 压缩包留在待上传目录, 紧挨着的 .data 同样不动."""
    case = await _make(repo, tmp_path, fake_rar)
    assert (await DiscardHandler(case.repo, case.hot).handle(case.payload())).success
    assert case.metadata.id is not None

    result = await DiscardRestoreHandler(case.repo, case.hot).handle(
        DiscardRestorePayload(metadata_id=case.metadata.id)
    )

    assert result.success is True, result.error
    assert len(case.archives()) == 1 and len(_packs(case.root)) == 1
    assert (await case.refreshed()).discarded_at is None

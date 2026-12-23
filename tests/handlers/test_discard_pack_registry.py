"""(fork) 包登记给 115 线程用的部分: 命名、大小与 SHA-1、上传回填; 以及包从 115 取回后 (位置变了) 还能还原."""

from __future__ import annotations

import hashlib
import json
import shutil
from datetime import UTC, datetime
from pathlib import Path
from typing import TYPE_CHECKING

import pytest
from sqlmodel import delete

from amane.config.manager import DiscardConfig
from amane.db.discard import DiscardedArchive, DiscardedMember, DiscardRecord, PackFile
from amane.db.models import DiscardPack, MediaFileStatus, Metadata
from amane.handlers import (
    DiscardDataPackHandler,
    DiscardDataPackPayload,
    DiscardHandler,
    DiscardPayload,
    DiscardRestoreHandler,
    DiscardRestorePayload,
)
from amane.library.pack_io import MEDIA_NAME
from amane.media.discard_data import discard_film_resources
from amane.media.discard_internal import restore_pending_internal
from tests.handlers.test_discard import VIDEO, _make
from tests.handlers.test_discard_internal import FILES, _discard, _film, _restore
from tests.media.test_discard_data import COVER, _put

if TYPE_CHECKING:
    from amane.db.repository import Repository
    from amane.media import ResourceStore
    from tests.handlers.test_discard import _Case

UPLOADED = datetime(2026, 12, 22, 1, 2, 3, tzinfo=UTC)


async def _packs(repo: Repository) -> dict[str, DiscardPack]:
    return {Path(p.path).name: p for p in await repo.list_discard_packs()}


def _files(root: Path) -> list[Path]:
    return [p for p in root.rglob("*") if p.is_file()]


async def _uploaded(repo: Repository, name: str) -> DiscardPack:
    """115 线程上传并核对后回填."""
    pack = (await _packs(repo))[name]
    assert pack.id is not None and pack.sha1 is not None
    assert await repo.record_discard_pack_upload(
        pack.id,
        written_at=pack.written_at,
        sha1=pack.sha1.lower(),
        size=pack.size or 0,
        remote_id="r1",
        remote_path=f"/Amane/x/{name}",
        uploaded_at=UPLOADED,
    )
    return (await _packs(repo))[name]


@pytest.mark.asyncio(loop_scope="function")
async def test_registry_gets_size_and_sha1_when_packs_are_written(
    repo: Repository, resource_store: ResourceStore, tmp_path: Path, fake_rar: str
) -> None:
    case, _, _ = await _film(repo, resource_store, tmp_path, fake_rar, password="pw-1")

    assert (await _discard(case, resource_store).handle(case.payload())).success is True

    packs = await _packs(repo)
    assert {n: p.kind for n, p in packs.items()} == {
        "ABC-123.rar": "video",
        "ABC-123.data": "data",
        "ABC-123.internal": "internal",
    }
    for pack in packs.values():
        data = Path(pack.path).read_bytes()
        assert (pack.size, pack.sha1) == (len(data), hashlib.sha1(data).hexdigest().upper())
        assert (pack.remote_id, pack.remote_path, pack.uploaded_at) == (None, None, None)


@pytest.mark.asyncio(loop_scope="function")
async def test_failed_hash_does_not_stop_the_discard(
    repo: Repository, resource_store: ResourceStore, tmp_path: Path, fake_rar: str, monkeypatch: pytest.MonkeyPatch
) -> None:
    case, _, _ = await _film(repo, resource_store, tmp_path, fake_rar)

    def broken(*_a: object) -> str:
        raise OSError("read error")

    monkeypatch.setattr("amane.library.pack_io.sha1_of", broken)

    result = await _discard(case, resource_store).handle(case.payload())

    assert result.success is True, result.error
    assert all(p.sha1 is None and p.size for p in (await _packs(repo)).values())


@pytest.mark.asyncio(loop_scope="function")
async def test_startup_never_hashes_and_keeps_rows_of_uploaded_packs(
    repo: Repository, resource_store: ResourceStore, tmp_path: Path, fake_rar: str, monkeypatch: pytest.MonkeyPatch
) -> None:
    case, _, _ = await _film(repo, resource_store, tmp_path, fake_rar)
    assert (await _discard(case, resource_store).handle(case.payload())).success is True
    before = await _uploaded(repo, "ABC-123.rar")
    assert (before.remote_id, before.remote_path, before.uploaded_at) == ("r1", "/Amane/x/ABC-123.rar", UPLOADED)

    def never(*_a: object) -> str:
        raise AssertionError("启动时不读大文件")

    monkeypatch.setattr("amane.library.pack_io.sha1_of", never)
    Path(before.path).unlink()  # 上传后本机那份移走了

    await repo.sync_discard_packs()

    assert (await _packs(repo))["ABC-123.rar"].model_dump() == before.model_dump()
    # 登记丢了: 只按弃置记录补行, 不算 SHA-1
    async with repo._write_session() as session:  # pyright: ignore[reportPrivateUsage]
        await session.exec(delete(DiscardPack))
        await session.commit()
    await repo.sync_discard_packs()
    assert {n: p.sha1 for n, p in (await _packs(repo)).items()} == dict.fromkeys(
        ["ABC-123.rar", "ABC-123.data", "ABC-123.internal"]
    )


@pytest.mark.asyncio(loop_scope="function")
async def test_rewriting_a_pack_drops_what_belonged_to_the_old_file(repo: Repository) -> None:
    """同一位置重新写了一个包: 旧文件的上传信息不能算到新文件头上, 迟到的回填也不收."""
    meta = await repo.upsert_metadata(number="GONE-1")
    assert meta.id is not None
    video = DiscardedMember(path="v", size=1)
    record = DiscardRecord(archives=[DiscardedArchive(library_id=1, archive_path="a.rar", video=video)])
    await repo.apply_metadata_discard(meta.id, record, [], packs={"a.rar": PackFile(1, "AA")})
    old = await _uploaded(repo, "a.rar")
    assert old.id is not None
    await repo.clear_metadata_discard(meta.id)

    await repo.apply_metadata_discard(meta.id, record, [], packs={"a.rar": PackFile(2, "BB")})

    [new] = await repo.list_discard_packs()
    assert (new.size, new.sha1, new.remote_id, new.remote_path, new.uploaded_at) == (2, "BB", None, None, None)
    assert not await repo.record_discard_pack_upload(
        old.id, written_at=old.written_at, sha1="AA", size=1, remote_id="r1", remote_path="/x", uploaded_at=UPLOADED
    )
    assert (await repo.list_discard_packs())[0].remote_id is None


async def _add_video(case: _Case, repo: Repository, metadata: Metadata, folder: str, name: str) -> None:
    assert case.library.id is not None
    video = case.library_root / folder / name
    video.parent.mkdir(parents=True, exist_ok=True)
    video.write_bytes(VIDEO)
    await repo.create_media_file(
        case.library.id,
        path=str(video),
        number=metadata.number,
        status=MediaFileStatus.SCRAPED,
        metadata_id=metadata.id,
    )


@pytest.mark.asyncio(loop_scope="function")
async def test_pack_names_start_with_the_number_and_never_collide(
    repo: Repository, resource_store: ResourceStore, tmp_path: Path, fake_rar: str
) -> None:
    """文件名不以番号开头、同一部片两份副本、同番号的另一个版本: 全部放进同一个文件夹也不重名."""
    case = await _make(repo, tmp_path, fake_rar, stems=("[site] abc-123 4K",))
    await _add_video(case, repo, case.metadata, "copy", "[site] abc-123 4K.mp4")  # 同名副本, 在别的文件夹
    sibling = await repo.upsert_metadata(number="ABC-123", variant="2009", title="另一部")
    await _add_video(case, repo, sibling, "old", "ABC-123.mp4")
    for film in (case.metadata, sibling):
        assert film.id is not None
        cover = f"https://img/{film.id}.jpg"
        await repo.upsert_metadata(number=film.number, variant=film.variant, thumb_urls=[cover])
        await _put(resource_store, cover, b"cover")
        result = await _discard(case, resource_store).handle(DiscardPayload(metadata_id=film.id))
        assert result.success is True, result.error

    stems = ["ABC-123-CD1", "ABC-123-CD2", "ABC-123 [2009]"]
    assert sorted(p.name for p in _files(case.root)) == sorted(
        f"{stem}.{kind}" for stem in stems for kind in ("rar", "data", "internal")
    )
    assert {n: p.variant for n, p in (await _packs(repo)).items() if n.endswith(".rar")} == {
        "ABC-123-CD1.rar": "",
        "ABC-123-CD2.rar": "",
        "ABC-123 [2009].rar": "2009",
    }


@pytest.mark.asyncio(loop_scope="function")
async def test_discarding_again_does_not_reuse_the_name_of_an_uploaded_pack(
    repo: Repository, resource_store: ResourceStore, tmp_path: Path, fake_rar: str
) -> None:
    """放到 115 上已有同名文件的文件夹会直接覆盖: 已上传的旧包还在, 再弃置同一部片要换名, 旧登记行原样留着."""
    case, _, _ = await _film(repo, resource_store, tmp_path, fake_rar)
    assert (await _discard(case, resource_store).handle(case.payload())).success is True
    assert (await _restore(case, resource_store)).success is True
    old = await _uploaded(repo, "ABC-123.rar")
    for path in _files(case.root):
        path.unlink()

    again = await _discard(case, resource_store).handle(case.payload())

    assert again.success is True, again.error
    assert [p.name for p in case.archives()] == ["ABC-123-CD1.rar"]
    assert (await _packs(repo))["ABC-123.rar"].model_dump() == old.model_dump()


def _bring_back(case: _Case, tmp_path: Path, *folders: str) -> Path:
    """包传到 115 后本机清了, 等待上传文件夹也换了地方; 之后把取回的包放进新文件夹的 ``folders``. 返回新的根."""
    new_root = tmp_path / "from115"
    new_root.mkdir()
    for folder in folders:
        (new_root / folder).mkdir(parents=True)
        for pack in _files(case.root):
            shutil.copy2(pack, new_root / folder / pack.name)
    for pack in _files(case.root):
        pack.unlink()
    case.hot.discard = DiscardConfig(
        rar_path=case.hot.discard.rar_path, archive_root=str(new_root), recovery_percent=0, keys=case.hot.discard.keys
    )
    return new_root


@pytest.mark.asyncio(loop_scope="function")
async def test_packs_fetched_from_115_restore_from_any_subfolder_of_the_new_root(
    repo: Repository, resource_store: ResourceStore, tmp_path: Path, fake_rar: str
) -> None:
    case, paths, _ = await _film(repo, resource_store, tmp_path, fake_rar, password="pw-1")
    assert (await _discard(case, resource_store).handle(case.payload())).success is True
    _bring_back(case, tmp_path, "Amane/deep")

    back = await _restore(case, resource_store)

    assert back.success is True, back.error
    assert case.videos[0].read_bytes() == VIDEO
    assert all(paths[url].read_bytes() == data for url, data in FILES.items())
    assert {p.state for p in await repo.list_discard_packs()} == {"active"}


@pytest.mark.asyncio(loop_scope="function")
async def test_media_info_goes_along_in_the_video_pack_only(
    repo: Repository, resource_store: ResourceStore, tmp_path: Path, fake_rar: str, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setattr("amane.handlers.discard.media_report", lambda _path, shown: f"{shown}\nHEVC 1920x1080")
    case, _, _ = await _film(repo, resource_store, tmp_path, fake_rar, password="pw-1")
    before = {path.name for path in case.folder.iterdir()}
    assert (await _discard(case, resource_store).handle(case.payload())).success is True

    record = DiscardRecord.model_validate((await case.refreshed()).discard)
    archive = record.archives[0]
    assert MEDIA_NAME not in [Path(member.path).name for member in archive.members]
    packed = json.loads(Path(archive.archive_path).read_text(encoding="utf-8"))["files"]
    assert bytes.fromhex(packed[MEDIA_NAME]).decode() == "ABC-123.mp4\nHEVC 1920x1080\n"
    _bring_back(case, tmp_path, "Amane")
    back = await _restore(case, resource_store)

    assert back.success is True, back.error
    assert case.videos[0].read_bytes() == VIDEO
    assert before <= {path.name for path in case.folder.iterdir()} and not (case.folder / MEDIA_NAME).exists()


def _other_film(pack: Path) -> None:
    """把替身包改成别的片的: 名字与字节数不变, 包里的番号换掉 (包内容在替身里是十六进制)."""
    text = pack.read_text(encoding="utf-8")
    pack.write_text(text.replace("ABC-123", "XYZ-999").replace(b"ABC-123".hex(), b"XYZ-999".hex()), encoding="utf-8")


@pytest.mark.asyncio(loop_scope="function")
async def test_same_named_pack_of_another_film_is_not_used(
    repo: Repository, resource_store: ResourceStore, tmp_path: Path, fake_rar: str
) -> None:
    case, paths, _ = await _film(repo, resource_store, tmp_path, fake_rar)
    assert (await _discard(case, resource_store).handle(case.payload())).success is True
    root = _bring_back(case, tmp_path, "right", "wrong")
    for pack in _files(root / "wrong"):
        _other_film(pack)

    back = await _restore(case, resource_store)

    assert back.success is True, back.error
    assert paths[COVER].read_bytes() == b"cover-bytes"

    # 只剩番号不符的那份: 不用它, 说清缺哪个包
    await repo.set_internal_pack_state("ABC-123", "", "restore_pending")
    for pack in _files(root / "right"):
        pack.unlink()
    with pytest.raises(FileNotFoundError, match=r"ABC-123\.internal"):
        await restore_pending_internal(repo, resource_store, case.hot.discard, await case.refreshed())


@pytest.mark.asyncio(loop_scope="function")
async def test_two_matching_packs_stop_the_restore_and_are_named(
    repo: Repository, resource_store: ResourceStore, tmp_path: Path, fake_rar: str
) -> None:
    case, _, _ = await _film(repo, resource_store, tmp_path, fake_rar)
    assert (await _discard(case, resource_store).handle(case.payload())).success is True
    root = _bring_back(case, tmp_path, "one", "two")

    back = await _restore(case, resource_store)

    assert back.success is False
    assert "ABC-123.rar" in (back.error or "") and str(root / "two") in (back.error or "")
    assert not case.videos[0].exists()
    assert (await case.refreshed()).discarded_at is not None


@pytest.mark.asyncio(loop_scope="function")
async def test_cache_pack_missing_at_undo_can_be_restored_after_it_is_fetched(
    repo: Repository, resource_store: ResourceStore, tmp_path: Path, fake_rar: str
) -> None:
    case, paths, _ = await _film(repo, resource_store, tmp_path, fake_rar)
    assert (await _discard(case, resource_store).handle(case.payload())).success is True
    pack = case.archives()[0].with_suffix(".internal")
    away = tmp_path / "on115.internal"
    shutil.move(pack, away)

    back = await _restore(case, resource_store)

    assert back.success is True, back.error
    assert back.result is not None and any(".internal" in note for note in back.result.notes)
    assert not paths[COVER].exists()
    assert (await _packs(repo))["ABC-123.internal"].state == "restore_pending"
    (case.root / "fetched").mkdir()
    shutil.move(away, case.root / "fetched" / pack.name)

    outcome = await restore_pending_internal(repo, resource_store, case.hot.discard, await case.refreshed())

    assert outcome.files == len(FILES) and paths[COVER].read_bytes() == b"cover-bytes"
    assert (await _packs(repo))["ABC-123.internal"].state == "active"


@pytest.mark.asyncio(loop_scope="function")
async def test_pending_pack_is_active_again_after_it_is_rewritten_or_restored(
    repo: Repository, resource_store: ResourceStore, tmp_path: Path, fake_rar: str
) -> None:
    case, _, _ = await _film(repo, resource_store, tmp_path, fake_rar, password="pw-1")
    assert (await _discard(case, resource_store).handle(case.payload())).success is True
    case.archives()[0].with_suffix(".internal").unlink()
    assert (await _restore(case, resource_store)).success is True
    assert (await _packs(repo))["ABC-123.internal"].state == "restore_pending"
    for path in _files(case.root):
        path.unlink()
    await repo.retire_discard_packs([p.id for p in await repo.list_discard_packs() if p.id is not None])
    for url, data in FILES.items():
        await _put(resource_store, url, data)

    # 用户确认旧包都删了 (退役), 名字才能再用: 同路径同钥匙重写
    assert (await _discard(case, resource_store).handle(case.payload())).success is True

    rewritten = (await _packs(repo))["ABC-123.internal"]
    assert (rewritten.state, rewritten.retired_at) == ("active", None)
    await repo.set_internal_pack_state("ABC-123", "", "restore_pending")
    assert (await _restore(case, resource_store)).success is True  # 还原成功
    assert (await _packs(repo))["ABC-123.internal"].state == "active"


@pytest.mark.asyncio(loop_scope="function")
async def test_clearing_the_state_marks_a_missing_cache_pack_and_retired_ones_are_left_out(
    repo: Repository, resource_store: ResourceStore, tmp_path: Path, fake_rar: str
) -> None:
    case, _, _ = await _film(repo, resource_store, tmp_path, fake_rar)
    assert (await _discard(case, resource_store).handle(case.payload())).success is True
    for path in _files(case.root):
        path.unlink()
    assert case.metadata.id is not None
    handler = DiscardRestoreHandler(case.repo, case.hot, resource_store=resource_store)

    cleared = await handler.handle(DiscardRestorePayload(metadata_id=case.metadata.id, clear_only=True))

    assert cleared.success is True, cleared.error
    pack = (await _packs(repo))["ABC-123.internal"]
    assert pack.state == "restore_pending" and pack.id is not None
    await repo.retire_discard_packs([pack.id])  # 用户确认 115 上也删了: 没得补了
    with pytest.raises(LookupError):
        await restore_pending_internal(repo, resource_store, case.hot.discard, await case.refreshed())


@pytest.mark.asyncio(loop_scope="function")
async def test_clear_only_is_refused_while_the_video_pack_sits_elsewhere_in_the_root(
    repo: Repository, tmp_path: Path, fake_rar: str
) -> None:
    case = await _make(repo, tmp_path, fake_rar)
    assert (await DiscardHandler(case.repo, case.hot).handle(case.payload())).success is True
    [archive] = case.archives()
    (case.root / "fetched").mkdir()
    shutil.move(archive, case.root / "fetched" / archive.name)
    assert case.metadata.id is not None

    cleared = await case.restore().handle(DiscardRestorePayload(metadata_id=case.metadata.id, clear_only=True))

    assert cleared.success is False and "fetched" in (cleared.error or "")
    assert (await case.refreshed()).discarded_at is not None


@pytest.mark.asyncio(loop_scope="function")
async def test_upload_is_recorded_only_for_the_very_file_registered(repo: Repository) -> None:
    """回填要带实际上传的那个文件的 SHA-1: 和登记的不一样、登记里没有 (旧包), 或这一行不是现在的包, 都不收."""
    meta = await repo.upsert_metadata(number="GONE-1")
    assert meta.id is not None
    paths = ["ok.rar", "nosum.rar", "replaced.rar", "nosize.rar"]
    archives = [
        DiscardedArchive(library_id=1, archive_path=p, video=DiscardedMember(path="v", size=1), key_id="k1")
        for p in paths
    ]
    files = {
        "ok.rar": PackFile(1, "AA"),
        "nosum.rar": PackFile(1, None),
        "replaced.rar": PackFile(1, "AA"),
    }  # nosize.rar: 启动时补登记的, 两样都没有
    await repo.apply_metadata_discard(meta.id, DiscardRecord(archives=archives), [], packs=files)
    archives[2].key_id = "k2"  # 换钥匙重写过: 旧行标 replaced
    await repo.set_discard_record(meta.id, DiscardRecord(archives=archives), {"replaced.rar": PackFile(1, "BB")})
    await repo.reserve_discard_packs("GONE-1", "", [("video", "writing.rar", "k1")])

    async def record(path: str, state: str, sha1: str, size: int = 1) -> bool:
        [row] = [p for p in await repo.list_discard_packs() if (p.path, p.state) == (path, state)]
        assert row.id is not None
        return await repo.record_discard_pack_upload(
            row.id,
            written_at=row.written_at,
            sha1=sha1,
            size=size,
            remote_id="r",
            remote_path="/x",
            uploaded_at=UPLOADED,
        )

    assert not await record("ok.rar", "active", "BB")
    assert not await record("nosum.rar", "active", "AA", size=2)  # 旧包没有 SHA-1: 比字节数
    assert not await record("replaced.rar", "replaced", "AA")
    assert not await record("writing.rar", "writing", "AA")
    assert {p.remote_id for p in await repo.list_discard_packs()} == {None}
    assert await record("ok.rar", "active", "aa")
    assert await record("nosum.rar", "active", "AA")
    assert await record("nosize.rar", "active", "AA", size=9)
    old = {p.path: p.sha1 for p in await repo.list_discard_packs() if p.state == "active"}
    assert old["nosum.rar"] is None and old["nosize.rar"] is None  # 不补 SHA-1: 旧包里没有 SHA1SUMS, 补了会挡住还原


@pytest.mark.asyncio(loop_scope="function")
async def test_name_of_a_pack_no_longer_on_this_machine_is_not_reused(
    repo: Repository, resource_store: ResourceStore, tmp_path: Path, fake_rar: str
) -> None:
    """没有回填上传信息、但本机文件已经不在: 可能传走了, 名字也避开; 用户退役之后才能再用."""
    case, _, _ = await _film(repo, resource_store, tmp_path, fake_rar)
    assert (await _discard(case, resource_store).handle(case.payload())).success is True
    assert (await _restore(case, resource_store)).success is True
    for path in _files(case.root):
        path.unlink()

    assert (await _discard(case, resource_store).handle(case.payload())).success is True

    assert sorted(p.name for p in case.archives()) == ["ABC-123-CD1.rar"]
    assert set(await _packs(repo)) >= {"ABC-123.rar", "ABC-123-CD1.rar"}


async def _half_cached(
    repo: Repository, store: ResourceStore, tmp_path: Path, rar: str
) -> tuple[_Case, Path, list[DiscardPack]]:
    """弃置后的 rar 留在本机, 缓存包与数据包传走了, 本机中转里又剩一个文件. 返回 (现场, 剩下的文件, 登记)."""
    case, _, _ = await _film(repo, store, tmp_path, rar)
    assert (await _discard(case, store).handle(case.payload())).success is True
    for name in ("ABC-123.internal", "ABC-123.data"):
        Path((await _uploaded(repo, name)).path).unlink()
    await _put(store, COVER, b"cover-bytes")
    await discard_film_resources(repo, store, await case.refreshed())
    [left] = _files(store.data_dir / "discarded")
    return case, left, await repo.list_discard_packs()


@pytest.mark.asyncio(loop_scope="function")
async def test_backfill_never_replaces_packs_that_were_moved_away(
    repo: Repository, resource_store: ResourceStore, tmp_path: Path, fake_rar: str
) -> None:
    """完整的包传走后本机还剩一两个缓存文件: 补写不能在原路径写一个残包 (再上传会盖掉 115 上完整的那个)."""
    case, left, before = await _half_cached(repo, resource_store, tmp_path, fake_rar)

    run = await DiscardDataPackHandler(case.repo, case.hot, resource_store=resource_store).handle(
        DiscardDataPackPayload()
    )

    assert run.success is True and run.result is not None
    assert (run.result.written, run.result.internal_written, run.result.failed) == (0, 0, 0)
    notes = [item.reason for item in run.result.items]
    assert any(".internal" in note for note in notes) and any(".data" in note for note in notes)
    assert [p.model_dump() for p in await repo.list_discard_packs()] == [p.model_dump() for p in before]
    assert [p.name for p in _files(case.root)] == ["ABC-123.rar"]
    assert left.read_bytes() == b"cover-bytes"


@pytest.mark.asyncio(loop_scope="function")
async def test_another_films_pack_at_the_registered_place_is_not_restored(
    repo: Repository, resource_store: ResourceStore, tmp_path: Path, fake_rar: str
) -> None:
    case, paths, _ = await _film(repo, resource_store, tmp_path, fake_rar)
    assert (await _discard(case, resource_store).handle(case.payload())).success is True
    pack = case.archives()[0].with_suffix(".internal")
    (case.root / "fetched").mkdir()
    shutil.copy2(pack, case.root / "fetched" / pack.name)
    _other_film(pack)  # 取回时放错了: 登记位置上是同名的别的片
    good = case.root / "fetched" / pack.name
    away = tmp_path / "away.internal"
    shutil.move(good, away)

    back = await _restore(case, resource_store)

    assert back.success is True, back.error
    assert back.result is not None and any("不是这部片" in note for note in back.result.notes)
    assert not paths[COVER].exists() and (await _packs(repo))["ABC-123.internal"].state == "restore_pending"
    shutil.move(away, good)
    await restore_pending_internal(repo, resource_store, case.hot.discard, await case.refreshed())
    assert paths[COVER].read_bytes() == b"cover-bytes"


@pytest.mark.parametrize("kind", ["rar", "internal"])
@pytest.mark.asyncio(loop_scope="function")
async def test_a_new_pack_that_lost_its_sums_file_is_refused(
    repo: Repository, resource_store: ResourceStore, tmp_path: Path, fake_rar: str, kind: str
) -> None:
    """登记里有 SHA-1 的都是带清单的新包: 清单不见了不能当旧包放行."""
    case, _, _ = await _film(repo, resource_store, tmp_path, fake_rar)
    assert (await _discard(case, resource_store).handle(case.payload())).success is True
    pack = case.archives()[0].with_suffix(f".{kind}")
    data = json.loads(pack.read_text(encoding="utf-8"))
    del data["files"]["SHA1SUMS"]
    pack.write_text(json.dumps(data), encoding="utf-8")

    back = await _restore(case, resource_store)

    assert back.success is False and "SHA1SUMS" in (back.error or "")
    assert not case.videos[0].exists() and (await case.refreshed()).discarded_at is not None

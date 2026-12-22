"""(fork) 弃置后本机缓存打成 ``.internal``: 校验后才删本机、撤销能还原、三种密码组合、钥匙轮换、密码不进日志与包内 json."""

from __future__ import annotations

import json
import tempfile
from pathlib import Path
from typing import TYPE_CHECKING, Any

import pytest

from amane.config import ColdSettings, ConfigManager
from amane.config.manager import DiscardConfig
from amane.db.discard import DiscardRecord
from amane.handlers import DiscardHandler, DiscardRestoreHandler, DiscardRestorePayload
from amane.library.discard_pack import write_pack
from amane.library.rar import RarError
from amane.media.discard_data import discard_film_resources
from amane.media.discard_internal import PreparedRestore, apply_restore, pack_internal, restore_pending_internal
from amane.media.resource_store import DISCARDED_DIRNAME
from tests.handlers.discard_packs import read_pack
from tests.handlers.test_discard import _make
from tests.media.test_discard_data import COVER, POSTER, TRAILER, _put

if TYPE_CHECKING:
    from amane.db.models import Metadata
    from amane.db.repository import Repository
    from amane.media import ResourceStore
    from tests.handlers.test_discard import _Case

FILES = {COVER: b"cover-bytes", POSTER: b"poster-bytes", TRAILER: b"trailer-bytes"}


async def _film(
    repo: Repository, store: ResourceStore, tmp_path: Path, rar: str, **passwords: str
) -> tuple[_Case, dict[str, Path], ConfigManager]:
    case = await _make(repo, tmp_path, rar)
    manager = ConfigManager(cold=ColdSettings(data_dir=tmp_path / "cfg"), hot=case.hot)
    manager.update({"discard": {"rar_path": rar, "archive_root": str(case.root), "recovery_percent": 0, **passwords}})
    case.hot = manager.hot
    await repo.upsert_metadata(number="ABC-123", thumb_urls=[COVER], poster_urls=[POSTER], trailer_urls=[TRAILER])
    paths = {url: await _put(store, url, data) for url, data in FILES.items()}
    return case, paths, manager


def _discard(case: _Case, store: ResourceStore) -> DiscardHandler:
    return DiscardHandler(case.repo, case.hot, resource_store=store)


async def _restore(case: _Case, store: ResourceStore):
    assert case.metadata.id is not None
    handler = DiscardRestoreHandler(case.repo, case.hot, resource_store=store)
    return await handler.handle(DiscardRestorePayload(metadata_id=case.metadata.id))


@pytest.mark.asyncio(loop_scope="function")
async def test_cache_leaves_the_machine_after_verified_pack_and_restore_brings_it_back(
    repo: Repository, resource_store: ResourceStore, tmp_path: Path, fake_rar: str
) -> None:
    case, paths, _ = await _film(repo, resource_store, tmp_path, fake_rar)

    result = await _discard(case, resource_store).handle(case.payload())

    assert result.success is True, result.error
    [archive] = case.archives()
    pack = archive.with_suffix(".internal")
    assert pack.is_file()
    assert not any(p.exists() for p in paths.values())
    assert not [p for p in resource_store.data_dir.joinpath(DISCARDED_DIRNAME).rglob("*") if p.is_file()]
    assert await resource_store.get_by_url(COVER) is None
    record = DiscardRecord.model_validate((await case.refreshed()).discard)
    assert record.archives[0].internal_path == str(pack) and record.archives[0].internal_password_id is None
    members = read_pack(pack, fake_rar)
    manifest = json.loads(members["manifest.json"])
    assert manifest["format_version"] == 1 and manifest["number"] == "ABC-123"
    assert sorted(r["url"] for r in manifest["resources"]) == sorted(FILES)
    meta = await case.refreshed()
    assert meta.thumb_urls == [COVER] and meta.poster_urls == [POSTER]  # 本机留着和「没下载」一样的那份记录

    back = await _restore(case, resource_store)

    assert back.success is True, back.error
    for url, data in FILES.items():
        assert paths[url].read_bytes() == data
        row = await resource_store.get_by_url(url)
        assert row is not None and resource_store.full_path(row) == paths[url]
    assert pack.is_file()  # 115 上的包不动


@pytest.mark.parametrize("mode", ["list_wrong_size", "test_fails", "pack_fails"])
@pytest.mark.asyncio(loop_scope="function")
async def test_nothing_is_deleted_when_the_pack_does_not_verify(
    repo: Repository,
    resource_store: ResourceStore,
    tmp_path: Path,
    fake_rar: str,
    monkeypatch: pytest.MonkeyPatch,
    mode: str,
) -> None:
    case, _, _ = await _film(repo, resource_store, tmp_path, fake_rar)
    monkeypatch.setenv("FAKE_RAR_MODE", mode)
    monkeypatch.setenv("FAKE_RAR_MATCH", ".internal")

    result = await _discard(case, resource_store).handle(case.payload())

    assert result.success is True, result.error
    assert not list(case.root.rglob("*.internal*"))
    kept = [p for p in resource_store.data_dir.joinpath(DISCARDED_DIRNAME).rglob("*") if p.is_file()]
    assert sorted(p.read_bytes() for p in kept) == sorted(FILES.values())
    assert result.result is not None and any(".internal" in note for note in result.result.notes)


@pytest.mark.parametrize(
    ("passwords", "video", "data", "internal"),
    [
        ({}, "", "", ""),
        ({"password": "pw-default"}, "pw-default", "pw-default", "pw-default"),
        (
            {"password": "pw-default", "video_password": "pw-v", "data_password": "pw-d", "internal_password": "pw-i"},
            "pw-v",
            "pw-d",
            "pw-i",
        ),
    ],
    ids=["none", "default", "separate"],
)
@pytest.mark.asyncio(loop_scope="function")
async def test_password_combinations_are_recorded_and_stay_out_of_logs_and_json(
    repo: Repository,
    resource_store: ResourceStore,
    tmp_path: Path,
    fake_rar: str,
    caplog: pytest.LogCaptureFixture,
    passwords: dict[str, str],
    video: str,
    data: str,
    internal: str,
) -> None:
    case, _, manager = await _film(repo, resource_store, tmp_path, fake_rar, **passwords)
    caplog.set_level("DEBUG")

    result = await _discard(case, resource_store).handle(case.payload())

    assert result.success is True, result.error
    [archive] = case.archives()
    entry = DiscardRecord.model_validate((await case.refreshed()).discard).archives[0]
    keys = manager.hot.discard
    for word, fingerprint, key_id in (
        (video, entry.password_id, entry.key_id),
        (data, entry.data_password_id, entry.data_key_id),
        (internal, entry.internal_password_id, entry.internal_key_id),
    ):
        assert (fingerprint is None) == (not word) and key_id == keys.key_id_for(word)
    assert read_pack(archive.with_suffix(".data"), fake_rar, data)
    packed = read_pack(archive.with_suffix(".internal"), fake_rar, internal)
    text = packed["manifest.json"] + read_pack(archive.with_suffix(".data"), fake_rar, data)["metadata.json"]
    everything = caplog.text + text.decode("utf-8") + str(result.result)
    for word in passwords.values():
        assert word not in everything


@pytest.mark.asyncio(loop_scope="function")
async def test_old_packs_open_with_the_old_key_after_rotation(
    repo: Repository, resource_store: ResourceStore, tmp_path: Path, fake_rar: str
) -> None:
    case, paths, manager = await _film(repo, resource_store, tmp_path, fake_rar, password="pw-old")
    assert (await _discard(case, resource_store).handle(case.payload())).success is True
    manager.update({"discard": {"password": "pw-new"}})
    case.hot = manager.hot

    back = await _restore(case, resource_store)

    assert back.success is True, back.error
    assert paths[COVER].read_bytes() == b"cover-bytes"


@pytest.mark.asyncio(loop_scope="function")
async def test_unknown_key_stops_before_touching_anything(
    repo: Repository, resource_store: ResourceStore, tmp_path: Path, fake_rar: str
) -> None:
    case, paths, _ = await _film(repo, resource_store, tmp_path, fake_rar, internal_password="pw-i")
    assert (await _discard(case, resource_store).handle(case.payload())).success is True
    case.hot.discard = DiscardConfig(rar_path=fake_rar, archive_root=str(case.root), recovery_percent=0)

    back = await _restore(case, resource_store)

    assert back.success is False and "pw-i" not in (back.error or "")
    assert not case.videos[0].exists() and not paths[COVER].exists()
    assert (await case.refreshed()).discarded_at is not None


async def _two_versions(case: _Case, store: ResourceStore) -> Metadata:
    """弃置一次 (不打缓存包), 记录里补第二个版本的 rar, 缓存文件挪进中转: 多版本补打包的起点."""
    assert (await DiscardHandler(case.repo, case.hot).handle(case.payload())).success is True
    film = await case.refreshed()
    record = DiscardRecord.model_validate(film.discard)
    second = record.archives[0].model_copy(deep=True)
    second.archive_path = str(Path(second.archive_path).with_name("ABC-123-cd2.rar"))
    record.archives.append(second)
    assert film.id is not None
    await case.repo.set_discard_record(film.id, record)
    await discard_film_resources(case.repo, store, film)
    return await case.refreshed()


async def _pack(case: _Case, store: ResourceStore) -> None:
    film = await case.refreshed()
    await pack_internal(case.repo, store, case.hot.discard, film, DiscardRecord.model_validate(film.discard))


@pytest.mark.asyncio(loop_scope="function")
async def test_failed_second_pack_leaves_no_orphan_and_retry_succeeds(
    repo: Repository, resource_store: ResourceStore, tmp_path: Path, fake_rar: str, monkeypatch: pytest.MonkeyPatch
) -> None:
    case, _, _ = await _film(repo, resource_store, tmp_path, fake_rar)
    await _two_versions(case, resource_store)
    calls = 0

    def second_fails(*args: Any, **kwargs: Any) -> None:
        nonlocal calls
        calls += 1
        if calls == 2:
            raise OSError("disk full")
        write_pack(*args, **kwargs)

    with monkeypatch.context() as patch:
        patch.setattr("amane.media.discard_internal.write_pack", second_fails)
        with pytest.raises(OSError, match="disk full"):
            await _pack(case, resource_store)

    assert not list(case.root.rglob("*.internal"))
    await _pack(case, resource_store)
    assert len(list(case.root.rglob("*.internal"))) == 2


@pytest.mark.asyncio(loop_scope="function")
async def test_unrecorded_pack_left_by_a_crash_is_adopted_only_if_it_matches(
    repo: Repository, resource_store: ResourceStore, tmp_path: Path, fake_rar: str
) -> None:
    case, _, _ = await _film(repo, resource_store, tmp_path, fake_rar)
    film = await _two_versions(case, resource_store)
    before = DiscardRecord.model_validate(film.discard)
    pack = Path(before.archives[0].archive_path).with_suffix(".internal")
    pack.parent.mkdir(parents=True, exist_ok=True)
    pack.write_bytes(b"something else")
    with pytest.raises(RarError):
        await _pack(case, resource_store)
    assert pack.read_bytes() == b"something else"
    pack.unlink()
    await _pack(case, resource_store)  # 写出两个包
    assert film.id is not None
    await case.repo.set_discard_record(film.id, before)  # 模拟: 包写好了、记录没落库
    for url, data in FILES.items():
        await _put(resource_store, url, data)
    await discard_film_resources(case.repo, resource_store, await case.refreshed())

    await _pack(case, resource_store)

    record = DiscardRecord.model_validate((await case.refreshed()).discard)
    assert [a.internal_path for a in record.archives] == [
        str(Path(a.archive_path).with_suffix(".internal")) for a in record.archives
    ]


@pytest.mark.parametrize(
    "crafted",
    [
        {"file_path": "../../outside/secret.txt"},
        {"file_path": "C:/outside/secret.txt"},
        {"file_path": "discarded/resources/ab/x.jpg"},
        {"file_path": "ab/other.jpg"},  # 和清单里那个文件的位置对不上
        {"meta": {"sr": {"file": {"path": "../../outside/secret.txt"}}}},
    ],
    ids=["dotdot", "drive", "transit", "mismatch", "sr"],
)
@pytest.mark.asyncio(loop_scope="function")
async def test_crafted_manifest_entries_are_skipped_whole(
    resource_store: ResourceStore, tmp_path: Path, crafted: dict[str, Any]
) -> None:
    temp = tempfile.TemporaryDirectory(dir=tmp_path)
    (Path(temp.name) / "f0001.jpg").write_bytes(b"x")
    row: dict[str, Any] = {
        "url": COVER,
        "file_path": "ab/cover.jpg",
        "content_hash": None,
        "size": 1,
        "mime_type": "image/jpeg",
        "meta": {},
        "id": 999,
        "files": [{"member": "f0001.jpg", "tree": "resources", "rel": "ab/cover.jpg", "size": 1}],
        **crafted,
    }

    outcome = await apply_restore(resource_store, PreparedRestore(temp, [row]))

    assert (outcome.rows, outcome.files, outcome.conflicts) == (0, 0, 1)
    assert await resource_store.get_by_url(COVER) is None
    assert not (resource_store.tree_root("resources") or tmp_path).joinpath("ab/cover.jpg").exists()
    temp.cleanup()


@pytest.mark.asyncio(loop_scope="function")
async def test_adopted_row_keeps_only_the_known_fields(resource_store: ResourceStore) -> None:
    values = {"url": COVER, "file_path": "ab/c.jpg", "size": 1, "mime_type": "image/jpeg", "meta": {}, "id": 999}

    assert await resource_store.adopt_row(values)

    row = await resource_store.get_by_url(COVER)
    assert row is not None and row.id != 999
    assert not await resource_store.adopt_row({**values, "url": POSTER, "file_path": "../../x"})


@pytest.mark.asyncio(loop_scope="function")
async def test_key_is_reserved_while_packing_and_released_on_failure(
    repo: Repository, resource_store: ResourceStore, tmp_path: Path, fake_rar: str, monkeypatch: pytest.MonkeyPatch
) -> None:
    case, _, manager = await _film(repo, resource_store, tmp_path, fake_rar, password="pw-1")
    seen: list[tuple[str, str | None]] = []

    async def failing(*_a: object, **_k: object) -> None:
        seen.extend((p.state, p.key_id) for p in await repo.list_discard_packs())
        raise OSError("disk full")

    monkeypatch.setattr("amane.handlers.discard.write_data", failing)

    result = await _discard(case, resource_store).handle(case.payload())

    assert result.success is False
    assert seen == [("writing", manager.hot.discard.key_id_for("pw-1"))] * 3
    assert await repo.list_discard_packs() == []


@pytest.mark.asyncio(loop_scope="function")
async def test_failed_cache_restore_keeps_the_pack_pending_and_can_be_redone(
    repo: Repository, resource_store: ResourceStore, tmp_path: Path, fake_rar: str, monkeypatch: pytest.MonkeyPatch
) -> None:
    case, paths, _ = await _film(repo, resource_store, tmp_path, fake_rar)
    assert (await _discard(case, resource_store).handle(case.payload())).success is True

    async def broken(*_a: object, **_k: object) -> None:
        raise OSError("disk full")

    with monkeypatch.context() as patch:
        patch.setattr("amane.handlers.discard.apply_restore", broken)
        back = await _restore(case, resource_store)

    assert back.success is True, back.error
    film = await case.refreshed()
    assert film.discarded_at is None and not paths[COVER].exists()
    [pending] = [p for p in await repo.list_discard_packs() if p.state == "restore_pending"]
    assert pending.kind == "internal"

    outcome = await restore_pending_internal(repo, resource_store, case.hot.discard, film)

    assert outcome.files == len(FILES) and paths[COVER].read_bytes() == b"cover-bytes"
    assert not [p for p in await repo.list_discard_packs() if p.state == "restore_pending"]


@pytest.mark.asyncio(loop_scope="function")
async def test_clearing_the_state_only_notes_a_missing_cache_key(
    repo: Repository, resource_store: ResourceStore, tmp_path: Path, fake_rar: str
) -> None:
    case, _, _ = await _film(repo, resource_store, tmp_path, fake_rar, internal_password="pw-i")
    assert (await _discard(case, resource_store).handle(case.payload())).success is True
    for archive in case.archives():
        archive.unlink()  # 视频包没了: 只能清状态
    case.hot.discard = DiscardConfig(rar_path=fake_rar, archive_root=str(case.root), recovery_percent=0)
    assert case.metadata.id is not None
    handler = DiscardRestoreHandler(case.repo, case.hot, resource_store=resource_store)

    result = await handler.handle(DiscardRestorePayload(metadata_id=case.metadata.id, clear_only=True))

    assert result.success is True, result.error
    assert result.result is not None and any(".internal" in note for note in result.result.notes)
    assert (await case.refreshed()).discarded_at is None
    assert [p.kind for p in await repo.list_discard_packs() if p.state == "restore_pending"] == ["internal"]

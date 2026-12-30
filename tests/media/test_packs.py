"""(fork) 与弃置任务无关的打包入口: 选钥匙、占住登记、打包加密、核对、登记; 失败整批撤掉. 弃置流程用的也是它."""

from __future__ import annotations

import asyncio
import hashlib
import json
import shutil
import subprocess
import sys
from pathlib import Path
from typing import TYPE_CHECKING

import pytest

from amane.config import DiscardConfig
from amane.config.manager import DiscardKey, DiscardPackKind
from amane.library.discard_pack import pack_stems
from amane.library.pack_io import SUMS_NAME
from amane.library.rar import RarError
from amane.media.packs import PackJob, check_pack, pack_files, unpack, withdraw_packs

if TYPE_CHECKING:
    from amane.db.models import DiscardPack
    from amane.db.repository import Repository

REAL_RAR = shutil.which("rar") or (
    r"C:\Program Files\WinRAR\Rar.exe" if Path(r"C:\Program Files\WinRAR\Rar.exe").is_file() else None
)
needs_rar = pytest.mark.skipif(
    REAL_RAR is None, reason="没有 rar: CI 不装 rar (收费软件); 在装了 WinRAR 7.12+ 的本机跑"
)
SECRET_NAME = "OLD-007 only inside.mp4"


def _config(rar: str, *, video: str = "") -> DiscardConfig:
    keys = [DiscardKey(id="key-main", password="FAKE-main")]
    if video:
        keys.append(DiscardKey(id="key-video", password=video))
    return DiscardConfig(rar_path=rar, password="FAKE-main", video_password=video, keys=keys, recovery_percent=3)


def _job(tmp_path: Path, name: str = "OLD-007", kind: DiscardPackKind = DiscardPackKind.ARCHIVE) -> PackJob:
    source = tmp_path / "downloaded" / SECRET_NAME
    source.parent.mkdir(exist_ok=True)
    source.write_bytes(b"old video " * 500)
    out = tmp_path / "ready"
    out.mkdir(exist_ok=True)
    members = ((source.name, source), ("读我.txt", "说明".encode()))
    return PackJob(kind=kind, path=out / f"{name}.rar", members=members, number="OLD-007", root=out)


async def _rows(repo: Repository) -> list[DiscardPack]:
    return await repo.list_discard_packs()


@pytest.mark.asyncio(loop_scope="function")
async def test_an_archive_of_a_film_not_in_the_library_is_packed_and_registered(
    repo: Repository, tmp_path: Path, fake_rar: str
) -> None:
    """网盘原档不是弃置片: 用默认密码那把钥匙, 登记种类 archive, 之后按登记就能测包、解包."""
    config = _config(fake_rar, video="FAKE-video")
    job = _job(tmp_path, name=pack_stems("OLD-007", "", [None])[0])

    [packed] = await pack_files(repo, config, [job])

    data = job.path.read_bytes()
    [row] = await _rows(repo)
    assert (row.kind, row.state, row.number, row.path) == ("archive", "active", "OLD-007", str(job.path))
    assert (row.key_id, row.size, row.sha1) == ("key-main", len(data), hashlib.sha1(data).hexdigest().upper())
    assert row.password_id == packed.password_id is not None
    names = [e.name for e in await check_pack(config, job.path, key_id=row.key_id, password_id=row.password_id)]
    assert sorted(names) == sorted([SECRET_NAME, "读我.txt"])
    out = tmp_path / "out"
    out.mkdir()
    files = await unpack(config, job.path, out, key_id=row.key_id, password_id=None, require_sums=row.sha1 is not None)
    assert sorted(p.name for p in files) == sorted([SECRET_NAME, "读我.txt"])
    with pytest.raises(RarError, match="密码已不在设置里"):
        await check_pack(DiscardConfig(rar_path=fake_rar), job.path, key_id=row.key_id, password_id=row.password_id)


@pytest.mark.asyncio(loop_scope="function")
async def test_key_is_held_while_packing_and_a_failed_batch_leaves_nothing(
    repo: Repository, tmp_path: Path, fake_rar: str, monkeypatch: pytest.MonkeyPatch
) -> None:
    jobs = [_job(tmp_path, "one"), _job(tmp_path, "two")]
    monkeypatch.setenv("FAKE_RAR_MODE", "test_fails")
    monkeypatch.setenv("FAKE_RAR_MATCH", "two")
    seen: list[tuple[str, str | None]] = []

    async def on_start(_index: int, _job: PackJob) -> None:
        seen.extend((row.state, row.key_id) for row in await _rows(repo))

    with pytest.raises(RarError):
        await pack_files(repo, _config(fake_rar), jobs, on_start=on_start)

    assert set(seen) == {("writing", "key-main")}
    assert await _rows(repo) == [] and list((tmp_path / "ready").iterdir()) == []


@pytest.mark.asyncio(loop_scope="function")
async def test_cancel_waits_for_rar_and_cleans_up(
    repo: Repository, tmp_path: Path, fake_rar: str, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setenv("FAKE_RAR_MODE", "slow")
    started = asyncio.Event()

    async def on_start(_index: int, _job: PackJob) -> None:
        started.set()

    task = asyncio.ensure_future(pack_files(repo, _config(fake_rar), [_job(tmp_path)], on_start=on_start))
    await started.wait()
    await asyncio.sleep(0.5)
    task.cancel()
    with pytest.raises(asyncio.CancelledError):
        await task

    assert await _rows(repo) == [] and list((tmp_path / "ready").iterdir()) == []


@pytest.mark.asyncio(loop_scope="function")
async def test_unregistered_packs_can_be_withdrawn(repo: Repository, tmp_path: Path, fake_rar: str) -> None:
    packed = await pack_files(repo, _config(fake_rar), [_job(tmp_path)], register=False)
    assert [row.state for row in await _rows(repo)] == ["writing"]

    await withdraw_packs(repo, packed)

    assert await _rows(repo) == [] and not packed[0].path.exists()


@pytest.mark.asyncio(loop_scope="function")
async def test_a_failed_registration_withdraws_the_pack(
    repo: Repository, tmp_path: Path, fake_rar: str, monkeypatch: pytest.MonkeyPatch
) -> None:
    async def broken(*_a: object) -> None:
        raise RuntimeError("db is locked")

    monkeypatch.setattr(repo, "activate_discard_packs", broken)

    with pytest.raises(RuntimeError):
        await pack_files(repo, _config(fake_rar), [_job(tmp_path)])

    assert await _rows(repo) == [] and list((tmp_path / "ready").iterdir()) == []


def _rar(*args: str) -> subprocess.CompletedProcess[bytes]:
    assert REAL_RAR is not None
    flags = 0x08000000 if sys.platform == "win32" else 0
    return subprocess.run([REAL_RAR, *args], capture_output=True, check=False, creationflags=flags)


@needs_rar
@pytest.mark.parametrize("kind", list(DiscardPackKind))
@pytest.mark.asyncio(loop_scope="function")
async def test_real_rar_hides_file_names_without_the_password(
    repo: Repository, tmp_path: Path, kind: DiscardPackKind
) -> None:
    """有密码的包连文件名一起加密: 没有密码列不出名字, 包的原始字节里也找不到; 有密码才列得出, 且带着 SHA1SUMS."""
    assert REAL_RAR is not None
    config = _config(REAL_RAR)
    job = _job(tmp_path, kind=kind)

    [packed] = await pack_files(repo, config, [job])

    for command in ("lb", "lt"):
        for password in ("-p-", "-pFAKE-wrong"):
            refused = _rar(command, password, "--", str(job.path))
            assert refused.returncode != 0
            assert b"only inside" not in refused.stdout + refused.stderr and b"SHA1SUMS" not in refused.stdout
    raw = job.path.read_bytes()
    assert b"only inside" not in raw and SUMS_NAME.encode() not in raw and b"old video" not in raw
    listed = _rar("lb", "-pFAKE-main", "--", str(job.path))
    assert SECRET_NAME.encode() in listed.stdout and SUMS_NAME.encode() in listed.stdout
    out = tmp_path / "out"
    out.mkdir()
    files = await unpack(config, job.path, out, key_id=packed.key_id, password_id=packed.password_id, require_sums=True)
    assert (out / SECRET_NAME).read_bytes() == b"old video " * 500 and len(files) == 2


@needs_rar
@pytest.mark.asyncio(loop_scope="function")
async def test_real_rar_keeps_japanese_names_with_wide_spaces(repo: Repository, tmp_path: Path) -> None:
    assert REAL_RAR is not None
    names = ["ABC-123\u3000日本語.mp4", "\u3000前置.srt", "ABC-123\u00a0が.srt", "ABC-123 か\u3099.txt"]
    for name in names:
        (tmp_path / name).write_bytes(name.encode())
    job = PackJob(
        kind=DiscardPackKind.VIDEO,
        path=tmp_path / "ABC-123.rar",
        members=tuple((name, tmp_path / name) for name in names),
        number="ABC-123",
    )
    config = _config(REAL_RAR)

    [packed] = await pack_files(repo, config, [job])

    out = tmp_path / "out"
    out.mkdir()
    await unpack(config, job.path, out, key_id=packed.key_id, password_id=packed.password_id, require_sums=True)
    assert all((out / name).read_bytes() == name.encode() for name in names)


@pytest.mark.asyncio(loop_scope="function")
async def test_unpacking_a_foreign_pack_with_folders(repo: Repository, tmp_path: Path, fake_rar: str) -> None:
    """别人打的旧包可以带子文件夹 (没有清单, 照旧解); 清单写的与解出来的路径不一致时报 ``RarError``."""
    old = tmp_path / "old.rar"
    files = {"sub/a.mp4": b"a".hex()}
    old.write_text(json.dumps({"password": None, "files": files}), encoding="utf-8")
    config = DiscardConfig(rar_path=fake_rar)
    out = tmp_path / "out"
    out.mkdir()
    await unpack(config, old, out, key_id=None, password_id=None, require_sums=False)
    assert (out / "sub" / "a.mp4").read_bytes() == b"a"

    sums = f"{'A' * 40} 1 sub\n".encode().hex()
    old.write_text(json.dumps({"password": None, "files": {**files, SUMS_NAME: sums}}), encoding="utf-8")
    (tmp_path / "out2").mkdir()
    with pytest.raises(RarError, match=r"sub/a\.mp4"):
        await unpack(config, old, tmp_path / "out2", key_id=None, password_id=None, require_sums=True)

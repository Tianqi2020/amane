"""用真的 rar 程序走完整份流程: 参数、清单与加密是否真的如 ``tests/fake_rar.py`` 所模拟.

默认跳过. 装好 RAR 7.12 及以上, 把程序路径写进环境变量 ``AMANE_REAL_RAR`` 再跑.
"""

from __future__ import annotations

import hashlib
import os
import subprocess
from pathlib import Path
from typing import TYPE_CHECKING

import pytest
import pytest_asyncio

from amane.db.cloud115_models import Cloud115OriginalProblem, Cloud115OriginalStatus

from .bench import KEY, TARGET, VIDEO, Bench

if TYPE_CHECKING:
    from amane.db.repository import Repository

RAR = os.environ.get("AMANE_REAL_RAR", "")

pytestmark = [
    pytest.mark.skipif(not RAR, reason="未设置 AMANE_REAL_RAR"),
    pytest.mark.asyncio,
]


@pytest_asyncio.fixture
async def bench(repo: Repository, tmp_path: Path, holds_ready: None) -> Bench:
    await repo.note_keys_exported([KEY.id])
    bench = Bench(repo, RAR, tmp_path / "work")
    bench.discard = bench.discard.model_copy(update={"recovery_percent": 3})
    bench.read_headers = None
    return bench


def _rar(*args: str, cwd: Path) -> subprocess.CompletedProcess[str]:
    return subprocess.run([RAR, *args], cwd=cwd, capture_output=True, text=True, check=False, stdin=subprocess.DEVNULL)


def _pack(folder: Path, files: dict[str, bytes], *switches: str) -> list[Path]:
    """旧压缩包; 有分卷参数时返回各卷."""
    source, out = folder / "in", folder / "out"
    out.mkdir(parents=True)
    for name, body in files.items():
        (source / name).parent.mkdir(parents=True, exist_ok=True)
        (source / name).write_bytes(body)
    made = _rar("a", "-r", "-m0", *switches, str(out / "ABC-001.rar"), cwd=source)
    assert made.returncode == 0, made.stdout
    return sorted(out.iterdir())


FILES = {"影片/ABC-001 日文タイトル.mp4": VIDEO, "影片/图片/封面 1.jpg": b"jpg" * 1000, "说明.txt": "说明".encode()}


@pytest.mark.parametrize(
    ("switches", "volumes"),
    [
        pytest.param((), 1, id="单个"),
        pytest.param(("-s",), 1, id="固实"),
        pytest.param(("-v5k",), 2, id="分卷"),
    ],
)
async def test_old_archive_becomes_encrypted(
    bench: Bench, tmp_path: Path, switches: tuple[str, ...], volumes: int
) -> None:
    parts = _pack(tmp_path / "旧", FILES, *switches)
    assert len(parts) >= volumes
    for part in parts:
        bench.courier.put(f"/片/{part.name}", part.read_bytes())
    await bench.scan()
    row = await bench.process(await bench.only())
    assert (row.status, row.problem, row.detail) == (Cloud115OriginalStatus.VERIFIED, None, None)
    assert bench.files() == {TARGET}

    [content] = [bench.courier.content[i] for i in bench.cloud.nodes if bench.cloud.path_of(i) == TARGET]
    new = tmp_path / "新包"
    new.mkdir()
    (new / "a.rar").write_bytes(content)
    for blind in (_rar("lb", "-p-", "a.rar", cwd=new), _rar("lb", "-p错的", "a.rar", cwd=new)):
        assert blind.returncode != 0 and "ABC" not in blind.stdout
    assert _rar("t", f"-p{KEY.password}", "a.rar", cwd=new).returncode == 0
    assert "Recovery record" in _rar("lt", f"-p{KEY.password}", "a.rar", cwd=new).stdout + (
        _rar("l", f"-p{KEY.password}", "a.rar", cwd=new).stdout.replace("recovery record", "Recovery record")
    )
    assert _rar("x", f"-p{KEY.password}", "a.rar", cwd=new).returncode == 0
    (new / "a.rar").unlink()
    found = {path.relative_to(new).as_posix(): path.read_bytes() for path in new.rglob("*") if path.is_file()}
    extra = {name: body for name, body in found.items() if name not in FILES}
    assert {name: found.get(name) for name in FILES} == FILES
    listed = b"\n".join(extra.values()).decode().casefold()
    for body in FILES.values():
        assert hashlib.sha1(body, usedforsecurity=False).hexdigest() in listed
        assert hashlib.md5(body, usedforsecurity=False).hexdigest() in listed


async def test_broken_archive_is_reported(bench: Bench, tmp_path: Path) -> None:
    """数据坏了一处: 头还读得出, 解压时才发现; 旧文件原样留着."""
    [old] = _pack(tmp_path / "旧", FILES)
    body = bytearray(old.read_bytes())
    middle = len(body) // 2
    body[middle : middle + 64] = bytes(64)
    bench.courier.put("/片/ABC-001.rar", bytes(body))
    await bench.scan()
    row = await bench.process(await bench.only())
    assert (row.status, row.problem) == (Cloud115OriginalStatus.PROBLEM, Cloud115OriginalProblem.BAD_ARCHIVE)
    assert bench.files() == {"/片/ABC-001.rar"}

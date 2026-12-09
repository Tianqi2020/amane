"""run_SR() 在事件循环不支持子进程时 (Windows 的 SelectorEventLoop) 回退到线程跑 subprocess.run."""

import subprocess
from pathlib import Path
from unittest.mock import AsyncMock, patch

import pytest
from PIL import Image

from amane.config import SrConfig
from amane.sr import SrPreset, run_SR


@pytest.fixture
def paths(tmp_path: Path) -> tuple[Path, Path, Path]:
    src = tmp_path / "in.jpg"
    Image.new("RGB", (40, 30), "blue").save(src)
    binary = tmp_path / "bin" / "tool.exe"
    binary.parent.mkdir()
    binary.write_bytes(b"")
    return src, tmp_path / "out.jpg", binary


def _cfg() -> SrConfig:
    return SrConfig(enabled=True, preset=SrPreset.WAIFU_PHOTO_2X, output_format="jpg")


def _patches(binary: Path, run_mock):
    return (
        patch("amane.sr.run.ensure_binary", AsyncMock(return_value=binary)),
        patch("asyncio.create_subprocess_exec", AsyncMock(side_effect=NotImplementedError)),
        patch("amane.utils.process.subprocess.run", run_mock),
    )


@pytest.mark.asyncio
async def test_thread_fallback_success(paths, tmp_path: Path):
    src, out, binary = paths
    calls = []

    def fake_run(cmd, **kwargs):
        calls.append((cmd, kwargs))
        Image.new("RGB", (80, 60), "green").save(cmd[cmd.index("-o") + 1], "PNG")  # 工具写 PNG 中间件
        return subprocess.CompletedProcess(cmd, 0, b"ok", b"")

    p1, p2, p3 = _patches(binary, fake_run)
    with p1, p2, p3:
        result = await run_SR(src, out, _cfg(), tmp_path)

    assert result.success
    assert result.output_size == out.stat().st_size
    assert result.stdout == "ok"
    cmd, kwargs = calls[0]
    assert cmd[0] == binary
    assert kwargs["cwd"] == binary.parent
    assert kwargs["timeout"] == 600
    assert kwargs["capture_output"] is True


@pytest.mark.asyncio
async def test_thread_fallback_nonzero_exit(paths, tmp_path: Path):
    src, out, binary = paths

    def fake_run(cmd, **kwargs):
        return subprocess.CompletedProcess(cmd, 3, b"", "出错了".encode())

    p1, p2, p3 = _patches(binary, fake_run)
    with p1, p2, p3:
        result = await run_SR(src, out, _cfg(), tmp_path)

    assert not result.success
    assert result.error is not None and result.error.startswith("非零返回值 3")
    assert "出错了" in result.error


@pytest.mark.asyncio
async def test_thread_fallback_timeout(paths, tmp_path: Path):
    src, out, binary = paths

    def fake_run(cmd, **kwargs):
        raise subprocess.TimeoutExpired(cmd, kwargs["timeout"])

    p1, p2, p3 = _patches(binary, fake_run)
    with p1, p2, p3:
        result = await run_SR(src, out, _cfg(), tmp_path, timeout=5)

    assert not result.success
    assert result.error == "进程超时 (timeout=5s)"

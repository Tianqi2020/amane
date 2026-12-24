"""转码用的 ffmpeg. Windows 上由本程序下载固定版本并核对校验值, 别的系统用已安装的."""

from __future__ import annotations

import asyncio
import shutil
from pathlib import Path
from typing import TYPE_CHECKING

from ..dependencies.programs import Asset, GithubProgram, ProgramError, ensure_program
from .encoder import Tools

if TYPE_CHECKING:
    from ..dependencies.fetch import Fetch

FFMPEG = GithubProgram(
    name="ffmpeg",
    repo="GyanD/codexffmpeg",
    version="9.1",
    tag="{version}",
    # 只有完整版带 libvmaf 的新版模型. 发布页上还有按日期起名的开发版, 检查新版时只认版本号.
    assets={
        ("win32", "x86_64"): Asset(
            "ffmpeg-{version}-full_build.zip",
            "f9a83be8f97b8989a223a15e4af234accd0842bacf7c126af5a3aae759785e48",
            files={"ffmpeg.exe": "*/bin/ffmpeg.exe", "ffprobe.exe": "*/bin/ffprobe.exe"},
        )
    },
)


def beside(ffmpeg: Path) -> Tools:
    """``ffprobe`` 与 ``ffmpeg`` 在同一个文件夹."""
    return Tools(ffmpeg, ffmpeg.with_name("ffprobe" + ffmpeg.suffix))


async def ensure_ffmpeg(data_dir: Path, fetch: Fetch) -> Tools:
    """每次开始前都调, 不要记住位置: 依赖项页面随时可以换版本. 没有抛 ``ProgramError``."""
    if FFMPEG.supported:
        return beside(await ensure_program(FFMPEG, data_dir, fetch))
    ffmpeg, ffprobe = await asyncio.to_thread(lambda: (shutil.which("ffmpeg"), shutil.which("ffprobe")))
    if ffmpeg is None or ffprobe is None:
        raise ProgramError("这个系统要自己安装 ffmpeg (带 hevc_nvenc 与 libvmaf), 并能在命令行里直接运行")
    return Tools(Path(ffmpeg), Path(ffprobe))

"""(fork) CI 测试用的 ffmpeg / ffprobe: 下载固定版本、核对 SHA-256, 放进参数给的目录 (已经在就不再下).

转码对比要带 libx265 与新版 VMAF 模型的完整版, 系统包里的不够. Windows 用的就是程序自己下载的那一份
(``amane.transcode.program.FFMPEG``); Linux 用 BtbN/FFmpeg-Builds 的月末构建 (该仓库把月末那次保留两年).
两个都是 GPL 版, 只在 CI 里运行, 不随程序分发.
"""

import hashlib
import sys
import tarfile
import tempfile
import urllib.request
import zipfile
from pathlib import Path

ASSETS = {
    "win32": (
        "https://github.com/GyanD/codexffmpeg/releases/download/9.1/ffmpeg-9.1-full_build.zip",
        "f9a83be8f97b8989a223a15e4af234accd0842bacf7c126af5a3aae759785e48",
    ),
    "linux": (
        "https://github.com/BtbN/FFmpeg-Builds/releases/download/autobuild-2026-11-30-12-45/"
        "ffmpeg-n9.1-7-gb19b76de55-linux64-gpl-9.1.tar.xz",
        "1baa4ab43583a6c9882e7c7e61ed3bf16f8f09254c9a4265d616c30fe1fdf173",
    ),
}


def main(target: Path) -> None:
    url, sha256 = ASSETS[sys.platform]
    suffix = ".exe" if sys.platform == "win32" else ""
    wanted = {f"{name}{suffix}" for name in ("ffmpeg", "ffprobe")}
    if all((target / name).is_file() for name in wanted):
        return
    target.mkdir(parents=True, exist_ok=True)
    with tempfile.TemporaryDirectory() as folder:
        archive = Path(folder) / url.rsplit("/", 1)[1]
        urllib.request.urlretrieve(url, archive)
        with archive.open("rb") as stream:
            found = hashlib.file_digest(stream, "sha256").hexdigest()
        if found != sha256:
            sys.exit(f"{archive.name} 的 SHA-256 是 {found}, 应为 {sha256}")
        unpacked = _unzip(archive, wanted, target) if archive.suffix == ".zip" else _untar(archive, wanted, target)
    if unpacked != wanted:
        sys.exit(f"压缩包里缺 {sorted(wanted - unpacked)}")


def _unzip(archive: Path, wanted: set[str], target: Path) -> set[str]:
    done = set()
    with zipfile.ZipFile(archive) as bundle:
        for member in bundle.namelist():
            if (name := member.rsplit("/", 1)[-1]) in wanted:
                (target / name).write_bytes(bundle.read(member))
                done.add(name)
    return done


def _untar(archive: Path, wanted: set[str], target: Path) -> set[str]:
    done = set()
    with tarfile.open(archive) as bundle:
        for member in bundle:
            name = member.name.rsplit("/", 1)[-1]
            if member.isfile() and name in wanted and (stream := bundle.extractfile(member)) is not None:
                (target / name).write_bytes(stream.read())
                (target / name).chmod(0o755)
                done.add(name)
    return done


if __name__ == "__main__":
    main(Path(sys.argv[1]))

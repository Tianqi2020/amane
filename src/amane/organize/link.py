import os
from collections.abc import Sequence
from pathlib import Path
from urllib.parse import unquote

from ..enums import LinkMode
from ..library import fsops, outputs
from ..library.outputs import OutputKind
from ..sources.safeopen import DatabaseUnavailable
from ..utils.path import link_target, path_is_under, path_key
from ..utils.threads import in_thread
from .file import OrganizeResult, PlaceOutcome


@in_thread
def create_video_link(
    target: Path,
    link_path: Path,
    mode: LinkMode,
    *,
    content: str | None = None,
    library_root: Path | None = None,  # (fork)
    other_roots: Sequence[Path] = (),
    strm_template: str | None = None,
) -> OrganizeResult:
    """strm 默认写 target 的绝对路径 (一行 + 换行); content 非空时用该正文.
    (fork) 已就位则成功不改写. 链接位置上原有的 strm / 符号链接只有认得出是本程序写的 (成果清单有记录,
    或能从内容确认是本库视频的路径) 才换掉, 旧的进回收目录; 认不出来源的一律不覆盖.
    拒绝按失败上报: 链接缺失要能被后续整理重试补上.
    """
    try:
        fsops.mkdir(link_path.parent)  # (fork)
        roots = ([library_root] if library_root is not None else []) + list(other_roots)
        if mode == LinkMode.STRM:
            return _write_strm(target, link_path, content, library_root, roots, strm_template)  # (fork)
        return _write_symlink(target, link_path, library_root, roots)
    except OSError as e:
        return OrganizeResult(outcome=PlaceOutcome.FAILED, error=str(e))


def _write_strm(  # (fork)
    target: Path,
    link_path: Path,
    content: str | None,
    library_root: Path | None,
    roots: Sequence[Path],
    template: str | None,
) -> OrganizeResult:
    text = content if content is not None else f"{target}\n"
    if link_path.is_symlink():  # (fork)
        if not _points_into_library(link_target(link_path), target, roots):
            return _occupied(link_path)
        _retire(link_path, library_root, OutputKind.STRM)
    elif link_path.exists():
        if link_path.suffix.lower() != ".strm" or not link_path.is_file():
            return _occupied(link_path)
        data = link_path.read_bytes()
        try:
            current = data.decode("utf-8")
        except UnicodeDecodeError:
            return _occupied(link_path)
        if current.replace("\r\n", "\n") == text:
            return OrganizeResult(outcome=PlaceOutcome.PLACED, dest=link_path)
        if not _own_strm(link_path, current, target, roots, template):
            return _occupied(link_path)
        _retire(link_path, library_root, OutputKind.STRM)
    fsops.create(link_path, lambda: link_path.write_text(text, encoding="utf-8"), kind=OutputKind.STRM)
    return OrganizeResult(outcome=PlaceOutcome.PLACED, dest=link_path)


def _write_symlink(
    target: Path, link_path: Path, library_root: Path | None, roots: Sequence[Path]
) -> OrganizeResult:  # (fork)
    if link_path.is_symlink():
        try:
            if link_path.resolve() == target.resolve():
                return OrganizeResult(outcome=PlaceOutcome.PLACED, dest=link_path)
        except OSError:
            pass
        if not _points_into_library(link_target(link_path), target, roots):  # (fork)
            return _occupied(link_path)
        _retire(link_path, library_root, OutputKind.LINK)
    elif link_path.exists():
        return _occupied(link_path)  # (fork)
    fsops.create(link_path, lambda: link_path.symlink_to(target), kind=OutputKind.LINK)
    return OrganizeResult(outcome=PlaceOutcome.PLACED, dest=link_path)


def _own_strm(
    link_path: Path, current: str, target: Path, roots: Sequence[Path], template: str | None
) -> bool:  # (fork)
    try:
        if outputs.is_recorded_file(link_path, outputs.file_sha256(link_path)):
            return True
    except DatabaseUnavailable:
        pass  # 清单读不到: 只看内容
    lines = [line.strip() for line in current.lstrip("\ufeff").splitlines() if line.strip()]
    if len(lines) != 1:
        return False
    line = lines[0]
    if _points_into_library(Path(line), target, roots):
        return True
    return _relative_video(line, link_path, target, roots) or _from_template(line, target, template)


def _relative_video(line: str, link_path: Path, target: Path, roots: Sequence[Path]) -> bool:
    """相对库根或链接所在目录写的旧内容: 那个文件现在还在库里才认."""
    if "://" in line or Path(line).is_absolute() or line.startswith(("/", "\\")):
        return False
    for base in (link_path.parent, *roots):
        pointed = Path(os.path.normpath(base / line))
        if _points_into_library(pointed, target, roots) and pointed.is_file():
            return True
    return False


def _from_template(line: str, target: Path, template: str | None) -> bool:
    """按本库的内容模板写的旧内容 (网址、媒体服务器路径): 开头是模板里第一个占位符之前的定字, 文件名是本次视频的."""
    prefix = (template or "").strip().partition("{")[0]
    if not prefix.strip("/\\") or not line.startswith(prefix):
        return False
    return unquote(line).replace("\\", "/").rsplit("/", 1)[-1].casefold() == target.name.casefold()


def _points_into_library(pointed: Path, target: Path, roots: Sequence[Path]) -> bool:
    """指向的是本次的视频, 或库的某个文件夹里的一个视频文件 (扩展名与本次视频相同或是常见视频格式)."""
    if not pointed.is_absolute() or ".." in pointed.parts:
        return False
    if path_key(pointed) == path_key(target):
        return True
    if not any(path_is_under(pointed, root) for root in roots):
        return False
    return pointed.suffix.lower() in _VIDEO_SUFFIXES | {target.suffix.lower()}


def _retire(link_path: Path, library_root: Path | None, kind: OutputKind) -> None:
    """旧链接进回收目录: 在库内用库的, 链接树在库外时用它旁边的."""
    inside = library_root is not None and path_is_under(link_path, library_root)
    fsops.remove(link_path, library_root=library_root if inside else None, kind=kind)


def _occupied(link_path: Path) -> OrganizeResult:
    return OrganizeResult(outcome=PlaceOutcome.FAILED, error=f"目标位置有别的文件: {link_path}")


_VIDEO_SUFFIXES = frozenset({".mp4", ".m4v", ".mkv", ".webm", ".mov", ".avi", ".ts", ".m2ts", ".iso", ".wmv", ".flv"})

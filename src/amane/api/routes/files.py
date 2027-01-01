import os
import sys
from datetime import UTC, datetime
from pathlib import Path
from typing import Annotated, Literal

from fastapi import APIRouter, Depends, HTTPException, Query, Request, status
from pydantic import BaseModel, Field

from ...utils.path import is_any_descendant, is_descendant, path_is_under
from ...utils.threads import in_thread
from ..deps import RuntimeDep
from ..middleware import browser_source_allowed


async def _trusted_browser_source(request: Request, runtime: RuntimeDep) -> None:
    """(fork) 文件浏览接口不论什么方法都查来源: 外站网页的图片标签也能发 GET, 让本机去解析它给的路径. 脚本不带这些头, 照常放行."""
    if not browser_source_allowed(request.headers, runtime.config.cold.trusted_origins):
        raise HTTPException(status_code=status.HTTP_403_FORBIDDEN, detail="请求来源不受信任, 已拒绝.")


router = APIRouter(prefix="/files", tags=["files"], dependencies=[Depends(_trusted_browser_source)])

_MAX_ITEMS = 1000


def _default_browse_root() -> Path:
    """``ALLOW_ALL`` 时相对 path 的缺省根: Windows ``C:\\``, POSIX ``/``."""
    return Path("C:/") if os.name == "nt" else Path("/")


class FileItem(BaseModel):
    name: str = Field(..., description="File or directory name.")
    path: str = Field(..., description="Absolute POSIX path.")
    type: Literal["file", "directory"] = Field(..., description="Entry type.")
    size: int | None = Field(default=None, description="File size in bytes (omitted for directories).")
    last_modified: datetime | None = Field(default=None, description="Last modification time.")


class FileListResponse(BaseModel):
    path: str = Field(..., description="Canonical absolute path of the listed directory (POSIX-style).")
    items: list[FileItem] = Field(
        ..., description="Entries sorted directories-first, then by name (case-insensitive). Truncated to 1000."
    )
    total: int = Field(..., description="Total entry count before truncation.")


def _canonical_response_path(p: Path) -> str:
    """回传用规范路径: as_posix 形态, 去掉 \\?\\ 设备前缀 (仅 Windows 可能出现)."""
    s = str(p.as_posix())
    if s.startswith("//?/UNC/"):
        return "//" + s[len("//?/UNC/") :]
    if s.startswith("//?/"):
        return s[len("//?/") :]
    return s


class RootEntry(BaseModel):
    """(fork) 选路径弹窗左栏的一项: 盘符或放行的文件夹."""

    path: str = Field(..., description="Canonical absolute path to browse (POSIX-style), e.g. `C:/`.")
    label: str = Field(..., description="Display name, e.g. `C:` or `S: (\\\\host\\share)`.")
    kind: Literal["fixed", "network", "removable", "optical", "ram", "other", "folder"] = Field(
        ..., description="Drive type; `folder` for an allowed folder that is not a drive root."
    )
    remote: str | None = Field(default=None, description="UNC target of a mapped network drive.")
    allowed: bool = Field(..., description="Whether browsing this path is allowed by the safe dirs.")


class RootsResponse(BaseModel):
    drives: list[RootEntry] = Field(..., description="Drive letters (Windows) or `/` (POSIX).")
    allowed_dirs: list[RootEntry] | None = Field(
        ..., description="Folders the file browser may open (safe dirs); null when unrestricted."
    )


DriveKind = Literal["fixed", "network", "removable", "optical", "ram", "other"]

_DRIVE_KINDS: dict[int, DriveKind] = {
    2: "removable",
    3: "fixed",
    4: "network",
    5: "optical",
    6: "ram",
}


def _drive_type(root: str) -> DriveKind:
    """GetDriveTypeW: 只查注册信息, 不碰磁盘, 断开的网络盘也不会卡住."""
    if sys.platform != "win32":  # 也让类型检查在非 Windows 上认得 windll
        return "fixed"
    import ctypes

    return _DRIVE_KINDS.get(ctypes.windll.kernel32.GetDriveTypeW(root), "other")


def _mapped_target(letter: str) -> str | None:
    """映射网络盘的 UNC 目标 (WNetGetConnectionW); 不是映射盘或查不到时 None."""
    if sys.platform != "win32":
        return None
    import ctypes

    buf = ctypes.create_unicode_buffer(1024)
    size = ctypes.c_ulong(len(buf))
    rc = ctypes.windll.mpr.WNetGetConnectionW(letter, buf, ctypes.byref(size))
    return buf.value if rc == 0 and buf.value else None


def _drive_roots() -> list[tuple[str, DriveKind, str | None]]:
    """(盘符根, 类型, UNC 目标). Windows 列出全部盘符, 其它系统只有 ``/``."""
    if os.name != "nt":
        return [("/", "fixed", None)]
    out: list[tuple[str, DriveKind, str | None]] = []
    for root in os.listdrives():
        kind = _drive_type(root)
        remote = _mapped_target(root.rstrip("\\")) if kind == "network" else None
        out.append((root, kind, remote))
    return out


def _browse_allowed(path: Path, safe_dirs: list[Path] | None) -> bool:
    if safe_dirs is None:
        return True
    try:
        resolved = path.resolve()
    except OSError:
        resolved = path
    return is_any_descendant(resolved, *safe_dirs)


@router.get("/roots", summary="List drives and allowed folders for the path picker")
async def list_roots(runtime: RuntimeDep) -> RootsResponse:
    """(fork) 选路径弹窗左栏: 盘符 (含映射的网络盘) 与放行的文件夹. 盘符根不在放行范围内时 ``allowed`` 为假."""
    return await _list_roots_sync(runtime.safe_dirs)


@in_thread
def _list_roots_sync(safe_dirs: list[Path] | None) -> RootsResponse:
    roots = _drive_roots()
    drives: list[RootEntry] = []
    for root, kind, remote in roots:
        name = root.rstrip("\\/") or root
        label = f"{name} ({remote})" if remote else name
        drives.append(
            RootEntry(
                path=Path(root).as_posix(),
                label=label,
                kind=kind,
                remote=remote,
                allowed=_browse_allowed(Path(root), safe_dirs),
            )
        )
    allowed_dirs: list[RootEntry] | None = None
    if safe_dirs is not None:
        allowed_dirs = []
        for d in safe_dirs:
            # 盘符根已在左栏盘符里, 不重复列.
            if any(is_descendant(Path(root), d) and is_descendant(d, Path(root)) for root, _, _ in roots):
                continue
            allowed_dirs.append(
                RootEntry(path=_canonical_response_path(d), label=d.name or str(d), kind="folder", allowed=True)
            )
    return RootsResponse(drives=drives, allowed_dirs=allowed_dirs)


@router.get("", summary="List files and directories at a server path")
async def list_files(
    path: Annotated[
        str, Query(description="Server path to list. Relative paths resolve against `base` or the first safe dir.")
    ],
    runtime: RuntimeDep,
    request: Request,
    base: Annotated[
        str | None,
        Query(description="Base directory (absolute canonical) for relative `path`; defaults to the first safe dir."),
    ] = None,
    show_hidden: Annotated[bool, Query(description="Whether to include hidden files (dotfiles).")] = False,
) -> FileListResponse:
    """仅允许安全目录内的路径; ``safe_dirs is None`` 时不限制."""
    # 地址栏 / 书签, 以及在别的程序里点开的链接, 都记作 Sec-Fetch-Site: none, 来源检查放行; 不设边界时 UNC 不给这一种
    navigated = request.headers.get("sec-fetch-site", "").lower() == "none"
    return await _list_files_sync(path, base, show_hidden, runtime.safe_dirs, navigated=navigated)


def _unc_like(raw: str) -> bool:
    """(fork) UNC 与设备路径 (``\\\\host\\share``、``//host/share``、``\\\\?\\UNC\\...``): Windows 上一解析就会去连那台主机的 SMB."""
    return raw.replace("/", "\\").startswith("\\\\")


def _reject_unc_before_touching(raw: str | None, safe_dirs: list[Path] | None, *, navigated: bool = False) -> None:
    """(fork) 碰文件系统之前按字面判 UNC: 只放行字面上就在安全目录里的 (映射盘解析出来的安全目录就是 UNC).

    ``Path.resolve()`` 遇到 UNC 会真的去连那台主机 (``CreateFileW``, 连不上还逐级往上试), 可能带上本机认证, 所以这一步不能放在解析之后.
    不设边界 (``safe_dirs is None``, 桌面版默认) 时, 外站网页发来的请求已由路由的来源检查挡下; 只剩「在别的程序里点开攻击者的链接」
    这一种 (``navigated``, 来源检查当它是用户自己发起的), 对 UNC 照样拒.
    """
    if not raw or not _unc_like(raw):
        return
    if safe_dirs is None:
        if not navigated:
            return
        raise HTTPException(status_code=status.HTTP_403_FORBIDDEN, detail="不允许访问该路径")
    if any(path_is_under(raw, d) for d in safe_dirs):
        return
    raise HTTPException(status_code=status.HTTP_403_FORBIDDEN, detail="不允许访问该路径")


@in_thread
def _list_files_sync(
    path: str, base: str | None, show_hidden: bool, safe_dirs: list[Path] | None, *, navigated: bool = False
) -> FileListResponse:
    if safe_dirs is not None and not safe_dirs:
        raise HTTPException(status_code=status.HTTP_500_INTERNAL_SERVER_ERROR, detail="尚未配置安全目录")

    for raw in (path, base):
        _reject_unc_before_touching(raw, safe_dirs, navigated=navigated)

    p = Path(path)
    try:
        # 非严格解析: 虚拟/网络挂载盘 (CloudDrive2 等) 无法规范化查询时按字面继续,
        # 存在性由下方 exists() 检查统一给出 404.
        if p.is_absolute():
            target_path = p.resolve()
        else:
            if base:
                base_dir = Path(base).resolve()
            elif safe_dirs:
                base_dir = safe_dirs[0]
            else:
                base_dir = _default_browse_root()
            target_path = (base_dir / p).resolve()
    except OSError:
        raise HTTPException(
            status_code=status.HTTP_400_BAD_REQUEST,
            detail="路径解析失败: 可能不存在, 或没有访问权限",
        )

    # ALLOW_ALL 时 safe_dirs 为 None, 跳过边界检查
    if safe_dirs is not None and not is_any_descendant(target_path, *safe_dirs):
        raise HTTPException(status_code=status.HTTP_403_FORBIDDEN, detail="不允许访问该路径")

    if not target_path.exists():
        raise HTTPException(status_code=status.HTTP_404_NOT_FOUND, detail=f"路径不存在: {path}")

    if not target_path.is_dir():
        target_path = target_path.parent

    items: list[FileItem] = []
    try:
        for entry in os.scandir(target_path):
            if not show_hidden and entry.name.startswith("."):
                continue
            entry_path = Path(entry.path)
            item_type: Literal["file", "directory"] = "directory" if entry_path.is_dir() else "file"
            item = FileItem(name=entry.name, path=str(entry_path.as_posix()), type=item_type)
            try:
                stat_result = entry.stat()
                item.last_modified = datetime.fromtimestamp(stat_result.st_mtime, tz=UTC)
                if item_type == "file":
                    item.size = stat_result.st_size
            except OSError:
                pass
            items.append(item)
    except PermissionError:
        raise HTTPException(status_code=status.HTTP_403_FORBIDDEN, detail="没有读取该目录的权限")
    except OSError as exc:
        # 网络盘挂载失效 (macOS errno 6 "Device not configured") 等抛 OSError
        raise HTTPException(
            status_code=status.HTTP_500_INTERNAL_SERVER_ERROR, detail=f"无法读取目录: {exc.strerror or exc}"
        )

    # 目录优先, 再按名称排序 (不区分大小写)
    items.sort(key=lambda x: (x.type != "directory", x.name.lower()))
    total = len(items)
    return FileListResponse(path=_canonical_response_path(target_path), items=items[:_MAX_ITEMS], total=total)

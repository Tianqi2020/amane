from __future__ import annotations

import os
import stat
import sys
import unicodedata
from pathlib import Path

import structlog

logger = structlog.get_logger(__name__)

_ERROR_NOT_CONNECTED = 2250
"""WNetGetConnectionW: 这个盘符不是网络盘."""
_ERROR_CONNECTION_UNAVAIL = 1201
"""WNetGetConnectionW: 记住的映射, 当前没连上."""
_WARNED_DRIVES: set[tuple[str, int]] = set()
"""(fork) 认不出目标时已经警告过的 (盘符, 返回码): 页面每次打开都会查, 只记一次."""

#: 重解析点 tag 的 name surrogate 位: 置位表示该目录项代表系统里另一个命名对象.
NAME_SURROGATE = 0x20000000


def _resolve_or_literal(p: str | Path) -> str:
    """解析为规范路径; 解析失败 (虚拟/重定向卷不支持查询等) 时按字面绝对路径回退.

    必须使用 ``strict=False``: Windows 上 CloudDrive2 类虚拟卷或断连网络盘会使
    规范化查询失败 (WinError 1/1005 等), 严格模式会直接抛错. 非严格模式经 CPython
    容错路径 (按组件遍历), 不应向上传播异常. 回退用 ``abspath`` 做 lexically 归一,
    保证 ``..`` 片段不会被字面比较误放行.
    """
    try:
        return os.path.realpath(p, strict=False)
    except OSError, ValueError:
        # 回退需 lexically 归一且不做链接解析, Path.resolve() 语义不符
        return os.path.abspath(os.fspath(p))  # noqa: PTH100


def resolved_path(path: str | Path) -> Path:
    """真实路径: 解析符号链接后的绝对路径, 解析失败时按字面绝对路径回退.

    库路径及其派生的索引路径必须同一形式: 两侧按字面比较, 写法不同会把同一个文件算成两个.
    """
    return Path(_resolve_or_literal(path))


def _connection(letter: str) -> tuple[int, str]:
    """(fork) WNetGetConnectionW 的返回码与 UNC (只查本机的映射表); 非 Windows 当作不是网络盘."""
    if sys.platform != "win32":
        return _ERROR_NOT_CONNECTED, ""
    import ctypes

    buf = ctypes.create_unicode_buffer(1024)
    size = ctypes.c_ulong(len(buf))
    rc = ctypes.windll.mpr.WNetGetConnectionW(letter, buf, ctypes.byref(size))
    return rc, buf.value


def _remembered_target(letter: str) -> str | None:
    """(fork) 注册表里记住的映射 (重新登录后恢复的那些), 当前没连上时也有."""
    if sys.platform != "win32":
        return None
    import winreg

    try:
        with winreg.OpenKey(winreg.HKEY_CURRENT_USER, f"Network\\{letter[:1]}") as key:
            value, _ = winreg.QueryValueEx(key, "RemotePath")
    except OSError:
        return None
    return value if isinstance(value, str) and value else None


def mapped_target(letter: str) -> str | None:
    """(fork) 映射网络盘的 UNC 目标, 当前断开的持久映射也认; 不是映射盘或查不到时 None."""
    rc, target = _connection(letter)
    if target and rc in (0, _ERROR_CONNECTION_UNAVAIL):
        return target
    remembered = _remembered_target(letter)
    if remembered is None and rc not in (0, _ERROR_NOT_CONNECTED) and (letter.upper(), rc) not in _WARNED_DRIVES:
        _WARNED_DRIVES.add((letter.upper(), rc))
        logger.warning("mapped drive target unknown, comparing paths literally", drive=letter, code=rc)
    return remembered


def stored_forms(raw: str) -> tuple[str, ...]:
    """(fork) 不访问磁盘: 填写的文件夹在库记录里可能的写法. 库记录存的是 ``resolved_path``, 映射盘在那里是 UNC.

    只换映射盘, 其余按字面 (比较时经 ``path_key`` 统一大小写与分隔符, 非 Windows 上大小写有别);
    路径里的符号链接、目录联接认不出."""
    absolute = os.path.abspath(raw)  # noqa: PTH100
    drive, rest = os.path.splitdrive(absolute)
    if len(drive) == 2 and (target := mapped_target(drive)) is not None:
        return (absolute, target.rstrip("\\") + rest)
    return (absolute,)


def is_resolved_path(path: str | Path) -> bool:
    """路径是否已经是真实路径.

    与字面形式比较时必须先做 lexical 归一 (``Path`` 不折叠 ``..``), 且不能用 ``Path.resolve()``:
    它会跟随符号链接, 那正是这里要区分的差别.
    """
    return resolved_path(path) == Path(os.path.abspath(os.fspath(path)))  # noqa: PTH100


def _with_root(p: str) -> str:
    """共享根补上根分隔符: realpath 把映射盘根 (如 ``S:\\``) 解析成 ``\\\\server\\share``,
    ntpath 视其为无根路径, 与其子路径一起交给 ``commonpath`` 会抛 ValueError."""
    drive, rest = os.path.splitdrive(p)
    if drive and not rest:
        return drive + os.sep
    return p


def is_descendant(p: str | Path, parent: str | Path) -> bool:
    """
    检查 p 是否是 parent 或者 parent 的后代.

    解析失败 (符号链接循环, 无访问权限, 虚拟卷不支持规范化查询等) 时按字面路径
    继续比较, 不抛异常; 比较前统一 ``normcase`` 消除 Windows 大小写差异.
    """
    return _contains(_resolve_or_literal(parent), _resolve_or_literal(p))


def is_literal_descendant(p: str | Path, parent: str | Path) -> bool:
    """(fork) 同 ``is_descendant``, 但只按字面归一比较, 不访问磁盘 (断开的网络盘不会卡住)."""
    return _contains(os.path.normpath(os.fspath(parent)), os.path.normpath(os.fspath(p)))


def _contains(parent: str, p: str) -> bool:
    p = _with_root(os.path.normcase(p))
    parent = _with_root(os.path.normcase(parent))
    # parent = /foo/bar, p = /foo/barbar 使得简单的前缀判断失效
    try:
        common = os.path.commonpath([p, parent])
    except ValueError:
        # Windows 上 p, parent 来自不同盘符时 commonpath 抛 ValueError
        return False
    return common == parent


def is_any_descendant(p: str | Path, *parents: str | Path) -> bool:
    return any(is_descendant(p, parent) for parent in parents)


def path_key(path: str | Path) -> str:
    """字面路径的比较键: NFC、``normcase`` 与 ``normpath``.

    与 `path_is_under` 同一套归一, 供集合成员判定使用 — 两两比较在万级规模下是平方.
    """
    return os.path.normcase(os.path.normpath(nfc_path(os.fspath(path))))


def path_is_under(path: str | Path, root: str | Path) -> bool:
    """字面路径是否为 root 自身或子孙.

    不做 realpath: 目录移出或删除后源路径已不存在, 仍须能按索引前缀匹配.
    比较前 NFC、``normcase``、``normpath``, 避免 ``/a/bar`` 命中 ``/a/barbar``.
    """
    candidate = Path(path_key(path))
    base = Path(path_key(root))
    return candidate == base or base in candidate.parents


def nfc_path(path: str) -> str:
    """库内路径身份一律 NFC.

    MediaFile.path 的写入、按路径查找、与库内路径做集合差必须经过此函数.
    """
    return unicodedata.normalize("NFC", path)


def path_forms(path: str | Path) -> tuple[Path, ...]:
    """磁盘 I/O 候选: 传入形式, 再补规范等价的 NFC / NFD (去重, 保序)."""
    raw = os.fspath(path)
    forms: list[Path] = []
    seen: set[str] = set()
    for text in (raw, nfc_path(raw), unicodedata.normalize("NFD", raw)):
        if text in seen:
            continue
        seen.add(text)
        forms.append(Path(text))
    return tuple(forms)


def existing_disk_path(path: str | Path, *, follow_symlinks: bool = True) -> Path | None:
    """返回磁盘上存在的第一种形式. Linux / Windows 上 NFC 与 NFD 是不同文件名."""
    for candidate in path_forms(path):
        if candidate.exists(follow_symlinks=follow_symlinks):
            return candidate
    return None


def is_name_surrogate(st: os.stat_result) -> bool:
    """该目录项是否代表系统里另一个命名对象 (Windows 的 junction、挂载点、符号链接等).

    ``st_reparse_tag`` 只有 Windows 有, 其它平台取不到即视为假 — 那边的目录符号链接
    由 ``S_ISLNK`` 覆盖.
    """
    return bool(getattr(st, "st_reparse_tag", 0) & NAME_SURROGATE)


def is_name_surrogate_dir(path: str | Path) -> bool:
    """路径是否为目录链接 (Windows 的 junction 与挂载点). 读不到时返回假, 交给调用方的存在性分支."""
    try:
        st = Path(path).lstat()
    except OSError:
        return False
    return stat.S_ISDIR(st.st_mode) and is_name_surrogate(st)


def is_volume_mount(path: str | Path) -> bool:
    """(fork) 目录链接指向的是卷 (挂载点) 而不是文件夹 (junction). 删掉它等于撤掉挂载.

    读链接出 ``OSError`` 时看不出指向哪里, 原样抛给调用方, 由它拒绝删除; ``ValueError`` 是别的种类的重解析点, 不是卷."""
    try:
        return str(Path(path).readlink()).startswith("\\\\?\\Volume{")
    except ValueError:
        return False


_EXTENDED_UNC_PREFIX = "\\\\?\\UNC\\"
_EXTENDED_PREFIX = "\\\\?\\"


def strip_extended_prefix(text: str) -> str:
    """去掉 Windows 的扩展长度前缀 (反斜杠反斜杠问号反斜杠): 盘符路径去掉前缀, UNC 形式还原成两个反斜杠开头的共享路径.

    其它写法 (含卷 GUID 形式) 原样返回.
    """
    if text.startswith(_EXTENDED_UNC_PREFIX):
        return r"\\" + text[len(_EXTENDED_UNC_PREFIX) :]
    if text.startswith(_EXTENDED_PREFIX) and len(text) > 6 and text[5] == ":":
        return text[len(_EXTENDED_PREFIX) :]
    return text


def link_target(path: str | Path) -> Path:
    """符号链接 (或 junction) 的目标.

    Windows 上 ``os.readlink`` 对绝对目标总带扩展长度前缀, 这里去掉, 使读回的目标与创建链接时给的写法一致,
    也让据此重建的链接不带前缀.
    """
    return Path(strip_extended_prefix(str(Path(path).readlink())))

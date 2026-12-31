"""(fork) 写盘 / 读盘失败时给用户看的原因: 盘满、掉线、没权限分得开, 别都说成「下载失败」「写入失败」."""

from __future__ import annotations

import errno
import socket
import ssl

from curl_cffi import CurlError

_FULL_ERRNO = {errno.ENOSPC, errno.EDQUOT}
_FULL_WINERROR = {39, 112, 1295}
_DENIED_ERRNO = {errno.EACCES, errno.EPERM, errno.EROFS}
_DENIED_WINERROR = {5, 19, 32, 33}
_OFFLINE_ERRNO = {
    errno.EIO,
    errno.ENODEV,
    errno.ENXIO,
    errno.ENETDOWN,
    errno.ENETUNREACH,
    errno.ETIMEDOUT,
    errno.ENOENT,
}
_OFFLINE_WINERROR = {2, 3, 15, 21, 51, 53, 55, 59, 64, 67, 121, 1117, 1167, 1231, 1232}

_NETWORK_CLASSES = (CurlError, socket.gaierror, ssl.SSLError)
"""``OSError`` 的子类, 但只来自网络."""

DISK_FULL = "磁盘已满或超出配额"
DENIED = "没有写入权限或文件被占用"
OFFLINE = "目标盘掉线或目录已不存在"


def disk_reason(error: BaseException) -> str | None:
    """是磁盘问题时返回中文原因 (带系统原话), 否则 ``None``. 网络类 (连接被拒 / 被断、超时、域名解析、curl) 不算."""
    if not isinstance(error, OSError) or isinstance(error, _NETWORK_CLASSES):
        return None
    winerror = getattr(error, "winerror", None)
    code = error.errno
    if winerror in _FULL_WINERROR or code in _FULL_ERRNO:
        reason = DISK_FULL
    elif winerror in _OFFLINE_WINERROR or (winerror is None and code in _OFFLINE_ERRNO):
        reason = OFFLINE
    elif winerror in _DENIED_WINERROR or code in _DENIED_ERRNO:
        reason = DENIED
    elif isinstance(error, (ConnectionError, TimeoutError)):
        return None
    else:
        reason = "磁盘读写出错"
    return f"{reason} ({error.strerror or error})"

"""电脑还能分配多少内存."""

from __future__ import annotations

import ctypes
import sys

import psutil


class _PerformanceInformation(ctypes.Structure):
    _fields_ = [
        ("cb", ctypes.c_ulong),
        ("commit_total", ctypes.c_size_t),
        ("commit_limit", ctypes.c_size_t),
        ("commit_peak", ctypes.c_size_t),
        ("physical_total", ctypes.c_size_t),
        ("physical_available", ctypes.c_size_t),
        ("system_cache", ctypes.c_size_t),
        ("kernel_total", ctypes.c_size_t),
        ("kernel_paged", ctypes.c_size_t),
        ("kernel_nonpaged", ctypes.c_size_t),
        ("page_size", ctypes.c_size_t),
        ("handles", ctypes.c_ulong),
        ("processes", ctypes.c_ulong),
        ("threads", ctypes.c_ulong),
    ]


def free_memory() -> int:
    """(同步) 字节数. Windows 上还要看提交量: 它用完时程序会直接退出, 这时物理内存可能还有空."""
    available = int(psutil.virtual_memory().available)
    if sys.platform != "win32":
        return available
    info = _PerformanceInformation()
    info.cb = ctypes.sizeof(info)
    if not ctypes.WinDLL("psapi").GetPerformanceInfo(ctypes.byref(info), info.cb):
        return available
    return min(available, (info.commit_limit - info.commit_total) * info.page_size)

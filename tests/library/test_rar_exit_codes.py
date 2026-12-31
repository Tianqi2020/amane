"""(fork) rar 退出码 5 / 6 是本机的毛病 (磁盘满、打不开文件), 不当坏压缩包."""

import errno

from amane.library.rar import RarError, RarOpenError, RarWriteError


def test_local_faults_are_os_errors_too() -> None:
    full = RarWriteError("rar a 失败 (退出码 5)")
    assert isinstance(full, RarError) and isinstance(full, OSError) and full.errno == errno.ENOSPC
    busy = RarOpenError("rar a 失败 (退出码 6)")
    assert isinstance(busy, RarError) and isinstance(busy, PermissionError)

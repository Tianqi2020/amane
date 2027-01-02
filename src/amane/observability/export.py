from __future__ import annotations

import io
import re
import zipfile
from collections.abc import Iterable
from contextlib import suppress
from pathlib import Path

from ..secret_scrub import account_names, scrub_body
from ..sources.pages import is_raw_pages_file
from . import shared_config  # (fork)
from .export_redact import Redactor  # (fork)
from .models import SECRETS_HOT_FILENAME
from .recorder import task_dir_for

_NETWORK_HOST = re.compile(r"(?:\\\\\?\\UNC\\|\\\\(?![?.]\\)|//)([^\\/?]+)", re.IGNORECASE)


def network_hosts(paths: Iterable[str]) -> list[str]:
    """(fork) 这些路径里网络共享的主机名 (``\\\\主机\\共享``、``//主机/共享``、``\\\\?\\UNC\\主机``)."""
    return [match[1] for path in paths if (match := _NETWORK_HOST.match(path))]


def build_record_zip(log_dir: Path, task_id: int, *, hosts: Iterable[str] = ()) -> bytes:
    """打包任务目录; 导出永远是脱敏记录 (Q116: 任务目录不再存密钥原值, 没有「带密钥导出」).

    (fork) 文本文件里的用户名、局域网地址与主机名、UNC 主机换成占位 (``export_redact.py``, Q490); 磁盘上的记录不改.
    旧版本写过的 ``.secrets.hot.json`` 若还留在旧目录里, 也不进 zip. 原文库 (``raw-pages.db``, 可能含账号信息) 无论放在哪里都不进 zip.
    """
    root = task_dir_for(log_dir, task_id)
    if not root.is_dir() or not (root / "manifest.json").is_file():
        raise FileNotFoundError(f"record not found for task {task_id}")

    redact = Redactor(others=hosts)  # (fork) ``hosts``: 媒体库所在的网络主机
    # (fork, Q490) 旧记录的正文写盘时没过脱敏: 导出时照样过一遍账号名与已知密钥值
    names = set().union(*(account_names(path.read_bytes()) for path in root.glob("http/bodies/*")))
    buf = io.BytesIO()
    with zipfile.ZipFile(buf, "w", compression=zipfile.ZIP_DEFLATED) as zf:
        for path in sorted(root.rglob("*")):
            if not path.is_file() or path.name == SECRETS_HOT_FILENAME or is_raw_pages_file(path.name):
                continue
            data = scrub_body(path.read_bytes(), names)
            zf.writestr(str(Path(f"task-{task_id}") / path.relative_to(root)), redact.data(data))
        if not (root / shared_config.TASK_CONFIG_FILENAME).is_file():  # (fork) 共用副本放回包里
            with suppress(OSError, ValueError):  # 副本丢了就不放
                zf.writestr(f"task-{task_id}/{shared_config.TASK_CONFIG_FILENAME}", redact(shared_config.read(root)))
    return buf.getvalue()

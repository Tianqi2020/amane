from __future__ import annotations

import io
import zipfile
from pathlib import Path

from ..sources.pages import is_raw_pages_file
from .models import SECRETS_HOT_FILENAME
from .recorder import task_dir_for


def build_record_zip(log_dir: Path, task_id: int) -> bytes:
    """打包任务目录; 导出永远是脱敏记录 (Q116: 任务目录不再存密钥原值, 没有「带密钥导出」).

    旧版本写过的 ``.secrets.hot.json`` 若还留在旧目录里, 也不进 zip. 原文库 (``raw-pages.db``, 可能含账号信息) 无论放在哪里都不进 zip.
    """
    root = task_dir_for(log_dir, task_id)
    if not root.is_dir() or not (root / "manifest.json").is_file():
        raise FileNotFoundError(f"record not found for task {task_id}")

    buf = io.BytesIO()
    with zipfile.ZipFile(buf, "w", compression=zipfile.ZIP_DEFLATED) as zf:
        for path in sorted(root.rglob("*")):
            if not path.is_file() or path.name == SECRETS_HOT_FILENAME or is_raw_pages_file(path.name):
                continue
            zf.write(path, arcname=str(Path(f"task-{task_id}") / path.relative_to(root)))
    return buf.getvalue()

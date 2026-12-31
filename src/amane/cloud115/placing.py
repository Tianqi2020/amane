"""传到 115 上的包在文件索引里的行, 以及把它从「打包暂存」移到影片文件夹要用的行."""

from __future__ import annotations

from dataclasses import dataclass
from pathlib import PurePosixPath
from typing import TYPE_CHECKING

from ..db.cloud115_models import Cloud115File
from ..db.repos.cloud115 import FileRow
from .classify import Cloud115Category, derive, match_key

if TYPE_CHECKING:
    from datetime import datetime

    from .classify import Classifier


@dataclass(frozen=True, slots=True)
class PackOnCloud:
    remote_id: str
    name: str
    size: int
    sha1: str | None
    uploaded_at: datetime | None
    number: str
    cd: int | None = None


def staged_row(pack: PackOnCloud, staging_id: str, staging_path: str, name: str | None = None) -> FileRow:
    """还在「打包暂存」里的包 (那里不盘点, 索引里没有行). ``name``: 它在那里现在叫什么, 不传就是包名."""
    name = name or pack.name
    return FileRow(
        id=pack.remote_id,
        parent_id=staging_id,
        is_dir=False,
        name=name,
        path=f"{staging_path}/{name}",
        size=pack.size,
        sha1=pack.sha1,
        pick_code=None,
        duration_s=None,
        definition=None,
        uploaded_at=pack.uploaded_at,
        category=Cloud115Category.ARCHIVE.value,
        number=pack.number,
        number_from=None,
        cd=pack.cd,
        manual_number=None,
        match_key=match_key(pack.number),
        hold=False,
        excluded=False,
    )


def index_row(classifier: Classifier, pack: PackOnCloud, path: str, parent_id: str, scan_id: int) -> Cloud115File:
    """归位以后在索引里的行. 名字认不回原来的番号时, 按手动填的番号记."""
    folders = list(PurePosixPath(path).parts[1:-1])
    derived = derive(classifier, pack.name, pack.size, is_dir=False, folders=folders)
    known = derived.number is not None and match_key(derived.number) == match_key(pack.number)
    return Cloud115File(
        id=pack.remote_id,
        parent_id=parent_id,
        is_dir=False,
        name=pack.name,
        path=path,
        size=pack.size,
        sha1=pack.sha1,
        uploaded_at=pack.uploaded_at,
        category=derived.category,
        number=derived.number,
        number_from=derived.number_from,
        cd=derived.cd,
        manual_number=None if known else pack.number,
        match_key=match_key(pack.number),
        seen_scan=scan_id,
    )

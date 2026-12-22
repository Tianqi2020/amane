"""115 网盘整理的四张表 (fork 自有; 业务见 ``amane.cloud115``).

- ``cloud115_files``: 115 文件索引, 每个文件或目录一行 (根目录 id 为 ``"0"``), 由盘点写入. 不对 ``metadata`` 建外键:
  文件与影片按番号的比对键 (``match_key``) 在查询时对上, 片库里还没有的番号同样要留着.
- ``cloud115_marks``: 每个文件要一直留着的事 (归档前的位置、用户的标注). 索引行会随重新盘点、改名、改范围删掉重建, 这里不会.
- ``cloud115_scans``: 每次盘点一行; 没做完的盘点下次接着列.
- ``cloud115_ops``: 整理时对 115 做的每一步 (新建目录、移动、改名、删到回收站), 按批次 (任务 id) 撤销.
"""

from datetime import UTC, datetime
from enum import StrEnum

import sqlalchemy as sa
from sqlmodel import Field, SQLModel


def _utcnow() -> datetime:
    return datetime.now(UTC)


class Cloud115OpKind(StrEnum):
    MKDIR = "mkdir"
    MOVE = "move"
    RENAME = "rename"
    DELETE = "delete"
    """删到 115 回收站."""


class Cloud115OpReason(StrEnum):
    """一步操作出自哪类整理; 前五个与 ``cloud115.plan.Cloud115PlanKind`` 同值."""

    JUNK = "junk"
    IDENTICAL = "identical"
    ORGANIZE_LIBRARY = "organize_library"
    ORGANIZE_OTHER = "organize_other"
    ORGANIZE_UNVERIFIED = "organize_unverified"
    ORGANIZE = "organize"
    """为归档新建的文件夹."""
    EMPTY_DIR = "empty_dir"
    """整理后变空的文件夹."""


class Cloud115OpStatus(StrEnum):
    DONE = "done"
    UNDONE = "undone"
    UNDO_FAILED = "undo_failed"


class Cloud115File(SQLModel, table=True):
    __tablename__ = "cloud115_files"  # type: ignore[assignment]

    id: str = Field(primary_key=True)
    """115 的文件或目录 id."""
    parent_id: str = Field(index=True)
    is_dir: bool
    name: str
    path: str = Field(index=True)
    """从根目录算起的完整路径 (``/a/b/c.mp4``; 根目录为 ``/``), 盘点时按上级目录拼出."""
    size: int = Field(default=0, sa_type=sa.BigInteger)
    sha1: str | None = Field(default=None, index=True)
    pick_code: str | None = None
    duration_s: int | None = None
    definition: int | None = None
    """115 的清晰度档位 (见 ``cloud115.api.Entry.definition``)."""
    uploaded_at: datetime | None = None
    category: str = Field(default="other", index=True)
    """``cloud115.classify.Cloud115Category``; 规则变了会整表重算."""
    number: str | None = None
    """从文件名或上级文件夹名认出的番号."""
    number_from: str | None = None
    cd: int | None = None
    manual_number: str | None = None
    """用户手动认领的番号, 优先于 ``number``; 空串表示用户确认「这不是影片」."""
    match_key: str | None = Field(default=None, index=True)
    """生效番号的比对键 (``classify.match_key``), 与片库番号对上用."""
    hold: bool = Field(default=False, sa_column_kwargs={"server_default": sa.false()})
    """用户标了「不整理」: 整理清单不动它."""
    excluded: bool = Field(default=False, sa_column_kwargs={"server_default": sa.false()})
    """目录在「不盘点的文件夹」里: 只留这一行, 下面的内容不列."""
    seen_scan: int = Field(default=0, index=True)
    """最近一次列到它的盘点 id; 盘点做完时没列到的行删除."""
    listed_scan: int | None = None
    """目录: 哪一次盘点把它下面全部列完了."""


class Cloud115Mark(SQLModel, table=True):
    """没有要记的就没有行. ``manual_number`` / ``hold`` 在索引行上也有一份 (查询用), 索引行重建时从这里补回去."""

    __tablename__ = "cloud115_marks"  # type: ignore[assignment]

    file_id: str = Field(primary_key=True)
    """115 的文件 id: 改名、移动都不变."""
    origin: str | None = None
    """归档之前的完整路径. 来源、FC2 卖家与系列线索只写在原来的文件夹名里."""
    version: str | None = None
    """用户选的来源或破解模型 (``cloud115.versions.Versions.names``)."""
    manual_number: str | None = None
    hold: bool = Field(default=False, sa_column_kwargs={"server_default": sa.false()})
    updated_at: datetime = Field(default_factory=_utcnow)


SCAN_PAUSED = "paused"
"""用户暂停: 进度留着, 下次接着列."""
SCAN_ABANDONED = "abandoned"
"""用户中止或从头盘点: 这一次不再接着列, 下次从根目录重新列."""


class Cloud115Scan(SQLModel, table=True):
    __tablename__ = "cloud115_scans"  # type: ignore[assignment]

    id: int | None = Field(default=None, primary_key=True)
    started_at: datetime = Field(default_factory=_utcnow)
    finished_at: datetime | None = None
    dirs_listed: int = 0
    entries_seen: int = 0
    stopped: str | None = None
    """最近一次中途停下的原因类别 (``cloud115.api.StopReason``, 另有 ``SCAN_PAUSED`` / ``SCAN_ABANDONED``); 做完后清空."""
    rules_fp: str | None = None
    """写入 ``category`` 时用的分类规则指纹; 与当前规则不一致时整表重算."""

    @property
    def completed(self) -> bool:
        """整个范围都列完了. 中止的那次也有 ``finished_at`` (不再接着列), 但不算做完."""
        return self.finished_at is not None and self.stopped is None


class Cloud115Op(SQLModel, table=True):
    __tablename__ = "cloud115_ops"  # type: ignore[assignment]

    id: int | None = Field(default=None, primary_key=True)
    batch: int = Field(index=True)
    """所属批次: 执行它的 CLOUD115_APPLY 任务 id."""
    kind: str
    """``Cloud115OpKind``."""
    reason: str
    """``Cloud115OpReason``."""
    file_id: str
    name_before: str | None = None
    name_after: str | None = None
    parent_before: str | None = None
    parent_after: str | None = None
    path_before: str | None = None
    path_after: str | None = None
    size: int = Field(default=0, sa_type=sa.BigInteger)
    sha1: str | None = None
    status: str = Cloud115OpStatus.DONE.value
    """``Cloud115OpStatus``."""
    error: str | None = None
    """撤销失败的原因 (115 的错误码与提示)."""
    created_at: datetime = Field(default_factory=_utcnow)
    undone_at: datetime | None = None

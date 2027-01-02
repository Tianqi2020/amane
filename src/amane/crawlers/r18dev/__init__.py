"""r18.dev 离线 PostgreSQL 镜像: 导入 dump、只读查询、映射为 MediaMetadata."""

from .database import R18Database, R18Unavailable, is_connection_error, read_failure, report_read_failure
from .importer import R18Importer, RemoteMeta
from .mapper import to_metadata
from .repository import R18Repository, content_id_candidates

__all__ = [
    "R18Database",
    "R18Importer",
    "R18Repository",
    "R18Unavailable",  # (fork)
    "RemoteMeta",
    "content_id_candidates",
    "is_connection_error",  # (fork)
    "read_failure",
    "report_read_failure",
    "to_metadata",
]

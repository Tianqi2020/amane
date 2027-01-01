"""(fork) 115 网盘几张表的表头排序: 字段白名单与 SQL 排序子句.

口径同 ``review_sort``: 非法值 422, 空值排最后, 排序键相同时仍按该表原有的默认顺序.
整理清单与来源两张表在内存里排 (``api/cloud115_table_sort``), 字段白名单也在这里.
"""

from enum import StrEnum
from typing import Any

from sqlalchemy import case, func
from sqlmodel import col

from ..cloud115.parts import BARE_SPECIAL
from .cloud115_models import (
    Cloud115File,
    Cloud115Job,
    Cloud115JobKind,
    Cloud115JobStatus,
    Cloud115Op,
    Cloud115OpStatus,
    Cloud115Original,
    Cloud115OriginalStatus,
)
from .models import SortOrder
from .review_sort import order_clauses
from .sort_rank import enum_rank


class Cloud115FileSortField(StrEnum):
    NAME = "name"
    NUMBER = "number"
    SIZE = "size"


class Cloud115SourceSortField(StrEnum):
    FOLDER = "folder"
    FILES = "files"
    RECOGNIZED = "recognized"  # (fork, Q589)
    SOURCE = "source"
    TRANSCODED = "transcoded"


class Cloud115PlanSortField(StrEnum):
    FILE = "file"
    RESULT = "result"
    SIZE = "size"


class Cloud115BatchSortField(StrEnum):
    TIME = "time"
    CONTENT = "content"
    """这一批的操作件数."""
    STATUS = "status"
    """批里有撤销失败的按撤销失败排, 否则按状态一栏排在最前的那个徽标.

    先后照 ``Cloud115OpStatus``.
    """


class Cloud115OriginalSortField(StrEnum):
    NUMBER = "number"
    STATUS = "status"
    FOLDER = "folder"
    SIZE = "size"
    VIDEO = "video"
    """画面高度, 再时长."""
    UPDATED_AT = "updated_at"
    SHA1 = "sha1"  # (fork, Q589)
    KEY = "key"


class Cloud115JobSortField(StrEnum):
    NUMBER = "number"
    KIND = "kind"
    STATUS = "status"
    SIZE = "size"
    UPDATED_AT = "updated_at"
    PLACE = "place"  # (fork, Q589)


def file_order(sort: Cloud115FileSortField | None, order: SortOrder | None) -> list[Any]:
    columns = {
        Cloud115FileSortField.NAME: [func.lower(col(Cloud115File.name))],
        Cloud115FileSortField.NUMBER: [col(Cloud115File.match_key)],
        # 文件夹的大小记 0、界面不显示, 当空值
        Cloud115FileSortField.SIZE: [case((col(Cloud115File.is_dir).is_(False), col(Cloud115File.size)))],
    }
    default: list[Any] = [col(Cloud115File.path)]
    clauses = order_clauses(columns, sort, order, default)
    # 115 上允许同名文件, 路径不唯一: 排序时再按 id 破平, 翻页才稳定
    return clauses if sort is None else [*clauses, col(Cloud115File.id)]


def batch_order(sort: Cloud115BatchSortField | None, order: SortOrder | None) -> list[Any]:
    """按批分组查询的排序子句."""
    status = col(Cloud115Op.status)
    rank = enum_rank(status, Cloud115OpStatus)
    failed = func.count(case((status == Cloud115OpStatus.UNDO_FAILED, 1)))
    columns = {
        Cloud115BatchSortField.TIME: [func.min(col(Cloud115Op.created_at))],
        Cloud115BatchSortField.CONTENT: [func.count()],
        # 撤销失败在枚举末位, 取最大值即它
        Cloud115BatchSortField.STATUS: [case((failed > 0, func.max(rank)), else_=func.min(rank))],
    }
    return order_clauses(columns, sort, order, [col(Cloud115Op.batch).desc()])


def original_order(sort: Cloud115OriginalSortField | None, order: SortOrder | None) -> list[Any]:
    origin = col(Cloud115Original.origin)
    # 「文件夹」列显示的是原位置的上级目录: 去掉末尾不含 ``/`` 的一段, 再去掉 ``/``
    folder = func.rtrim(func.rtrim(origin, func.replace(origin, "/", "")), "/")
    part = case(  # 正片各段在前, 特典按 SP、SP1、SP2
        (col(Cloud115Original.cd) == BARE_SPECIAL, 1000),
        (col(Cloud115Original.cd) < 0, 1000 - col(Cloud115Original.cd)),
        else_=col(Cloud115Original.cd),
    )
    columns = {
        Cloud115OriginalSortField.NUMBER: [col(Cloud115Original.match_key), part],
        Cloud115OriginalSortField.STATUS: [enum_rank(col(Cloud115Original.status), Cloud115OriginalStatus)],
        Cloud115OriginalSortField.FOLDER: [func.lower(folder)],
        Cloud115OriginalSortField.SIZE: [col(Cloud115Original.size)],
        Cloud115OriginalSortField.VIDEO: [col(Cloud115Original.height), col(Cloud115Original.duration_s)],
        Cloud115OriginalSortField.UPDATED_AT: [col(Cloud115Original.updated_at)],
        # (fork, Q589) 与单元格同一取值: 新包的 SHA-1, 没有就是旧文件第一卷的
        Cloud115OriginalSortField.SHA1: [
            func.coalesce(
                col(Cloud115Original.pack_sha1), func.json_extract(col(Cloud115Original.sources), "$[0].sha1")
            )
        ],
        Cloud115OriginalSortField.KEY: [col(Cloud115Original.key_id)],
    }
    default = [col(Cloud115Original.match_key), part, col(Cloud115Original.id)]
    return order_clauses(columns, sort, order, default)


def job_order(sort: Cloud115JobSortField | None, order: SortOrder | None) -> list[Any]:
    size = col(Cloud115Job.size)
    columns = {
        Cloud115JobSortField.NUMBER: [col(Cloud115Job.match_key)],
        Cloud115JobSortField.KIND: [enum_rank(col(Cloud115Job.kind), Cloud115JobKind)],
        Cloud115JobSortField.STATUS: [enum_rank(col(Cloud115Job.status), Cloud115JobStatus)],
        # 0 = 还不知道, 单元格是空的
        Cloud115JobSortField.SIZE: [case((size > 0, size))],
        Cloud115JobSortField.UPDATED_AT: [col(Cloud115Job.updated_at)],
        # (fork, Q589) 单元格显示各文件的上级目录: 按第一个文件的路径排
        Cloud115JobSortField.PLACE: [
            func.lower(
                func.coalesce(
                    func.json_extract(col(Cloud115Job.plan), "$.cloud_files[0].path"),
                    func.json_extract(col(Cloud115Job.plan), "$.files[0].cloud_path"),
                    func.json_extract(col(Cloud115Job.plan), "$.files[0].local_path"),
                )
            )
        ],
    }
    default: list[Any] = [
        case((col(Cloud115Job.status) == Cloud115JobStatus.WORKING, 0), else_=1),
        col(Cloud115Job.updated_at).desc(),
        col(Cloud115Job.id).desc(),
    ]
    return order_clauses(columns, sort, order, default)

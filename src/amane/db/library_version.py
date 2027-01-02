"""(fork) 影片与出演关系的「改过几次」计数: 全库重算时按它缓存整表读取, 提交了改动就作废.

只认经 ORM 会话的写入 (逐行 flush 与会话里执行的批量语句); 提交后才加一, 未提交时别的会话读到的旧数据不会记在新版本上.
"""

from __future__ import annotations

from typing import Any

from sqlalchemy import event
from sqlalchemy.orm import ORMExecuteState, Session, object_session

from .models import Actor, Metadata, MetadataActor

__all__ = ["library_version"]

_DIRTY = "library_dirty"
_TABLES = frozenset(str(m.__tablename__) for m in (Actor, Metadata, MetadataActor))
_version = 0


def library_version() -> int:
    return _version


def _mark(_mapper: Any, _connection: Any, target: Any) -> None:
    if (session := object_session(target)) is not None:
        session.info[_DIRTY] = True


for _model in (Metadata, MetadataActor):
    for _name in ("after_insert", "after_update", "after_delete"):
        event.listen(_model, _name, _mark)
event.listen(Actor, "after_delete", _mark)  # 级联删掉出演关系


@event.listens_for(Session, "do_orm_execute")
def _bulk(state: ORMExecuteState) -> None:
    if state.is_insert or state.is_update or state.is_delete:
        table = getattr(state.statement, "table", None)
        if getattr(table, "name", None) in _TABLES:
            state.session.info[_DIRTY] = True


@event.listens_for(Session, "after_commit")
def _committed(session: Session) -> None:
    global _version  # noqa: PLW0603 进程级版本号, 由会话提交事件自增
    if session.in_nested_transaction():  # 释放保存点也派发这个事件: 那时还没提交, 标记留给外层
        return
    if session.info.pop(_DIRTY, False):
        _version += 1

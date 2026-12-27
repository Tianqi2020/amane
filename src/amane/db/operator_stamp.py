"""(fork) 落库时记操作者 (``amane.operator_context``). 除批量 ``insert`` 外都在这里做, 写入点不各自处理.

- ``operator`` 列: 经接口写入或改动时是操作者; 程序自己改了结论列 (``_DECIDING``) 时清空, 免得算到上一个人头上.
- 原来写 ``user`` / ``manual`` 的列 (``_NAMED``): 新增行换成操作者, 没有请求上下文时保持原值.

按表名认模型, 不导入模型. 批量 ``update`` 语句经 ``do_orm_execute`` 补上; 批量 ``insert`` 监听不到行,
写入点要自己带 ``operator`` (现在只有建任务, 见 ``db/repos/tasks.py``), ``tests/db/test_operator_stamp.py`` 守着.
"""

from typing import Any, Final

from sqlalchemy import event, inspect
from sqlalchemy.orm import Mapper, ORMExecuteState, Session

from .. import operator_context

_DECIDING: Final[dict[str, frozenset[str]]] = {
    "facet_rules": frozenset({"action", "target_name", "origin"}),
    "genre_mappings": frozenset({"action", "code", "keep_name", "origin"}),
    "tag_translations": frozenset({"translated", "manual"}),
    "facet_dedup_reviews": frozenset({"status", "decided_canonical"}),
    "processing_holds": frozenset({"reason"}),
    "identity_reviews": frozenset({"status", "resolution"}),
    "image_reviews": frozenset({"status", "resolution", "chosen_url"}),
    "nfo_field_reviews": frozenset({"status", "choice"}),
    "actor_field_reviews": frozenset({"status", "resolution"}),
    "tasks": frozenset(),
}
"""带 ``operator`` 列的表 → 它的结论列. ``tasks`` 只在建任务时记."""

_NAMED: Final[dict[str, str]] = {
    "undo_records": "origin",
    "actor_corrections": "applied_by",
    "unmask_decisions": "decided_by",
    "unmask_word_decisions": "decided_by",
}


def _on_insert(_mapper: Mapper[Any], _connection: Any, target: Any) -> None:
    table = getattr(target, "__tablename__", "")
    if table in _DECIDING:
        if target.operator is None:
            target.operator = operator_context.current_operator()
    elif column := _NAMED.get(table):
        setattr(target, column, operator_context.or_current(getattr(target, column)))


def _on_update(mapper: Mapper[Any], _connection: Any, target: Any) -> None:
    table = getattr(target, "__tablename__", "")
    if table not in _DECIDING or table == "tasks":
        return
    state = inspect(target)
    changed = {attr.key for attr in mapper.column_attrs if state.attrs[attr.key].history.has_changes()}
    if not changed:
        return
    operator = operator_context.current_operator()
    if table == "processing_holds" and "released_at" in changed:
        target.release_operator = operator
    elif operator is not None:
        target.operator = operator
    elif changed & _DECIDING[table]:
        target.operator = None


def _on_orm_execute(state: ORMExecuteState) -> None:
    if not state.is_update:
        return
    statement: Any = state.statement
    table = getattr(getattr(statement, "table", None), "name", None)
    if table not in _DECIDING or table == "tasks":
        return
    changed = {getattr(key, "key", str(key)) for key in getattr(statement, "_values", None) or {}}
    operator = operator_context.current_operator()
    if table == "processing_holds" and "released_at" in changed:
        state.statement = statement.values(release_operator=operator)
    elif operator is not None:
        state.statement = statement.values(operator=operator)
    elif changed & _DECIDING[table]:
        state.statement = statement.values(operator=None)


_installed = False


def install() -> None:
    """注册监听 (进程内一次)."""
    global _installed
    if _installed:
        return
    event.listen(Mapper, "before_insert", _on_insert)
    event.listen(Mapper, "before_update", _on_update)
    event.listen(Session, "do_orm_execute", _on_orm_execute)
    _installed = True

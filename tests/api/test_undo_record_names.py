"""(fork) 修改记录里露出来的表名、列名、状态码, 界面两种语言都要有名字."""

import json
import re
from pathlib import Path

import pytest
from sqlmodel import SQLModel

import amane.db.repository  # noqa: F401 - 登记全部表
from amane.undo.rows import referencing

_ROOT = Path(__file__).resolve().parents[2]

# 不是用字面量写进 ``capture`` 的: 分类实体表、审核表、改名与合并直接记的表.
_DYNAMIC = """actors actor_aliases actor_identity_records actor_field_reviews actor_trusted_sites tags directors
studios publishers series user_tags metadata metadata_tags nfo_field_reviews image_reviews identity_reviews
facet_dedup_reviews localized_names pinned_source_urls series_catalogs tag_translations resources task_groups
metadata_release_versions""".split()  # noqa: SIM905


def _undoable_tables() -> set[str]:
    """会出现在撤销留档里的表: 代码里记的那些, 连同逐层引用它们的子表."""
    todo = list(_DYNAMIC)
    for source in (_ROOT / "src" / "amane").rglob("*.py"):
        text = source.read_text(encoding="utf-8")
        todo += re.findall(r'capture(?:_rows|_deleted)?\(\s*"(\w+)"', text)
        todo += re.findall(r'"t": "(\w+)"', text)
    found: set[str] = set()
    while todo:
        name = todo.pop()
        if name in SQLModel.metadata.tables and name not in found:
            found.add(name)
            todo += [child for child, _ in referencing(name)]
    return found


@pytest.mark.parametrize("language", ["zh-CN", "en"])
def test_every_undoable_table_column_and_state_has_a_name(language: str) -> None:
    path = _ROOT / "web" / "src" / "i18n" / "locales" / language / "undo.json"
    names = json.loads(path.read_text(encoding="utf-8"))
    tables = _undoable_tables()
    assert {"metadata", "studios", "compilation_links", "movie_compilations"} <= tables
    columns = [c for t in tables for c in SQLModel.metadata.tables[t].columns]
    states = {value for c in columns for value in getattr(c.type, "enums", ())}
    assert sorted(tables - set(names["tables"])) == []
    assert sorted({c.name for c in columns} - set(names["columns"])) == []
    assert sorted(states - set(names["values"])) == []

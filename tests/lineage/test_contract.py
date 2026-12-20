"""第二层契约: Metadata 的每个值列都登记了来源记录方式; 写库的函数都声明了范围; 守卫在范围外报错."""

import ast
import re
from collections.abc import AsyncGenerator
from pathlib import Path

import pytest
import pytest_asyncio
from sqlalchemy import inspect as sa_inspect

from amane.db.models import Metadata
from amane.db.repository import Repository
from amane.lineage import fields as lineage_fields
from amane.lineage import guard, runtime
from amane.lineage.store import LineageStore

SRC = Path(__file__).resolve().parents[2] / "src" / "amane"


def test_every_metadata_column_is_registered_or_exempt() -> None:
    """新增值列没有在 ``lineage.fields`` 登记 (RECORDED) 或写明豁免理由 (EXEMPT), 这里就失败."""
    columns = {c.key for c in sa_inspect(Metadata).mapper.column_attrs}
    registered = lineage_fields.RECORDED | set(lineage_fields.EXEMPT)
    assert columns - registered == set(), f"这些列没有登记第二层记录方式: {sorted(columns - registered)}"
    assert registered - columns == set(), f"登记了不存在的列: {sorted(registered - columns)}"
    assert not (lineage_fields.RECORDED & set(lineage_fields.EXEMPT))


def _enclosing_functions(tree: ast.AST) -> dict[int, ast.AsyncFunctionDef | ast.FunctionDef]:
    out: dict[int, ast.AsyncFunctionDef | ast.FunctionDef] = {}
    for node in ast.walk(tree):
        if isinstance(node, ast.AsyncFunctionDef | ast.FunctionDef):
            for child in ast.walk(node):
                if hasattr(child, "lineno"):
                    out[child.lineno] = node  # 最内层的函数最后写入
    return out


#: 写 Metadata 值列、却由调用方的范围覆盖或不属于值的函数 (写明理由).
_ALLOWED_UNSCOPED = {
    "set_lineage_judgment": "只写第二层指针",
    "_recompute_rating": "综合评分是派生值, 随它的输入一起记",
}


_WRITE_CALLS = {"update", "insert", "sqla_update", "sqla_insert", "bulk_update_mappings", "bulk_insert_mappings"}
_SQL_WRITE = re.compile(r"\b(UPDATE|INSERT\s+(?:OR\s+\w+\s+)?INTO|REPLACE\s+INTO)\s+[\"`]?metadata\b", re.IGNORECASE)


def _targets_metadata(node: ast.expr) -> bool:
    """``Metadata`` 或 ``Metadata.__table__`` / ``Metadata.__table__.c...`` (核心语句写表的几种写法)."""
    if isinstance(node, ast.Name):
        return node.id == "Metadata"
    if isinstance(node, ast.Attribute):
        return _targets_metadata(node.value)
    return False


def _metadata_write_sites(tree: ast.AST) -> list[tuple[int, str]]:
    """源码里写 Metadata 表的语句: ``update(Metadata)`` / ``insert(Metadata)`` / ``...__table__`` / ``bulk_*_mappings(Metadata, ...)`` /
    手写 SQL 文本 (``UPDATE metadata`` / ``INSERT INTO metadata``). ``.values(...)`` 只能接在 update / insert 之后, 随它们一起被覆盖."""
    sites: list[tuple[int, str]] = []
    for node in ast.walk(tree):
        if isinstance(node, ast.Call):
            name = getattr(node.func, "id", getattr(node.func, "attr", None))
            if name in _WRITE_CALLS and node.args and _targets_metadata(node.args[0]):
                sites.append((node.lineno, f"{name}(Metadata)"))
        elif isinstance(node, ast.Constant) and isinstance(node.value, str) and _SQL_WRITE.search(node.value):
            sites.append((node.lineno, "SQL text"))
    return sites


def test_scanner_recognizes_every_core_write_form() -> None:
    """静态扫描自己的覆盖: 下面这些写法都要被认出来 (扫描漏认就等于守卫有盲区)."""
    code = """
update(Metadata).where(x).values(a=1)
insert(Metadata).values(a=1)
sqla_update(Metadata.__table__).values(a=1)
session.bulk_update_mappings(Metadata, rows)
session.bulk_insert_mappings(Metadata, rows)
conn.execute(text("UPDATE metadata SET title = :t"))
conn.exec_driver_sql("insert into metadata (number) values (?)", rows)
update(Other).values(a=1)
"""
    kinds = [kind for _line, kind in _metadata_write_sites(ast.parse(code))]
    assert sorted(kinds) == sorted(
        [
            "update(Metadata)",
            "insert(Metadata)",
            "sqla_update(Metadata)",
            "bulk_update_mappings(Metadata)",
            "bulk_insert_mappings(Metadata)",
            "SQL text",
            "SQL text",
        ]
    )


def test_functions_that_write_metadata_declare_a_lineage_scope() -> None:
    """静态扫描: 源码里用核心语句 / 批量接口 / 手写 SQL 写 Metadata 表的函数必须带 ``lineage_entry`` 装饰器 (或在白名单里写明理由).

    核心语句的批量写 (executemany) 不走 ORM 的 ``before_update``, 动态守卫只能看到 ``update(Metadata)`` 经 ORM 会话执行的那一种; 其余写法
    (``insert(...).values(...)``、``...__table__``、``bulk_*_mappings``、连接上直接执行的 SQL) 靠这条静态检查兜底. 新建条目的 ORM 写法见下一条测试.
    """
    offenders: list[str] = []
    for path in sorted(SRC.rglob("*.py")):
        if "migrations" in path.parts or "lineage" in path.parts:
            continue
        text = path.read_text(encoding="utf-8")
        tree = ast.parse(text)
        sites = _metadata_write_sites(tree)
        if not sites:
            continue
        owner = _enclosing_functions(tree)
        lines = text.splitlines()
        for lineno, kind in sites:
            func = owner.get(lineno)
            if func is None:
                offenders.append(f"{path.name}:{lineno} {kind}")
                continue
            decorated = any("lineage_entry" in ast.unparse(d) for d in func.decorator_list)
            unscoped = not decorated and func.name not in _ALLOWED_UNSCOPED and "rating" not in lines[lineno - 1]
            # 内层辅助函数: 同文件里所有调用者都带范围就算覆盖
            if unscoped and not _covered_by_callers(path, func.name):
                offenders.append(f"{path.name}:{lineno} {func.name} {kind}")
    assert offenders == [], f"这些写 Metadata 表的函数没有声明 lineage_entry: {offenders}"


def test_only_upsert_metadata_creates_entries() -> None:
    """新建条目的唯一入口是 ``upsert_metadata`` (带 ``lineage_entry``); 守卫不拦 ORM 插入, 靠这条静态检查兜底."""
    import re

    pattern = re.compile(r"(?<![A-Za-z])Metadata\(")
    hits = []
    for path in sorted(SRC.rglob("*.py")):
        if "migrations" in path.parts or path.name == "models.py":
            continue
        for lineno, line in enumerate(path.read_text(encoding="utf-8").splitlines(), start=1):
            if pattern.search(line) and "class " not in line and not line.lstrip().startswith(("#", '"', "`")):
                hits.append(f"{path.relative_to(SRC).as_posix()}:{lineno}")
    # (fork) 名称中文版给 NFO 写盘造的临时副本 (``nfo_view``) 不进会话, 不是新条目.
    transient = ("localized_names/nfo.py",)
    assert all(h.startswith("db/repos/metadata.py") or h.startswith(transient) for h in hits), hits


def _covered_by_callers(path: Path, name: str) -> bool:
    """同文件里所有调用者都带 ``lineage_entry`` 才算被覆盖."""
    tree = ast.parse(path.read_text(encoding="utf-8"))
    callers = []
    for node in ast.walk(tree):
        if isinstance(node, ast.AsyncFunctionDef | ast.FunctionDef):
            for child in ast.walk(node):
                if isinstance(child, ast.Call) and getattr(child.func, "id", getattr(child.func, "attr", None)) == name:
                    callers.append(node)
                    break
    return bool(callers) and all(any("lineage_entry" in ast.unparse(d) for d in c.decorator_list) for c in callers)


@pytest_asyncio.fixture
async def store(tmp_path: Path) -> AsyncGenerator[LineageStore]:
    s = LineageStore(tmp_path / "lineage.db")
    runtime.set_store(s)
    yield s
    runtime.set_store(None)
    await s.close()


@pytest.mark.asyncio
async def test_value_write_outside_a_scope_is_refused(repo: Repository) -> None:
    meta = await repo.upsert_metadata(number="GRD-001", title="a")  # 仓库入口自带范围
    assert meta.id is not None
    async with repo._write_session() as session:  # 绕过仓库入口直接改值列
        row = await session.get(Metadata, meta.id)
        assert row is not None
        row.title = "sneaky"
        session.add(row)
        with pytest.raises(guard.LineageViolation):
            await session.commit()


@pytest.mark.asyncio
async def test_repository_writes_leave_a_second_layer_record(repo: Repository, store: LineageStore) -> None:
    meta = await repo.upsert_metadata(number="GRD-002", title="a", tags=["x", "y"])
    assert meta.id is not None
    rows = await store.rows("field_values", {"number": "GRD-002", "field": "tags"})
    assert [r["origin"] for r in rows] == ["upsert", "upsert"]
    await repo.upsert_metadata(number="GRD-002", tags=["z"])
    rows = await store.rows("field_values", {"number": "GRD-002", "field": "tags"})
    assert len(rows) == 1
    history = await store.rows("field_values", {"number": "GRD-002", "field": "tags"}, current=False)
    assert len(history) == 3  # 取代的旧行仍在


@pytest.mark.asyncio
async def test_manual_edit_records_user_and_the_value_before(repo: Repository, store: LineageStore) -> None:
    from amane.db.repo_types import WriteMode

    meta = await repo.upsert_metadata(number="GRD-003", title="旧标题")
    assert meta.id is not None
    await repo.update_metadata(meta.id, mode=WriteMode.MANUAL, title="新标题")
    [row] = await store.rows("field_values", {"number": "GRD-003", "field": "title"})
    assert (row["decided_by"], row["origin"], row["value"], row["before_value"]) == (
        "user",
        "update_metadata",
        '"新标题"',
        '"旧标题"',
    )


@pytest.mark.asyncio
async def test_facet_rename_records_user_and_the_name_before(repo: Repository, store: LineageStore) -> None:
    from amane.db.models import FacetKind

    meta = await repo.upsert_metadata(number="GRD-004", studio="旧片商")
    assert meta.id is not None
    facets, _total = await repo.list_facets(FacetKind.STUDIO)
    item = next(f for f in facets if f.name == "旧片商")
    await repo.rename_facet(FacetKind.STUDIO, item.id, "新片商")
    [row] = await store.rows("field_values", {"number": "GRD-004", "field": "studio"})
    assert (row["decided_by"], row["origin"], row["value"], row["before_value"]) == (
        "user",
        "facet_rename",
        '"新片商"',
        '"旧片商"',
    )

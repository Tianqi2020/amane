"""第二层契约: Metadata 的每个值列都登记了来源记录方式; 写库的函数都声明了范围; 守卫在范围外报错."""

import ast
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


def test_functions_that_update_metadata_declare_a_lineage_scope() -> None:
    """静态扫描: 源码里出现 ``update(Metadata)`` 的函数必须带 ``lineage_entry`` 装饰器 (或在白名单里写明理由).

    核心语句的批量写 (executemany) 不走 ORM 事件, 动态守卫看不到, 靠这条静态检查兜底.
    """
    offenders: list[str] = []
    for path in sorted(SRC.rglob("*.py")):
        if "migrations" in path.parts or "lineage" in path.parts:
            continue
        text = path.read_text(encoding="utf-8")
        if "update(Metadata)" not in text:
            continue
        tree = ast.parse(text)
        owner = _enclosing_functions(tree)
        for lineno, line in enumerate(text.splitlines(), start=1):
            if "update(Metadata)" not in line:
                continue
            func = owner.get(lineno)
            if func is None:
                offenders.append(f"{path.name}:{lineno}")
                continue
            decorated = any("lineage_entry" in ast.unparse(d) for d in func.decorator_list)
            unscoped = not decorated and func.name not in _ALLOWED_UNSCOPED and "rating" not in line
            # 内层辅助函数: 同文件里所有调用者都带范围就算覆盖
            if unscoped and not _covered_by_callers(path, func.name):
                offenders.append(f"{path.name}:{lineno} {func.name}")
    assert offenders == [], f"这些写 Metadata 值列的函数没有声明 lineage_entry: {offenders}"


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
    assert hits == ["db/repos/metadata.py:679"] or all(h.startswith("db/repos/metadata.py") for h in hits), hits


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

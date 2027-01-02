"""(fork, Q484) 迁移降级守卫: 空的 downgrade 必须交代清楚退不回时怎么办.

合并点本来没有要退的内容, 不在此列. fork 的迁移在函数的说明文字里写明用哪份备份退回; 上游的迁移文件不改,
在下面登记, 并在 docs/dev/database.md「alembic 降级」里写明. 同步上游带来新的空 downgrade 时本测试会失败, 照此补登记.
"""

from __future__ import annotations

import ast
from pathlib import Path

ROOT = Path(__file__).resolve().parents[2]
VERSIONS = ROOT / "src/amane/db/migrations/versions"
UPSTREAM_IRREVERSIBLE = {
    "0980003004e2",
    "136fd7914700",
    "140a67ab3526",
    "1f050b272f7d",
    "4e95bf93b0c6",
    "56fe451426ef",
    "6940e4cf8a80",
    "8dbd0fa0905e",
    "a2e19df6190f",
    "c1334030b9f1",
    "dc04a8ae624e",
    "e06def65f72a",
    "e23ae9ca4a36",
    "ea2ffb776110",
}


def _empty_downgrades() -> dict[str, str]:
    """版本号 → 空 downgrade 的说明文字 (没有则空串); 合并点不算."""
    found: dict[str, str] = {}
    for path in VERSIONS.glob("*.py"):
        tree = ast.parse(path.read_text(encoding="utf-8"))
        values = {
            target.id: node.value
            for node in tree.body
            if isinstance(node, ast.Assign | ast.AnnAssign)
            for target in (node.targets if isinstance(node, ast.Assign) else [node.target])
            if isinstance(target, ast.Name) and node.value is not None
        }
        if isinstance(values["down_revision"], ast.Tuple):
            continue
        downgrade = next(n for n in tree.body if isinstance(n, ast.FunctionDef) and n.name == "downgrade")
        doc = ast.get_docstring(downgrade) or ""
        rest = downgrade.body[1:] if doc else downgrade.body
        if all(isinstance(n, ast.Pass) for n in rest):
            found[ast.literal_eval(values["revision"])] = doc
    return found


def test_empty_downgrades_say_how_to_go_back() -> None:
    silent = [rev for rev, doc in _empty_downgrades().items() if rev not in UPSTREAM_IRREVERSIBLE and "备份" not in doc]
    assert not silent, f"空的 downgrade 没写明用哪份备份退回: {sorted(silent)}"


def test_upstream_list_is_current_and_documented() -> None:
    assert UPSTREAM_IRREVERSIBLE <= set(_empty_downgrades())
    text = (ROOT / "docs/dev/database.md").read_text(encoding="utf-8")
    section = text.split("### alembic 降级", 1)[1].split("\n## ", 1)[0]
    assert "升级前备份" in section and "pre-migrate" in section
    names = [next(VERSIONS.glob(f"{rev}_*.py")).stem.split("_", 1)[1] for rev in UPSTREAM_IRREVERSIBLE]
    patterns = [word.strip("*") for word in section.split("`")[1::2]]
    missing = [name for name in names if not any(name.startswith(p) or p.startswith(name) for p in patterns if p)]
    assert not missing, f"database.md 没提到: {missing}"

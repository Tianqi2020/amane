"""(fork, Q369) 通用检查: 协程里不直接调用整张解码 / 编码 / 逐像素比对的同步图片函数 (要经线程), 免得卡住事件循环."""

from __future__ import annotations

import ast
from collections.abc import Iterator
from pathlib import Path

import amane

_PIXEL_WORK = frozenset(
    {
        "apply_cover_watermarks",
        "apply_cover_watermarks_from_info",
        "carries_stamp",
        "compare_covers",
        "content_defect",
        "crop_box",
        "crop_from_cover",
        "crop_padded_front",
        "crop_poster",
        "has_watermark",
        "is_watermarked_copy",
        "quick_defect",
        "read_cover",
        "same_front",
        "same_picture",
        "stamp_score",
    }
)


def _direct_calls(function: ast.AsyncFunctionDef) -> Iterator[ast.Call]:
    """协程自己执行的调用: 不进嵌套的同步函数 / lambda (它们交给线程跑)."""
    stack: list[ast.AST] = list(function.body)
    while stack:
        node = stack.pop()
        if isinstance(node, ast.FunctionDef | ast.AsyncFunctionDef | ast.Lambda | ast.ClassDef):
            continue
        if isinstance(node, ast.Call):
            yield node
        stack.extend(ast.iter_child_nodes(node))


def test_coroutines_do_not_process_pixels_on_the_event_loop() -> None:
    root = Path(amane.__file__).parent
    found: list[str] = []
    for path in sorted(root.rglob("*.py")):
        for node in ast.walk(ast.parse(path.read_text(encoding="utf-8"))):
            if not isinstance(node, ast.AsyncFunctionDef):
                continue
            for call in _direct_calls(node):
                func = call.func
                name = func.id if isinstance(func, ast.Name) else getattr(func, "attr", None)
                if name in _PIXEL_WORK:
                    found.append(f"{path.relative_to(root).as_posix()}:{call.lineno} {node.name} -> {name}")
    assert found == []

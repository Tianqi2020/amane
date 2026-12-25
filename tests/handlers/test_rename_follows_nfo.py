"""(fork) 会改影片里名字 (演员 / 标签 / 系列 / 片商 / 导演) 的代码, 改完要让已写出的 NFO 跟上: 排同步或标「需要重写」."""

import ast
from pathlib import Path

import amane

SRC = Path(amane.__file__).parent

MUTATORS = {
    "merge_facet_group",
    "merge_facets",
    "merge_facets_change",
    "move_library_tag",
    "rename_actor_with_review",
    "rename_facet",
    "rename_facet_change",
    "restore_tag_translation",
    "set_tag_translation",
    "split_actor",
    "undo_facet_group",
}
FOLLOWS = {"follow_nfo", "_follow_nfo", "mark_nfo_stale", "submit_change_sync", "submit_rename_sync"}

#: 不需要 (或由别处负责) 跟进的函数, 写明理由.
EXCEPTIONS = {
    # 撤销合并: 撤销路径的 NFO 跟进另行处理 (见撤销模块), 这里只记着.
    "api/routes/facet_dedup_reviews.py::undo_facet_dedup_review",
    "api/routes/review_rejudge.py::_undo_entry",
    # 这三个只攒改动, 由任务末尾统一 ``submit_rename_sync`` / ``mark_nfo_stale``.
    "handlers/tag_translate_leftover.py::_apply_canonical",
    "handlers/tag_translate_leftover.py::_apply",
    "handlers/tag_translate_leftover.py::_follow_table",
    "handlers/tag_translation_repair.py::_move",
}


def _calls(node: ast.AST) -> set[str]:
    return {
        c.func.attr if isinstance(c.func, ast.Attribute) else getattr(c.func, "id", "")
        for c in ast.walk(node)
        if isinstance(c, ast.Call)
    }


def test_every_rename_path_follows_nfo() -> None:
    seen: set[str] = set()
    missing: list[str] = []
    for path in SRC.rglob("*.py"):
        rel = path.relative_to(SRC).as_posix()
        if rel.startswith("db/"):  # 仓储层只改库, 由调用方跟进
            continue
        for node in ast.walk(ast.parse(path.read_text(encoding="utf-8"))):
            if not isinstance(node, (ast.FunctionDef, ast.AsyncFunctionDef)):
                continue
            calls = _calls(node)
            if not calls & MUTATORS:
                continue
            key = f"{rel}::{node.name}"
            seen.add(key)
            if not calls & FOLLOWS and key not in EXCEPTIONS:
                missing.append(key)
    assert len(seen) > 15
    assert missing == []
    assert seen >= EXCEPTIONS

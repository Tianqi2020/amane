"""刮削管线里直接调用的仓库方法, 不是读前缀的, 要么登记为只读 (``READ_METHODS``), 要么是已知会写、并在沙盒外才调用的方法.

来由: PR 267 新加的 ``actor_gender_confirmed_names`` 没登记, 全库离线重算 N 部里 N 部因此失败.
"""

import re
from pathlib import Path

from amane.handlers.scrape_sandbox import READ_METHODS, READ_PREFIXES

SRC = Path(__file__).resolve().parents[2] / "src" / "amane"
FILES = ("handlers/scrape.py", "handlers/file_witness.py", "aggregate/engine.py", "handlers/conflict_rules.py")

# 会写库的方法: 刮削处理器在沙盒里跳过它们 (由 test_scrape_sandbox_contract 保证挂了保护)
KNOWN_WRITERS = {
    "add_actor_alias_row",
    "add_pending_facet_dedup",
    "clear_stale_field_reviews",
    "mark_raw_stale",
    "record_unmask",
    "release_stale_locks",
    "reopen_identity",
    "replace_costar_records",
    "record_actor_site_ids",
    "replace_image_reviews",
    "replace_nfo_reviews",
    "resolve_duplicate",
    "set_lineage_judgment",
    "sync_rule_reviews",
    "upsert_metadata",
}


def test_every_repo_call_is_registered_as_read_or_known_writer() -> None:
    called: set[str] = set()
    for rel in FILES:
        text = (SRC / rel).read_text(encoding="utf-8")
        called |= set(re.findall(r"(?:self\._repo|repo)\.([a-z_]+)\(", text))
    unregistered = sorted(
        name
        for name in called
        if not name.startswith(READ_PREFIXES) and name not in READ_METHODS and name not in KNOWN_WRITERS
    )
    assert unregistered == [], (
        f"新的仓库调用要登记: 只读的进 READ_METHODS, 会写的进 KNOWN_WRITERS 并挂沙盒保护: {unregistered}"
    )

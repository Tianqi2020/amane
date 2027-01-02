"""(fork) 程序里能删到影片、媒体文件、演员这三张表的地方都要归类: 备份按条目比, 没登记的删除会被当成数据无故不见.

新加了删除语句这里就会红: 删的是这三张表就先调 ``db/removal_log`` 里的 ``record_*``, 标 ``RECORDS``; 删别的表标 ``OTHER``.
删的是分类条目 (演员 / 导演 / 标签 / 片商 / 发行商 / 系列 / 用户标签) 的, 另在 ``FACET_DELETE_SITES`` 写明修改记录由谁记 (台账 Q290).
"""

from __future__ import annotations

import ast
import re
from collections import Counter
from pathlib import Path

import amane

ROOT = Path(amane.__file__).parent
TRACKED = frozenset({"Metadata", "MediaFile", "Actor"})
FACET_MODELS = frozenset({"Actor", "Director", "Tag", "Studio", "Publisher", "Series", "UserTag"})
FACET_SQL = re.compile(r"\s*DELETE FROM (actors|directors|tags|studios|publishers|series|user_tags)\b")
RECORDS = "records"
"""删这三张表的行, 函数里登记了."""
OTHER = "other"
"""删的是别的表 (或别的库)."""

SITES: dict[tuple[str, str], tuple[int, str]] = {
    ("cloud115/guard.py", "delete"): (1, OTHER),  # 115 接口的删除, 不是数据库语句
    ("cloud115/staging.py", "delete_staging_orphans"): (1, OTHER),  # (fork, Q511) 115 接口的删除, 不是数据库语句
    ("compilation/sound/store.py", "answered"): (1, OTHER),
    ("compilation/sound/store.py", "ask"): (2, OTHER),
    ("compilation/sound/store.py", "judged"): (1, OTHER),
    ("compilation/sound/store.py", "put_print"): (2, OTHER),
    ("compilation/store.py", "_db"): (1, OTHER),
    ("db/embeddings.py", "clear"): (1, OTHER),
    ("db/embeddings.py", "delete_keys"): (1, OTHER),
    ("db/embeddings.py", "delete_metadata"): (1, OTHER),
    ("db/repos/actor_field_reviews.py", "apply_corrections_in_session"): (2, OTHER),
    ("db/repos/actor_field_reviews.py", "replace_actor_identity_records"): (1, OTHER),
    ("db/repos/actor_merge_archive.py", "restore_actor_source"): (1, OTHER),
    ("db/repos/actor_overview.py", "drop_unused_tagline_translation"): (1, OTHER),
    ("db/repos/actor_protections.py", "move_actor_protections"): (1, OTHER),
    ("db/repos/actor_protections.py", "return_actor_protections"): (1, OTHER),
    ("db/repos/actor_split.py", "revert_split_in_session"): (2, RECORDS),
    ("db/repos/actor_split.py", "split_actor"): (3, OTHER),
    ("db/repos/alias_reassign.py", "apply_alias_reassign"): (2, OTHER),
    ("db/repos/alias_reassign.py", "revert_alias_films_in_session"): (2, OTHER),
    ("db/repos/actor_trust.py", "untrust_actor_site"): (1, OTHER),
    ("db/repos/actor_unmerge.py", "_move_film"): (1, OTHER),
    ("db/repos/actor_unmerge.py", "revert_relink_in_session"): (1, OTHER),
    ("db/repos/agent.py", "delete_agent_session"): (2, OTHER),
    ("db/repos/javlibrary_diff.py", "watch_marks_clear_javlibrary"): (1, OTHER),
    ("db/repos/javlibrary_diff.py", "watch_marks_set_emby"): (1, OTHER),
    ("db/repos/agent.py", "delete_saved_queries"): (1, OTHER),
    ("db/repos/cloud115.py", "cloud115_drop_dir"): (1, OTHER),
    ("db/repos/cloud115.py", "cloud115_drop_op"): (1, OTHER),
    ("db/repos/cloud115.py", "cloud115_index_remove"): (1, OTHER),
    ("db/repos/cloud115_originals.py", "cloud115_sync_originals"): (1, OTHER),
    ("db/repos/compilations.py", "_refresh_summary"): (1, OTHER),
    ("db/repos/compilations.py", "edit_compilation"): (1, OTHER),
    ("db/repos/facet_dedup_reviews.py", "_restore_named_entities"): (1, RECORDS),
    ("db/repos/facet_dedup_reviews.py", "replace_pending_facet_dedup"): (1, OTHER),
    ("db/repos/facet_helpers.py", "_align_link_positions"): (1, OTHER),
    ("db/repos/facet_helpers.py", "_apply_user_tags"): (1, OTHER),
    ("db/repos/facet_helpers.py", "_merge_user_tag_facets"): (1, OTHER),
    ("db/repos/facet_helpers.py", "_move_links_for_target_tag"): (1, OTHER),
    ("db/repos/facet_helpers.py", "_move_links_to_target"): (1, OTHER),
    ("db/repos/facet_helpers.py", "_rebuild_link_projections"): (1, OTHER),
    ("db/repos/facet_helpers.py", "_strip_names_from_link_metadata"): (1, OTHER),
    ("db/repos/facet_helpers.py", "_upsert_alias"): (2, OTHER),
    ("db/repos/facet_helpers.py", "cascade_delete_metadata"): (1, RECORDS),
    ("db/repos/facet_helpers.py", "delete_link_facets"): (2, RECORDS),
    ("db/repos/facet_helpers.py", "delete_scalar_facets"): (1, OTHER),
    ("db/repos/facet_helpers.py", "merge_link_facets"): (1, RECORDS),
    ("db/repos/facet_helpers.py", "merge_scalar_facets"): (1, OTHER),
    ("db/repos/facet_helpers.py", "move_actor_user_tag_links"): (1, OTHER),
    ("db/repos/facet_helpers.py", "revert_rule_changes"): (1, OTHER),
    ("db/repos/facet_merge_rows.py", "_restore_links"): (1, OTHER),
    ("db/repos/facet_names.py", "clear_revert"): (1, OTHER),
    ("db/repos/facet_names.py", "replace_auto_rules"): (1, OTHER),
    ("db/repos/facet_names.py", "revert_film_rules"): (2, OTHER),
    ("db/repos/facet_names.py", "revert_rules"): (1, OTHER),
    ("db/repos/facet_names.py", "upsert_film_rules"): (1, OTHER),
    ("db/repos/facets.py", "batch_delete_facet_rules"): (1, OTHER),
    ("db/repos/facets.py", "batch_delete_facets"): (1, OTHER),
    ("db/repos/facets.py", "delete_comment"): (1, OTHER),
    ("db/repos/feeds.py", "delete_feed"): (2, OTHER),
    ("db/repos/genre_changes.py", "restore_genre_mapping"): (1, OTHER),
    ("db/repos/genres.py", "delete_manual_genre_mappings"): (1, OTHER),
    ("db/repos/genres.py", "delete_review_placeholders"): (1, OTHER),
    ("db/repos/genres.py", "seed_genre_mappings"): (1, OTHER),
    ("db/repos/facet_locks.py", "record_locked_skips"): (1, OTHER),
    ("db/repos/facet_locks.py", "retarget_locked_skips"): (1, OTHER),
    ("db/repos/genres.py", "set_genre_name_override"): (1, OTHER),
    ("db/repos/libraries.py", "_delete_library_rows"): (2, RECORDS),
    ("db/repos/media.py", "batch_delete_media_files"): (1, RECORDS),
    ("db/repos/media.py", "delete_media_file"): (1, RECORDS),
    ("db/repos/metadata.py", "_delete_cascading_children"): (1, OTHER),
    ("db/repos/metadata.py", "_register_pack"): (1, OTHER),
    ("db/repos/metadata.py", "_write_metadata_fields"): (1, OTHER),
    ("db/repos/metadata.py", "apply_metadata_discard"): (1, RECORDS),
    ("db/repos/metadata.py", "sync_discard_packs"): (1, OTHER),
    ("db/repos/organize_intents.py", "delete_missing_media_file"): (1, RECORDS),
    ("db/repos/orphans.py", "_delete_scanned"): (1, RECORDS),
    ("db/repos/pinned_urls.py", "delete_pinned_url"): (1, OTHER),
    ("db/repos/schedules.py", "delete_schedule"): (1, OTHER),
    ("db/repos/series_catalog_links.py", "reopen_foreign"): (1, OTHER),
    ("db/repos/series_catalogs.py", "_consolidate_works"): (1, OTHER),
    ("db/repos/tag_translations.py", "delete_non_target_tag_alias_rules"): (1, OTHER),
    ("db/repos/tag_translations.py", "delete_tag_translations"): (1, OTHER),
    ("db/repos/tasks.py", "delete_task"): (1, OTHER),
    ("db/repos/tasks.py", "undo_scrape_submission"): (1, OTHER),
    ("db/repos/undo.py", "cleanup_undo"): (1, OTHER),
    ("db/repos/undo.py", "clear_undo"): (1, OTHER),
    ("db/repos/unresolved.py", "unrelease_organize_gate"): (1, OTHER),
    ("lineage/store.py", "delete_film_records"): (1, OTHER),
    ("llm/cache.py", "clear"): (2, OTHER),
    ("llm/cache.py", "put"): (1, OTHER),
    ("media/resource_store.py", "_invalidate_locked"): (1, OTHER),
    ("sources/film_delete.py", "delete_film_sources"): (1, OTHER),
    ("sources/pages.py", "delete"): (1, OTHER),
    ("sources/purge.py", "_execute"): (1, OTHER),
    ("sources/purge.py", "_package_and_delete"): (1, OTHER),
    ("sources/purge.py", "delete_by_ids"): (1, OTHER),
    ("undo/rows.py", "delete_row"): (1, RECORDS),
    ("undo/rows.py", "delete_rows"): (1, RECORDS),
}


def _sites() -> tuple[Counter[tuple[str, str]], set[tuple[str, str]], set[tuple[str, str]]]:
    """``({(文件, 函数): 删除语句条数}, 其中函数里调了 record_* 的, 写明删分类条目的)``; 删写明了别的模型的不算."""
    found: Counter[tuple[str, str]] = Counter()
    recording: set[tuple[str, str]] = set()
    facets: set[tuple[str, str]] = set()
    for path in ROOT.rglob("*.py"):
        rel = path.relative_to(ROOT).as_posix()
        if "migrations" in rel:
            continue
        for function in ast.walk(ast.parse(path.read_text(encoding="utf-8"))):
            if not isinstance(function, (ast.FunctionDef, ast.AsyncFunctionDef)):
                continue
            key = (rel, function.name)
            for node in ast.walk(function):
                if isinstance(node, ast.Constant) and isinstance(node.value, str):
                    found[key] += bool(re.match(r"\s*DELETE FROM", node.value))
                    if FACET_SQL.match(node.value):
                        facets.add(key)
                if not isinstance(node, ast.Call):
                    continue
                func = node.func
                name = func.attr if isinstance(func, ast.Attribute) else getattr(func, "id", "")
                if name.startswith("record_") and name.removeprefix("record_") in (
                    "film",
                    "media",
                    "actor",
                    "entity",
                    "row",
                ):
                    recording.add(key)
                if name not in ("delete", "sqla_delete", "sa_delete") or len(node.args) != 1:
                    continue
                on = ast.unparse(func.value) if isinstance(func, ast.Attribute) else ""
                if on in ("router", "self._api", "ctx.connection.api"):  # 接口路由与网盘接口, 不是数据库
                    continue
                target = ast.unparse(node.args[0])
                if target[:1].isupper() and target.isidentifier() and target not in TRACKED | FACET_MODELS:
                    continue
                found[key] += 1
                if target in FACET_MODELS:
                    facets.add(key)
    return +found, recording, facets


def test_every_delete_that_can_reach_tracked_tables_is_classified() -> None:
    found, recording, _ = _sites()

    assert dict(found) == {key: count for key, (count, _) in SITES.items()}, (
        "新加、挪走或删掉了删除语句: 归类后更新这张表; 删的是分类条目的另填 FACET_DELETE_SITES"
    )
    assert {key for key, (_, kind) in SITES.items() if kind == RECORDS} <= recording


SCANNED_DELETE = "_delete_scanned"
"""清空条目的删除函数: 删的是用户看得到的条目, 只许记撤销记录的地方调."""


def test_scanned_orphan_delete_is_only_reached_through_undo_record() -> None:
    """台账 Q290: 直接调 ``_delete_scanned`` 的删除在修改记录里看不到, 也放不回."""
    callers: dict[tuple[str, str], tuple[list[int], list[int]]] = {}
    for path in ROOT.rglob("*.py"):
        rel = path.relative_to(ROOT).as_posix()
        for function in ast.walk(ast.parse(path.read_text(encoding="utf-8"))):
            if not isinstance(function, (ast.FunctionDef, ast.AsyncFunctionDef)):
                continue
            captured: list[int] = []
            deleted: list[int] = []
            for node in ast.walk(function):
                if not isinstance(node, ast.Call):
                    continue
                func = node.func
                name = func.attr if isinstance(func, ast.Attribute) else getattr(func, "id", "")
                if name == "capture":
                    captured.append(node.lineno)
                elif name == SCANNED_DELETE:
                    deleted.append(node.lineno)
            if deleted:
                callers[(rel, function.name)] = (captured, deleted)

    assert set(callers) == {("db/repos/orphans.py", "_delete_recorded")}, (
        "经 ``_delete_recorded`` / ``prune_recorded`` 删"
    )
    for captured, deleted in callers.values():
        assert captured and min(captured) < min(deleted), "删之前先取前像记进撤销记录"


FACET_DELETE_SITES: dict[tuple[str, str], str] = {
    ("db/repos/orphans.py", "_delete_scanned"): "清空条目: 只经 _delete_recorded (有撤销记录)",
    ("db/repos/facets.py", "batch_delete_facets"): "用户批量删除: facet_delete 记录",
    ("db/repos/facet_helpers.py", "delete_link_facets"): "同上",
    ("db/repos/facet_helpers.py", "delete_scalar_facets"): "同上",
    ("db/repos/facet_helpers.py", "merge_link_facets"): "合并, 不是清空条目",
    ("db/repos/facet_helpers.py", "merge_scalar_facets"): "合并, 不是清空条目",
    ("db/repos/facet_helpers.py", "_merge_user_tag_facets"): "合并, 不是清空条目",
    ("db/repos/facet_dedup_reviews.py", "_restore_named_entities"): "撤销合并时去掉合并建出来的标准名",
    ("db/repos/actor_split.py", "revert_split_in_session"): "撤销拆分时去掉拆出来的演员",
    ("db/repos/actor_merge_archive.py", "restore_actor_source"): "删的是子表行",
    ("db/repos/actor_protections.py", "move_actor_protections"): "删的是子表行",
}


def test_every_facet_entry_delete_is_classified() -> None:
    """台账 Q290: 程序删分类条目要留撤销记录. 写明模型或表名的删除自动认出; 按变量删的靠上面 ``SITES`` 条数变红时人工归类."""
    found, _, facets = _sites()

    assert facets <= set(FACET_DELETE_SITES), "清空条目一律经 ``prune_recorded``; 别的删除在表里写明原因"
    assert set(FACET_DELETE_SITES) <= set(found), "表里的删除点已经不存在"

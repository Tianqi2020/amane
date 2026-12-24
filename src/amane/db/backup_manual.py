"""(fork) 人工数据另存小文件: 量小又补不回来, 随每次主库备份导出, 内容没变不存, 留一年, 不占 20 GB 和份数.

``amane.db`` 的每张表都要在下面归一类 (有测试盯着). 密码、Cookie、密钥不写进去.
"""

from __future__ import annotations

import gzip
import json
import re
import sqlite3
from contextlib import closing
from datetime import UTC, datetime, timedelta
from pathlib import Path
from urllib.parse import parse_qsl, urlencode, urlsplit, urlunsplit

PREFIX = "manual-"
SUFFIX = ".json.gz"
KEEP_DAYS = 365

WHOLE = [
    "libraries",
    "schedules",
    "feeds",
    "saved_queries",
    "user_tags",
    "metadata_user_tags",
    "actor_user_tags",
    "comments",
    "facet_rules",
    "facet_film_rules",
    "facet_film_rule_removals",
    "genre_mappings",
    "genre_name_overrides",
    "actor_trusted_sites",
    "pinned_source_urls",
    "cloud115_marks",
    "unmask_decisions",
    "unmask_word_decisions",
    "organize_gate_overrides",
    "processing_holds",
    "javlibrary_wanted",
    "download_requests",
    "forum_tracking",
    "actor_corrections",
]
"""整张表导出."""

PARTIAL: dict[str, str] = {
    "metadata": "user_rating IS NOT NULL OR (user_locked_fields IS NOT NULL AND user_locked_fields != '[]')",
    "actors": "locked_fields IS NOT NULL AND locked_fields != '[]'",
    "directors": "is_favorite",
    "tags": "is_favorite",
    "studios": "is_favorite",
    "publishers": "is_favorite",
    "series": "is_favorite",
    "nfo_field_reviews": "status = 'MANUAL'",
    "actor_field_reviews": "resolved_at IS NOT NULL",
    "image_reviews": "resolved_at IS NOT NULL",
    "identity_reviews": "resolution IS NOT NULL",
    "duplicate_reviews": "resolution IS NOT NULL",
    "series_folder_reviews": "resolution IS NOT NULL",
    "facet_dedup_reviews": "decided_at IS NOT NULL",
}
"""只导出用户亲自定过的行; ``metadata`` 只带用户评分与锁住的字段 (见 ``_COLUMNS``)."""

OTHER = [
    "actor_aliases",
    "actor_identity_records",
    "actor_overview_translations",
    "actor_performer_flags",
    "actor_push_marks",
    "actor_site_backfills",
    "actor_site_ids",
    "actor_tagline_translations",
    "agent_sessions",
    "birthday_placeholders",
    "budget_retry_attempts",
    "cloud115_job_state",
    "cloud115_jobs",
    "cloud115_ops",
    "cloud115_originals",
    "cloud115_repack_state",
    "cloud115_scans",
    "costar_records",
    "discard_key_exports",
    "discard_packs",
    "facet_name_reverts",
    "facet_rule_changes",
    "feed_items",
    "forum_links",
    "forum_resources",
    "javlibrary_sync_entries",
    "learned_genres",
    "localized_names",
    "media_files",
    "metadata_actors",
    "metadata_directors",
    "metadata_release_versions",
    "metadata_tags",
    "movie_performer_flags",
    "organize_history",
    "processing_hold_state",
    "rescue_failures",
    "rescue_site_health",
    "resources",
    "review_rejudge_log",
    "review_suggestions",
    "scrape_provenance",
    "series_catalog_links",
    "series_catalog_works",
    "series_catalogs",
    "tag_translations",
    "unmask_records",
    "transcode_jobs",  # 随转码功能并进来的两张表, 按主表
    "transcode_state",
]
"""能重新生成、能重新抓取, 或另有整库备份兜底的表."""

_COLUMNS = {"metadata": ("id", "number", "user_rating", "user_locked_fields")}

_SECRET = re.compile(r"pass|cookie|token|secret|api_?key|auth|sign|(^|_)key$", re.IGNORECASE)
_URL = re.compile(r"[a-z][a-z0-9+.-]*://[^\s\"']+", re.IGNORECASE)


def _clean_url(match: re.Match[str]) -> str:
    try:
        parts = urlsplit(match[0])
        query = urlencode([(k, "" if _SECRET.search(k) else v) for k, v in parse_qsl(parts.query, True)])
        return urlunsplit((parts.scheme, parts.netloc.rpartition("@")[2], parts.path, query, parts.fragment))
    except ValueError:
        return ""


def _clean(value: object) -> object:
    if isinstance(value, dict):
        return {k: "" if _SECRET.search(str(k)) else _clean(v) for k, v in value.items()}
    if isinstance(value, list):
        return [_clean(v) for v in value]
    if isinstance(value, bytes):
        return None
    if not isinstance(value, str):
        return value
    if value[:1] in "[{":
        try:
            return json.dumps(_clean(json.loads(value)), ensure_ascii=False)
        except ValueError:
            pass
    return _URL.sub(_clean_url, value)


def collect(database: Path) -> dict[str, list[dict[str, object]]]:
    """库里现有的那些表; 列对不上的表整张导出, 宁可多带."""
    found: dict[str, list[dict[str, object]]] = {}
    with closing(sqlite3.connect(f"{database.resolve().as_uri()}?mode=ro", uri=True)) as conn:
        conn.row_factory = sqlite3.Row
        tables = {r[0] for r in conn.execute("SELECT name FROM sqlite_master WHERE type='table'")}
        for table in (*WHOLE, *PARTIAL):
            if table not in tables:
                continue
            quoted = '"' + table + '"'
            columns = ",".join(_COLUMNS.get(table, ())) or "*"
            where = f" WHERE {PARTIAL[table]}" if table in PARTIAL else ""
            try:
                rows = conn.execute(f"SELECT {columns} FROM {quoted}{where}").fetchall()
            except sqlite3.OperationalError:
                rows = conn.execute(f"SELECT * FROM {quoted}").fetchall()
            if rows:
                found[table] = [
                    {k: "" if _SECRET.search(k) else _clean(v) for k, v in dict(row).items()} for row in rows
                ]
    return found


def export_manual(database: Path, dest: Path, *, now: datetime | None = None) -> Path | None:
    """写一份; 和上一份内容一样返回 ``None``. 顺手删掉超过一年的 (最新一份总是留)."""
    now = now or datetime.now(UTC)
    body = json.dumps(collect(database), ensure_ascii=False, sort_keys=True).encode("utf-8")
    existing = sorted(dest.glob(f"{PREFIX}*{SUFFIX}"))
    written = None
    if not existing or gzip.decompress(existing[-1].read_bytes()) != body:
        dest.mkdir(parents=True, exist_ok=True)
        written = dest / f"{PREFIX}{now:%Y%m%dT%H%M%S%fZ}{SUFFIX}"
        part = written.with_name(written.name + ".part")
        part.write_bytes(gzip.compress(body))
        part.replace(written)
        existing.append(written)
    oldest = f"{PREFIX}{now - timedelta(days=KEEP_DAYS):%Y%m%dT%H%M%S%fZ}{SUFFIX}"
    for path in existing[:-1]:
        if path.name < oldest:
            path.unlink(missing_ok=True)
    return written

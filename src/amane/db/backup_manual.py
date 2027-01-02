"""(fork) 人工数据另存小文件: 量小又补不回来, 随每次主库备份导出, 内容没变不存, 留一年, 不占 20 GB 和份数.

``amane.db`` 的每张表都要在下面归一类 (有测试盯着). 密码、Cookie、密钥不写进去.
"""

from __future__ import annotations

import gzip
import json
import re
import sqlite3
import zlib
from contextlib import closing
from datetime import UTC, datetime, timedelta
from pathlib import Path
from urllib.parse import parse_qsl, urlencode, urlsplit, urlunsplit

from ..sources.safeopen import sqlite_uri
from .backup_files import write_atomic

PREFIX = "manual-"
LOST_PREFIX = "manual-lost-"
"""无故不见的演员的原行 (``backup_entries.export_lost``): 同样留一年, 不参加内容比较."""
SUFFIX = ".json.gz"
KEEP_DAYS = 365

WHOLE = [
    "cloud115_key_holds",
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
    "javlibrary_wanted",
    "javlibrary_decisions",
    "watch_marks",
    "download_requests",
    "forum_tracking",
    "actor_corrections",
    "compilation_edits",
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
    "actor_merge_films",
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
    "facet_locked_skips",
    "facet_name_reverts",
    "facet_rule_changes",
    "feed_items",
    "forum_links",
    "forum_resources",
    "javlibrary_remote",
    "javlibrary_remote_state",
    "javlibrary_sync_entries",
    "learned_genres",
    "localized_names",
    "media_files",
    "metadata_actors",
    "metadata_directors",
    "metadata_release_versions",
    "metadata_tags",
    "movie_performer_flags",
    "operation_log",  # (fork) 写请求总记录
    "organize_history",
    "rescue_failures",
    "rescue_site_health",
    "resources",
    "review_rejudge_log",
    "review_suggestions",
    "scrape_provenance",
    "series_catalog_links",
    "series_catalog_works",
    "series_catalogs",
    "source_gaps",  # (fork) 程序判出来的「暂时找不到」
    "tag_translations",
    "task_id_counter",
    "unmask_records",
    "transcode_jobs",  # 随转码功能并进来的两张表, 按主表
    "transcode_state",
    "ui_session",  # (fork) 浏览器配对: 丢了重新配对即可
    "unattended_grant",  # (fork) 无人模式开关记录
    "access_state",  # (fork) 配对状态代次, 启动时与数据目录的标记文件核对
    "compilation_links",
    "content_overlaps",
    "movie_compilations",
    "movie_forms",
    "undo_records",  # 原行在 ``archive/undo/`` 的留档里
]
"""能重新生成、能重新抓取, 或另有整库备份兜底的表."""

_COLUMNS = {"metadata": ("id", "number", "user_rating", "user_locked_fields")}

_SECRET = re.compile(r"pass|cookie|token|secret|api_?key|auth|sign|(^|_)key$", re.IGNORECASE)
PLAIN_KEYS = frozenset({"source_key", "match_key", "word_key", "compilation_key", "key"})
"""名字像密钥、其实是归一后的名字或番号的列, 照常导出."""
STRICT_TABLES = frozenset({"feeds"})
"""订阅地址多半自带个人令牌: 查询的值全清掉, 路径里的长串打码."""
_URL = re.compile(r"[a-z][a-z0-9+.-]*://[^\s\"']+", re.IGNORECASE)
_MIXED = r"(?=[^/]*[0-9])(?=[^/]*[A-Za-z])"
_LONG = re.compile(rf"{_MIXED}[A-Za-z0-9_]{{24,}}")
_LONG_STRICT = re.compile(rf"{_MIXED}[A-Za-z0-9_-]{{16,}}")
_MASK = "***"


def _clean_pairs(text: str, strict: bool) -> str:
    """``a=1&b=2`` 里的凭据清空; 不是这种写法的, 看起来像令牌才清."""
    if "=" not in text:
        return "" if strict or _LONG.fullmatch(text) else text
    return urlencode(
        [
            (k, "" if strict or _SECRET.search(k) or _LONG.fullmatch(v) else v)
            for k, v in parse_qsl(text, keep_blank_values=True)
        ]
    )


def _clean_url(url: str, strict: bool) -> str:
    long = _LONG_STRICT if strict else _LONG
    try:
        parts = urlsplit(url)
        path = "/".join(_MASK if long.fullmatch(part) else part for part in parts.path.split("/"))
        host = parts.netloc.rpartition("@")[2]
        query, fragment = _clean_pairs(parts.query, strict), _clean_pairs(parts.fragment, strict)
        return urlunsplit((parts.scheme, host, path, query, fragment))
    except ValueError:
        return ""


def _clean(value: object, strict: bool = False) -> object:
    if isinstance(value, dict):
        return {k: "" if _SECRET.search(str(k)) else _clean(v, strict) for k, v in value.items()}
    if isinstance(value, list):
        return [_clean(v, strict) for v in value]
    if isinstance(value, bytes):
        return None
    if not isinstance(value, str):
        return value
    if value[:1] in "[{":
        try:
            return json.dumps(_clean(json.loads(value), strict), ensure_ascii=False)
        except ValueError:
            pass
    return _URL.sub(lambda match: _clean_url(match[0], strict), value)


def _names(conn: sqlite3.Connection, query: str) -> dict[object, object]:
    try:
        return dict(conn.execute(query).fetchall())
    except sqlite3.OperationalError:
        return {}


def collect(database: Path) -> dict[str, list[dict[str, object]]]:
    """库里现有的那些表; 列对不上的表整张导出, 宁可多带. 挂在影片、演员上的行另带番号和名字: 重建后编号会变."""
    found: dict[str, list[dict[str, object]]] = {}
    with closing(sqlite3.connect(sqlite_uri(database, "ro"), uri=True)) as conn:
        owners = {
            "metadata_id": ("metadata_number", _names(conn, "SELECT id, number FROM metadata")),
            "actor_id": ("actor_name", _names(conn, "SELECT id, name FROM actors")),
        }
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
            if not rows:
                continue
            strict = table in STRICT_TABLES
            found[table] = []
            for row in rows:
                saved = {
                    k: "" if _SECRET.search(k) and k not in PLAIN_KEYS else _clean(v, strict)
                    for k, v in dict(row).items()
                }
                for column, (label, names) in owners.items():
                    if saved.get(column) is not None:
                        saved[label] = names.get(saved[column])
                found[table].append(saved)
    return found


def _content(path: Path) -> bytes | None:
    """读不懂 (断电留下的坏文件) 返回 ``None``: 当作内容不同, 照常另存."""
    try:
        return gzip.decompress(path.read_bytes())
    except OSError, EOFError, zlib.error:
        return None


def export_manual(database: Path, dest: Path, *, now: datetime | None = None) -> Path | None:
    """写一份; 和上一份内容一样返回 ``None``. 顺手删掉超过一年的 (最新一份总是留)."""
    now = now or datetime.now(UTC)
    body = json.dumps(collect(database), ensure_ascii=False, sort_keys=True).encode("utf-8")
    files = sorted(dest.glob(f"{PREFIX}*{SUFFIX}"))
    existing = [path for path in files if not path.name.startswith(LOST_PREFIX)]
    written = None
    if not existing or _content(existing[-1]) != body:
        written = dest / f"{PREFIX}{now:%Y%m%dT%H%M%S%fZ}{SUFFIX}"
        write_atomic(written, gzip.compress(body))
        existing.append(written)
    expired = now - timedelta(days=KEEP_DAYS)
    oldest = f"{PREFIX}{expired:%Y%m%dT%H%M%S%fZ}{SUFFIX}"
    for path in existing[:-1]:
        if path.name < oldest:
            path.unlink(missing_ok=True)
    for path in files:
        if path.name.startswith(LOST_PREFIX) and path.stat().st_mtime < expired.timestamp():
            path.unlink(missing_ok=True)
    return written

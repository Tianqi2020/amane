"""条目的范围划分: 扫描与清除共用同一份, 保证「看到的就是清掉的」."""

from __future__ import annotations

import os
import re
import stat
from collections.abc import Iterable
from dataclasses import dataclass
from pathlib import Path
from typing import Protocol

from ...config.token import API_TOKEN_FILE, IMAGE_TOKEN_FILE
from ...db.raw_archive import ARCHIVE_DIRNAME
from ...db.sqlite_migrate import BACKUP_DIRNAME
from ...library.journal import TEST_MODE_DIRNAME
from ...media.resource_store import DISCARDED_DIRNAME, ResourceStore, is_discarded_rel
from ...media.series_catalog_cache import SERIES_CATALOG_DIRNAME
from ...media.watermarks import USER_DIRNAME
from ...sources.pages import RAW_PAGES_DB_NAME, is_raw_pages_file
from ...sources.store import SOURCES_DB_NAME, is_sources_file
from ...undo.store import UNDO_DIRNAME  # (fork)
from .models import DataUsageType

RESOURCES_DIRNAME = "resources"

_DB_NAMES = frozenset({"amane.db", "amane.db-wal", "amane.db-shm", "amane.db-journal"})
_DB_NAMES |= {"task-id-floor.json", "task-id-floor.json.tmp"}  # (fork) 任务号记号文件, 随主库算, 不可清
_DB_NAMES |= {"access-state.json", "access-state.json.tmp"}  # (fork) 界面配对 / 无人模式的代次标记, 同上
_DB_NAMES |= {"last-start.json", "last-start.json.tmp"}  # (fork) 上次启动时刻, 同上
_BACKUP_NAME = re.compile(
    r".+\.db\..+\.bak(\.part)?(-wal|-shm|\.json|\.ids\.gz|\.sealed|\.pinned)?|backups\.started"
)  # (fork) 全部库的备份; 能不能删由保留规则决定
_CONFIG_NAMES = frozenset({"config.toml", API_TOKEN_FILE, IMAGE_TOKEN_FILE})
_TRANSLATION_NAMES = frozenset(
    {"translations.db", "translations.db-wal", "translations.db-shm", "translations.db-journal"}
)
_EMBEDDING_NAMES = frozenset({"embeddings.db", "embeddings.db-wal", "embeddings.db-shm", "embeddings.db-journal"})
_GFRIENDS_NAMES = frozenset({"gfriends.json", "gfriends.etag"})
_DIR_TYPES: dict[str, DataUsageType] = {
    "tools": DataUsageType.SR_TOOLS,
    "resources-sr": DataUsageType.SR_POSTERS,
    SERIES_CATALOG_DIRNAME: DataUsageType.SERIES_CATALOG_CACHE,
    "models": DataUsageType.SEMANTIC_MODELS,
    "agent": DataUsageType.AGENT_SESSIONS,
    "plugins": DataUsageType.PLUGINS,
    BACKUP_DIRNAME: DataUsageType.DATABASE_BACKUP,
    TEST_MODE_DIRNAME: DataUsageType.TEST_MODE,
    USER_DIRNAME: DataUsageType.WATERMARKS,
    ARCHIVE_DIRNAME: DataUsageType.ARCHIVE,
    DISCARDED_DIRNAME: DataUsageType.DISCARDED_DATA,
}

DISPLAY_NAMES: dict[DataUsageType, str] = {
    DataUsageType.DATABASE: "amane.db",
    DataUsageType.DATABASE_BACKUP: f"*.db.*.bak, {BACKUP_DIRNAME}",
    DataUsageType.CONFIG: "config.toml, token, image_token",
    DataUsageType.IMAGE_CACHE: RESOURCES_DIRNAME,
    DataUsageType.TRAILER_CACHE: RESOURCES_DIRNAME,
    DataUsageType.UNREFERENCED_RESOURCES: RESOURCES_DIRNAME,
    DataUsageType.UNTRACKED_RESOURCES: RESOURCES_DIRNAME,
    DataUsageType.TRANSLATION_CACHE: "translations.db",
    DataUsageType.SEMANTIC_INDEX: "embeddings.db",
    DataUsageType.SEMANTIC_MODELS: "models",
    DataUsageType.SR_TOOLS: "tools",
    DataUsageType.SR_POSTERS: "resources-sr",
    DataUsageType.SERIES_CATALOG_CACHE: SERIES_CATALOG_DIRNAME,
    DataUsageType.GFRIENDS_INDEX: "gfriends.json, gfriends.etag",
    DataUsageType.AGENT_SESSIONS: "agent",
    DataUsageType.PLUGINS: "plugins",
    DataUsageType.TEST_MODE: TEST_MODE_DIRNAME,
    DataUsageType.WATERMARKS: USER_DIRNAME,
    DataUsageType.ARCHIVE: ARCHIVE_DIRNAME,
    DataUsageType.UNDO_RECORDS: f"{ARCHIVE_DIRNAME}/{UNDO_DIRNAME}",
    DataUsageType.DISCARDED_DATA: DISCARDED_DIRNAME,
    DataUsageType.RAW_PAGES: RAW_PAGES_DB_NAME,
    DataUsageType.SOURCES: SOURCES_DB_NAME,
}

_VIDEO_SUFFIXES = frozenset({".mp4", ".m4v", ".mkv", ".webm", ".mov", ".avi", ".ts", ".flv", ".wmv"})
_TASK_DIR = re.compile(r"task-(\d+)")
_LOG_FILE = re.compile(r"(app|request)\.log(\.\d+)?")
TASKS_DIRNAME = "tasks"


def classify_data_name(name: str) -> DataUsageType | None:
    """数据目录顶层名字归哪一类; ``resources`` 另行按数据库记录细分, 返回 None."""
    if name == RESOURCES_DIRNAME:
        return None
    if name in _DB_NAMES or name.endswith(".db.upgrade-pending.json"):  # (fork, Q615) 迁移失败的记号
        return DataUsageType.DATABASE
    if _BACKUP_NAME.fullmatch(name):
        return DataUsageType.DATABASE_BACKUP
    if name in _CONFIG_NAMES:
        return DataUsageType.CONFIG
    if name in _TRANSLATION_NAMES:
        return DataUsageType.TRANSLATION_CACHE
    if name in _EMBEDDING_NAMES:
        return DataUsageType.SEMANTIC_INDEX
    if is_raw_pages_file(name):
        return DataUsageType.RAW_PAGES
    if is_sources_file(name):
        return DataUsageType.SOURCES
    if name in _GFRIENDS_NAMES:
        return DataUsageType.GFRIENDS_INDEX
    return _DIR_TYPES.get(name, DataUsageType.OTHER_DATA)


def data_dir_groups(data_dir: Path) -> dict[DataUsageType, list[Path]]:
    """数据目录顶层条目按类型分组 (不含 ``resources``)."""
    groups: dict[DataUsageType, list[Path]] = {}
    try:
        with os.scandir(data_dir) as entries:
            names = sorted(entry.name for entry in entries)
    except OSError:
        return groups
    for name in names:
        kind = classify_data_name(name)
        if kind is DataUsageType.ARCHIVE:  # (fork) 撤销留档单独一项, 可清; 其余归档不可清
            for child in sorted((data_dir / name).iterdir()) if (data_dir / name).is_dir() else []:
                part = DataUsageType.UNDO_RECORDS if child.name == UNDO_DIRNAME else kind
                groups.setdefault(part, []).append(child)
        elif kind is not None:
            groups.setdefault(kind, []).append(data_dir / name)
    return groups


def log_files(log_dir: Path) -> list[Path]:
    """``app.log*`` / ``request.log*`` (含轮转备份)."""
    try:
        with os.scandir(log_dir) as entries:
            return sorted(
                (Path(entry.path) for entry in entries if _LOG_FILE.fullmatch(entry.name) and entry.is_file()),
            )
    except OSError:
        return []


def task_log_dirs(log_dir: Path) -> dict[int, Path]:
    """``{log_dir}/tasks/task-{id}`` 按任务 id."""
    out: dict[int, Path] = {}
    try:
        with os.scandir(log_dir / TASKS_DIRNAME) as entries:
            for entry in entries:
                match = _TASK_DIR.fullmatch(entry.name)
                if match is not None and entry.is_dir(follow_symlinks=False):
                    out[int(match.group(1))] = Path(entry.path)
    except OSError:
        return {}
    return out


class ResourceLike(Protocol):
    """(fork) 分类只看这三项: 整行 ``Resource`` 与只取几列的 ``ResourceRef`` 都行."""

    @property
    def url(self) -> str: ...
    @property
    def file_path(self) -> str: ...
    @property
    def mime_type(self) -> str | None: ...


def is_video_resource(resource: ResourceLike) -> bool:
    mime = resource.mime_type or ""
    if mime.startswith("video/"):
        return True
    if mime and mime != "application/octet-stream":
        return False
    return Path(resource.file_path).suffix.lower() in _VIDEO_SUFFIXES


def classify_resource(resource: ResourceLike, live_urls: set[str], live_hashes: set[str]) -> DataUsageType:
    """被 Metadata / Actor 引用的按图片 / 预告片分, 其余一律算未被引用 (与整理后的清理任务同一判定).
    (fork) 弃置片挪进 ``discarded/`` 的行 (还没打包成功) 单独一类、受保护, 清图片 / 预告片缓存都不碰."""
    if is_discarded_rel(resource.file_path):
        return DataUsageType.DISCARDED_DATA
    if resource.url not in live_urls and ResourceStore.url_hash(resource.url) not in live_hashes:
        return DataUsageType.UNREFERENCED_RESOURCES
    return DataUsageType.TRAILER_CACHE if is_video_resource(resource) else DataUsageType.IMAGE_CACHE


@dataclass
class ResourceScan:
    """``resources`` 目录与数据库记录对账的结果."""

    usage: dict[DataUsageType, tuple[int, int]]
    """各资源类条目的 (字节数, 文件数)."""
    urls: dict[DataUsageType, list[str]]
    """各资源类条目包含的记录 locator."""


def scan_resources(
    resources_dir: Path, rows: Iterable[ResourceLike], live_urls: set[str], live_hashes: set[str]
) -> ResourceScan:
    """一次遍历目录, 与记录对账: 有记录的按引用情况分类, 盘上没有记录的文件另算一类."""
    on_disk: dict[str, int] = {}
    stack = [os.fspath(resources_dir)]
    root_len = len(stack[0])
    while stack:
        current = stack.pop()
        try:
            with os.scandir(current) as entries:
                for entry in entries:
                    try:
                        if entry.is_dir(follow_symlinks=False):
                            if not entry.is_junction():
                                stack.append(entry.path)
                        else:
                            st = entry.stat(follow_symlinks=False)
                            if stat.S_ISREG(st.st_mode):
                                relative = entry.path[root_len:].lstrip("\\/").replace("\\", "/")
                                on_disk[relative] = st.st_size
                    except OSError:
                        continue
        except OSError:
            continue

    usage: dict[DataUsageType, tuple[int, int]] = {}
    urls: dict[DataUsageType, list[str]] = {}
    tracked: set[str] = set()
    for row in rows:
        kind = classify_resource(row, live_urls, live_hashes)
        urls.setdefault(kind, []).append(row.url)
        size = on_disk.get(row.file_path)
        if size is None:
            continue
        tracked.add(row.file_path)
        prev_size, prev_files = usage.get(kind, (0, 0))
        usage[kind] = (prev_size + size, prev_files + 1)
    untracked = [size for rel, size in on_disk.items() if rel not in tracked]
    if untracked:
        usage[DataUsageType.UNTRACKED_RESOURCES] = (sum(untracked), len(untracked))
    return ResourceScan(usage=usage, urls=urls)

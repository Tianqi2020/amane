"""(fork) 空条目清理删掉的整行留档 (``archive/orphan-cleanup-<时间戳>.jsonl``), 维护接口与定期清理共用; 放回也从这里读."""

import json
from collections.abc import Mapping
from datetime import UTC, datetime
from pathlib import Path
from typing import Any

import structlog

from .. import failures  # (fork)
from .repos.orphans import OrphanKindScan

logger = structlog.get_logger()

_PREFIX = "orphan-cleanup-"


def write_orphan_archive(directory: Path, scans: list[OrphanKindScan]) -> Path | None:
    """每行 ``{"kind", "row"}``; 没有可写的行返回 None. 写不进抛 ``OSError``: 调用方在提交删除之前写, 抛了就回滚."""
    rows = [(scan.kind, row) for scan in scans for row in scan.archived]
    if not rows:
        return None
    path = directory / f"{_PREFIX}{datetime.now(UTC):%Y%m%dT%H%M%S%fZ}.jsonl"
    with failures.watch("orphan_archive", "空条目清理的留档写不进, 这次什么都没删", threshold=1):
        directory.mkdir(parents=True, exist_ok=True)
        with path.open("w", encoding="utf-8") as fh:
            for kind, row in rows:
                fh.write(json.dumps({"kind": str(kind), "row": row}, ensure_ascii=False) + "\n")
    return path


def read_orphan_archive(directory: Path, limit: int) -> list[tuple[str, str, Mapping[str, Any]]]:
    """最近删掉的条目 (新的在前): (文件名, 种类, 行). 旧格式 (没有 ``raw``, 放不回) 的行不列."""
    out: list[tuple[str, str, Mapping[str, Any]]] = []
    for path in sorted(directory.glob(f"{_PREFIX}*.jsonl"), reverse=True):
        for line in path.read_text(encoding="utf-8").splitlines():
            entry = json.loads(line)
            if "raw" not in entry["row"]:
                continue
            out.append((path.name, entry["kind"], entry["row"]))
            if len(out) >= limit:
                return out
    return out


def find_archived(directory: Path, name: str, kind: str, entity_id: int) -> Mapping[str, Any] | None:
    """按列表给出的 (文件名, 种类, 原 id) 找那一行; 文件名只认本目录里的留档文件."""
    if Path(name).name != name or not name.startswith(_PREFIX) or not (directory / name).is_file():
        return None
    for line in (directory / name).read_text(encoding="utf-8").splitlines():
        entry = json.loads(line)
        if entry["kind"] == kind and entry["row"].get("id") == entity_id and "raw" in entry["row"]:
            return entry["row"]
    return None

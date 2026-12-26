"""分类与分集规则改过 (设置或程序升级) 时把索引按新规则写回 (不联网)."""

from __future__ import annotations

from typing import TYPE_CHECKING

from .classify import Classifier, derive

if TYPE_CHECKING:
    from ..config.manager import Cloud115Config
    from ..db.repos.cloud115 import Derived, FileRow
    from ..db.repository import Repository


async def ensure_rules(repo: Repository, classifier: Classifier, stored_fp: str | None) -> int:
    """指纹不同时按新规则重算索引里的分类、番号与分集; 返回改动的行数."""
    if stored_fp == classifier.fingerprint:
        return 0

    def _derive(row: FileRow, folders: list[str]) -> Derived:
        return derive(classifier, row.name, row.size, is_dir=row.is_dir, folders=folders)

    return await repo.cloud115_reclassify(_derive, classifier.fingerprint)


async def ensure_current_rules(repo: Repository, cfg: Cloud115Config) -> None:
    """按索引干活之前 (启动、重新打包刷新、取回): 索引不能停在旧规则的结果上."""
    scan = await repo.cloud115_latest_scan()
    if scan is not None:
        await ensure_rules(repo, Classifier.from_config(cfg), scan.rules_fp)

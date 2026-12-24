"""NFO 的依据 (第三层 PR-B B2): 写出一份 NFO 时它依据的值、来源与设置, 供事后判断「这份 NFO 现在还是不是最新」.

依据由三部分组成 (``library/outputs.py::OutputBasis``, 随 NFO 行记进 ``outputs.db`` 的 ``basis_*`` 列):

- **值**: ``media/nfo.py::NFO_BASIS_FIELDS`` 各字段在写出那一刻的取值哈希 (``fields``) 与它们的汇总 (``values_digest``). 取自主库里这部片当前的
  ``Metadata`` (NFO 就是从它渲染的), 所以手改、锁定、重刮后的值都在里面, 不依赖第二层是否记全.
- **来源**: 这部片当前判定 (``metadata.lineage_judgment_id``) 下逐站结论里 accepted / demoted 的 ``(site_key, payload_sha256)`` 排序后的哈希.
  来源快照变了而值没变时据此提示 ``sources_changed_only``.
- **设置**: 会改变渲染的 ``NfoConfig`` 项与 ``NFO_RENDER_VERSION`` 的指纹.

读不到第二层 (没启用 / 打开失败) 时 ``basis_for`` 返回 ``None``, 写盘照常, 这份 NFO 以后的过期检查结果是 ``no_basis``; 记依据**不能**挡写盘.
"""

from __future__ import annotations

import hashlib
import json
from collections.abc import Mapping
from dataclasses import dataclass, field
from typing import TYPE_CHECKING, Any

import structlog

from .. import failures  # (fork)
from ..library.outputs import OutputBasis, fields_digest
from ..media.nfo import basis_field_hashes, render_settings_fingerprint
from . import runtime as lineage_runtime
from .store import VERDICTS

if TYPE_CHECKING:
    from ..config import NfoConfig
    from ..db.models import Metadata
    from ..enums import ActorGender
    from .store import LineageStore

logger = structlog.get_logger()

SOURCE_VERDICTS = ("accepted", "demoted")
"""给字段供值的逐站结论 (被排除 / 搁置 / 存疑的站不供值, 不进来源摘要)."""

__all__ = ["SOURCE_VERDICTS", "STALE_STATUSES", "StaleVerdict", "basis_for", "classify", "sources_digest"]


async def sources_digest(store: LineageStore, judgment_id: int | None) -> str | None:
    """该判定下 accepted / demoted 的 ``(site_key, payload_sha256)`` 排序后的哈希; 没有判定记录时为 ``None``."""
    if judgment_id is None:
        return None
    conn = await store.connection()
    marks = ",".join("?" * len(SOURCE_VERDICTS))
    async with conn.execute(
        f"SELECT site_key, payload_sha256 FROM {VERDICTS} WHERE judgment_id = ? AND verdict IN ({marks})",
        (judgment_id, *SOURCE_VERDICTS),
    ) as cursor:
        pairs = sorted((str(site), str(sha or "")) for site, sha in await cursor.fetchall())
    text = json.dumps(pairs, ensure_ascii=False, separators=(",", ":"))
    return hashlib.sha256(text.encode()).hexdigest()[:24]


async def basis_for(
    metadata: Metadata, options: NfoConfig | None, actor_genders: Mapping[str, ActorGender] | None = None
) -> OutputBasis | None:
    """这部片现在写 NFO 的依据; 第二层不可用或读失败返回 ``None`` (不挡写盘)."""
    store = lineage_runtime.get_store()
    if store is None:
        return None
    try:
        with failures.watch("nfo_basis", "NFO 依据没记下, 这些 NFO 的过期检查失效"):
            sources = await sources_digest(store, metadata.lineage_judgment_id)
            fields = basis_field_hashes(metadata, actor_genders=actor_genders, options=options)
            return OutputBasis(
                judgment_id=metadata.lineage_judgment_id,
                values_digest=fields_digest(fields),
                fields=fields,
                sources_digest=sources,
                settings=render_settings_fingerprint(options),
            )
    except Exception:
        logger.warning("nfo basis unavailable, writing without basis", number=metadata.number, exc_info=True)
        return None


STALE_STATUSES = (
    "current",
    "stale_values",
    "stale_settings",
    "sources_changed_only",
    "no_basis",
    "metadata_gone",
    "lineage_unavailable",
)
"""过期检查的状态. ``stale_values`` / ``stale_settings`` 是「需要重写」; ``sources_changed_only`` 只提示 (值没变, 不算过期)."""


@dataclass
class StaleVerdict:
    status: str
    changed_fields: list[str] = field(default_factory=list)
    detail: str | None = None


async def classify(
    row: Mapping[str, Any],
    metadata: Metadata | None,
    options: NfoConfig | None,
    actor_genders: Mapping[str, ActorGender] | None = None,
) -> StaleVerdict:
    """一份 NFO 的当前清单行 (带 ``basis_*`` 列) 对照主库现状: 值有没有变、设置有没有变、来源有没有变. 只读主库对象与第二层, 不读 NAS."""
    if row.get("metadata_id") is None:
        return StaleVerdict("no_basis", detail="这一行没有归属影片, 无从比对")
    if metadata is None:
        return StaleVerdict("metadata_gone", detail="影片已不在库里")
    if not row.get("basis_values_digest"):
        return StaleVerdict("no_basis", detail="写出时没有记依据 (早于依据功能, 或当时读不到第二层)")
    written: dict[str, str] = json.loads(row.get("basis_fields") or "{}")
    current = basis_field_hashes(metadata, actor_genders=actor_genders, options=options)
    changed = sorted(name for name, digest in current.items() if name in written and written[name] != digest)
    if changed:
        return StaleVerdict("stale_values", changed, "值变了: " + "、".join(changed))
    if row.get("basis_settings") != render_settings_fingerprint(options):
        return StaleVerdict("stale_settings", detail="NFO 设置或渲染版本变了")
    if row.get("basis_sources_digest") is None:
        return StaleVerdict("current")
    store = lineage_runtime.get_store()
    if store is None:
        return StaleVerdict("lineage_unavailable", detail="第二层未启用, 无法比对来源")
    try:
        now = await sources_digest(store, metadata.lineage_judgment_id)
    except Exception as exc:
        return StaleVerdict("lineage_unavailable", detail=f"读第二层失败: {exc}")
    if now != row.get("basis_sources_digest"):
        return StaleVerdict("sources_changed_only", detail="来源快照变了但值没变 (只提示, 不算过期)")
    return StaleVerdict("current")

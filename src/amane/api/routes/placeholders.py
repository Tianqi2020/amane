"""占位图: 疑似占位待审清单、用户裁决、已存资源的一次性扫描 (见 ``media/placeholders.py``)."""

import structlog
from fastapi import APIRouter, HTTPException
from pydantic import BaseModel, ValidationError

from ...media.placeholder_scan import ScanHit, scan_stored_resources
from ...media.placeholders import size_policy_from_config
from ..deps import ConfigDep, RepoDep, RuntimeDep
from ..models.placeholders import (
    ConfirmedHash,
    PlaceholderReview,
    PlaceholderScanHit,
    PlaceholderScanRequest,
    PlaceholderScanResponse,
    PlaceholderUsage,
    PlaceholderVerdictRequest,
    PlaceholderVerdictResponse,
    SuspectedPlaceholder,
)

logger = structlog.get_logger()

router = APIRouter(prefix="/placeholders", tags=["placeholders"])

_LIST_LIMIT = 500


@router.get("")
async def get_placeholder_review(runtime: RuntimeDep) -> PlaceholderReview:
    """疑似占位待审清单 (新的在前) 与用户已裁决的哈希."""
    snap = runtime.resource_store.ledger.snapshot()
    suspects = sorted(
        (e for e in snap["suspects"].values() if isinstance(e, dict)),
        key=lambda e: str(e.get("seen_at", "")),
        reverse=True,
    )
    return PlaceholderReview(
        suspects=_valid(SuspectedPlaceholder, suspects),
        confirmed_placeholder=_valid(ConfirmedHash, _hashed(snap["confirmed_placeholder"])),
        confirmed_normal=_valid(ConfirmedHash, _hashed(snap["confirmed_normal"])),
    )


def _hashed(section: dict[str, object]) -> list[dict[str, object]]:
    return [{**v, "sha256": k} for k, v in sorted(section.items()) if isinstance(v, dict)]


def _valid[M: BaseModel](model: type[M], entries: list[dict[str, object]]) -> list[M]:
    """清单里手工改坏的条目跳过 (记警告), 不让一条坏数据把整个列表变成 500."""
    out: list[M] = []
    for entry in entries:
        try:
            out.append(model.model_validate(entry))
        except ValidationError as e:
            logger.warning(
                "placeholder review entry skipped", model=model.__name__, entry=str(entry)[:200], error=str(e)
            )
    return out


@router.post("/verdict")
async def set_placeholder_verdict(req: PlaceholderVerdictRequest, runtime: RuntimeDep) -> PlaceholderVerdictResponse:
    """把某个哈希确认为「占位图」或「正常图」; 清单里同哈希的疑似项随之移除. 存进项目数据, 不改代码."""
    try:
        removed = runtime.resource_store.ledger.confirm(req.sha256, req.verdict)  # 网址与大小取自同哈希的疑似项
    except OSError as e:  # 清单文件读不出 / 坏了又没能保留: 拒绝写, 不覆盖已有裁决
        raise HTTPException(status_code=503, detail=f"待审清单暂时不能写入: {e}") from e
    return PlaceholderVerdictResponse(removed_suspects=removed)


def _hit(hit: ScanHit) -> PlaceholderScanHit:
    return PlaceholderScanHit(
        url=hit.url,
        why=hit.why,
        kind=hit.kind,
        size=hit.size,
        sha256=hit.sha256,
        usages=[PlaceholderUsage(kind=u.kind, field=u.field, number=u.number, actor=u.actor) for u in hit.usages],
        marked=hit.marked,
    )


@router.post("/scan")
async def scan_placeholders(
    runtime: RuntimeDep, repo: RepoDep, config: ConfigDep, req: PlaceholderScanRequest | None = None
) -> PlaceholderScanResponse:
    """按占位图表扫已存的资源, 出清单 (网址 / 用到它的影片番号与字段 / 演员).

    ``mark=true`` 时命中占位表的行打 ``meta["placeholder"]`` (不删行、不删文件), 大小疑似的记进待审清单; 默认只出清单.
    """
    req = req or PlaceholderScanRequest()
    report = await scan_stored_resources(
        runtime.resource_store, repo, policy=size_policy_from_config(config.hot.scraping), mark=req.mark
    )
    return PlaceholderScanResponse(
        scanned=report.scanned,
        placeholders=[_hit(h) for h in report.placeholders[:_LIST_LIMIT]],
        suspects=[_hit(h) for h in report.suspects[:_LIST_LIMIT]],
        shared_hash=[_hit(h) for h in report.shared[:_LIST_LIMIT]],
        truncated=max(len(report.placeholders), len(report.suspects), len(report.shared)) > _LIST_LIMIT,
    )

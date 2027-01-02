"""占位图: 疑似占位待审清单、用户裁决、已存资源的一次性扫描 (见 ``media/placeholders.py``)."""

from typing import Literal

import structlog
from fastapi import APIRouter, HTTPException
from pydantic import BaseModel, ValidationError

from ...media.placeholder_auto import AutoReport, auto_adjudicate, undo_rule, undo_targets
from ...media.placeholder_scan import RowInfo, ScanHit, ScanReport, Usage, scan_stored_resources
from ...media.placeholders import size_policy_from_config
from ..deps import ConfigDep, RepoDep, RuntimeDep
from ..models.placeholders import (
    ConfirmedHash,
    PlaceholderAutoUndoPreview,
    PlaceholderAutoUndoRequest,
    PlaceholderAutoUndoResponse,
    PlaceholderAutoVerdict,
    PlaceholderReview,
    PlaceholderScanHit,
    PlaceholderScanRequest,
    PlaceholderScanResponse,
    PlaceholderUsage,
    PlaceholderVerdictRequest,
    PlaceholderVerdictResponse,
    SuspectedPlaceholder,
)
from ..support.seen import digest, require_seen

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

    (fork) 只给程序 / 脚本用, 界面没有入口.
    """
    req = req or PlaceholderScanRequest()
    policy = size_policy_from_config(config.hot.scraping)
    auto = AutoReport()

    async def augment(rows: list[RowInfo], usages: dict[str, list[Usage]], found: ScanReport) -> None:
        # (fork) 自动校准图源 / 同片别站比封面 / 同一网址多个番号共用 (``media/placeholder_auto.py``), 设置 scraping.placeholder_auto
        await auto_adjudicate(runtime.resource_store, repo, rows, usages, found, auto, policy=policy, apply=req.mark)

    report = await scan_stored_resources(
        runtime.resource_store,
        repo,
        policy=policy,
        mark=req.mark,
        augment=augment if config.hot.scraping.placeholder_auto else None,
    )
    return PlaceholderScanResponse(
        scanned=report.scanned,
        placeholders=[_hit(h) for h in report.placeholders[:_LIST_LIMIT]],
        suspects=[_hit(h) for h in report.suspects[:_LIST_LIMIT]],
        shared_hash=[_hit(h) for h in report.shared[:_LIST_LIMIT]],
        truncated=max(len(report.placeholders), len(report.suspects), len(report.shared)) > _LIST_LIMIT,
        calibrated=sorted(auto.calibrated),
        auto_verdicts=[
            PlaceholderAutoVerdict(rule=v.rule, sha256=v.sha256, url=v.url, verdict=v.verdict, basis=v.basis)
            for v in auto.verdicts
        ],
    )


@router.get("/auto-undo")
async def preview_auto_rule_undo(
    rule: Literal["calibrated", "same_as_other_site", "shared_url"], runtime: RuntimeDep
) -> PlaceholderAutoUndoPreview:
    """(fork) 撤销这条规则会动多少, 撤销时带回 ``seen``."""
    hashes, urls = await undo_targets(runtime.resource_store, rule)
    return PlaceholderAutoUndoPreview(verdicts=len(hashes), rows=len(urls), seen=digest([*hashes, *urls]))


@router.post("/auto-undo")
async def undo_auto_rule(req: PlaceholderAutoUndoRequest, runtime: RuntimeDep) -> PlaceholderAutoUndoResponse:
    """(fork) 撤销一条自动规则: 它的自动裁决移回待审清单, 它打的占位标记去掉 (不动文件). 要让它不再自动判, 关设置 scraping.placeholder_auto."""
    try:
        targets = await undo_targets(runtime.resource_store, req.rule)  # (fork) 只撤看到的那一批
        require_seen(req.seen, [*targets[0], *targets[1]])
        reverted, unmarked = await undo_rule(runtime.resource_store, req.rule, targets)
    except OSError as e:
        raise HTTPException(status_code=503, detail=f"待审清单暂时不能写入: {e}") from e
    return PlaceholderAutoUndoResponse(reverted_verdicts=reverted, unmarked_rows=unmarked)

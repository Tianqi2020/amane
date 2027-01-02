"""影片版本 (fork): 自动识别结果与手动选择. 业务见 ``amane.release_version``."""

import structlog
from fastapi import APIRouter, HTTPException

from ...aggregate.edition_decision import EditionTolerance
from ...config.manager import ReleaseVersionCategory
from ...db.models import Metadata
from ...enums import MetadataField
from ...lineage.first_layer import snapshot_sha
from ...release_version.detect import KIND_LABELS, SERVICE_LABELS, Detection, FileFacts, detect, runtime_product
from ...release_version.service import load_file_facts
from ...sources import runtime as sources_runtime
from ..deps import ConfigDep, RepoDep
from ..models.release_versions import ReleaseVersionChoiceRequest, ReleaseVersionInfo, ReleaseVersionProductItem

logger = structlog.get_logger()

router = APIRouter(prefix="/release-versions", tags=["release-versions"])


def _info(
    meta: Metadata,
    categories: list[ReleaseVersionCategory],
    detection: Detection,
    facts: FileFacts,
    manual: str | None,
) -> ReleaseVersionInfo:
    assert meta.id is not None
    names = [c.name for c in categories]
    matched = {p.key for p in detection.matched}
    return ReleaseVersionInfo(
        metadata_id=meta.id,
        detected=detection.name,
        basis=detection.basis,
        alternatives=detection.alternatives,
        undecided=detection.undecided,
        manual=manual,
        manual_known=manual is None or manual in names,
        effective=manual or detection.name,
        categories=names,
        manual_only=[c.name for c in categories if not (c.sites or c.services or c.kinds)],
        file_minutes=round(facts.seconds / 60, 1) if facts.seconds else None,
        products=[
            ReleaseVersionProductItem(
                site=p.site,
                service=SERVICE_LABELS[p.service] if p.service is not None else None,
                kind=KIND_LABELS[p.kind],
                runtime=p.runtime,
                matched=p.key in matched,
            )
            for p in detection.products
        ],
        category_minutes={
            c.name: product.runtime
            for c in categories
            if (product := runtime_product(detection, c, facts.seconds)) is not None and product.runtime
        },
    )


@router.get("/movie/{metadata_id}")
async def get_release_version(metadata_id: int, repo: RepoDep, config: ConfigDep) -> ReleaseVersionInfo:
    meta = await repo.get_metadata(metadata_id)
    if meta is None:
        raise HTTPException(status_code=404, detail="metadata not found")
    categories = config.hot.release_versions.categories
    facts = await load_file_facts(repo, metadata_id)
    detection = detect(
        meta.raw or {},
        categories,
        facts,
        runtime=meta.runtime,
        tolerance=EditionTolerance.from_settings(config.hot.video_info),
    )
    return _info(meta, categories, detection, facts, await repo.get_release_version_choice(metadata_id))


@router.put("/movie/{metadata_id}")
async def set_release_version(
    metadata_id: int, req: ReleaseVersionChoiceRequest, repo: RepoDep, config: ConfigDep
) -> ReleaseVersionInfo:
    """手动选版本或撤销. 选的版本有对应商品时, 片长改用那件商品的片长并锁定 (``choose_field_source``); 撤销时片长保持不动."""
    meta = await repo.get_metadata(metadata_id)
    if meta is None:
        raise HTTPException(status_code=404, detail="metadata not found")
    categories = config.hot.release_versions.categories
    category = next((c for c in categories if c.name == req.name), None)
    if req.name is not None and category is None:
        raise HTTPException(status_code=422, detail=f"登记表里没有版本「{req.name}」")
    facts = await load_file_facts(repo, metadata_id)
    detection = detect(
        meta.raw or {},
        categories,
        facts,
        runtime=meta.runtime,
        tolerance=EditionTolerance.from_settings(config.hot.video_info),
    )
    await repo.set_release_version_choice(metadata_id, req.name)
    if req.name is not None:
        await repo.drop_pending_edition_reviews(metadata_id)  # (fork) 版本已经由用户回答
    product = runtime_product(detection, category, facts.seconds) if category is not None else None
    if product is not None and (
        product.runtime != meta.runtime or (meta.field_sources or {}).get(MetadataField.RUNTIME) != product.key
    ):
        updated = await repo.choose_field_source(
            metadata_id,
            MetadataField.RUNTIME,
            product.key,
            product.runtime,
            payload_sha256=await snapshot_sha(sources_runtime.get_store(), meta, product.key),
            keep_locked=True,
        )
        meta = updated or meta
    logger.info("release version chosen", metadata_id=metadata_id, name=req.name)
    return _info(meta, categories, detection, facts, req.name)

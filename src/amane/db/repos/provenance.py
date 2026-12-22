from collections.abc import Collection, Mapping
from dataclasses import dataclass
from datetime import UTC, datetime
from typing import Any

from sqlalchemy import func
from sqlmodel import col, select

from ..models import Metadata, ScrapeProvenance, SortOrder
from ..review_sort import StaleProvenanceSortField, order_clauses
from .base import RepositoryMixinBase, acquire_write_lock


@dataclass(frozen=True, slots=True)
class StageEntry:
    fingerprint: str
    values: dict[str, Any]


@dataclass(frozen=True, slots=True)
class StageCounts:
    recorded: int
    """该步骤有记录的影片数."""
    stale_settings: int
    """记录的指纹属于「设置已更改」的那些."""
    stale_code: int
    """记录的代码版本与当前不同."""


@dataclass(frozen=True, slots=True)
class StaleRow:
    metadata_id: int
    number: str
    fingerprint: str
    recorded_at: str | None
    task_id: int | None
    code_version: str | None
    values: dict[str, Any]


@dataclass(frozen=True, slots=True)
class ProvenanceCounts:
    total: int
    """影片总数."""
    without_row: int
    """没有任何来历记录的影片数."""
    stages: dict[str, StageCounts]


def _fingerprint_of(stage: str) -> Any:
    return func.json_extract(col(ScrapeProvenance.stages), f"$.{stage}.fingerprint")


def _code_of(stage: str) -> Any:
    return func.json_extract(col(ScrapeProvenance.stages), f"$.{stage}.code_version")


class ProvenanceRepoMixin(RepositoryMixinBase):
    """刮削来历 (``ScrapeProvenance``): 步骤与指纹口径见 ``observability/provenance.py``."""

    async def record_provenance(
        self,
        metadata_id: int,
        *,
        code_version: str,
        task_id: int | None,
        stages: Mapping[str, StageEntry],
        drop: Collection[str] = (),
    ) -> None:
        """合并写入若干步骤的记录, 其余步骤保持原样; ``drop`` 里的步骤删掉旧记录 (本次没执行、旧记录已不对应库里的结果).

        影片已被删除时不写.
        """
        if not stages and not drop:
            return
        now = datetime.now(UTC)
        async with self._write_session() as session:
            await acquire_write_lock(session)
            if await session.get(Metadata, metadata_id) is None:
                return
            row = await session.get(ScrapeProvenance, metadata_id)
            if row is None:
                row = ScrapeProvenance(metadata_id=metadata_id, code_version=code_version)
            merged_stages = {k: v for k, v in row.stages.items() if k not in drop}
            merged_values = {k: v for k, v in row.values.items() if k not in drop}
            for stage, entry in stages.items():
                merged_stages[stage] = {
                    "fingerprint": entry.fingerprint,
                    "at": now.isoformat(),
                    "task_id": task_id,
                    "code_version": code_version,
                }
                merged_values[stage] = entry.values
            row.stages = merged_stages
            row.values = merged_values
            row.code_version = code_version
            row.task_id = task_id
            row.updated_at = now
            session.add(row)
            await session.commit()

    async def translate_stage_models(self) -> set[str]:
        """刮削来历里翻译阶段记的模型名 (``values.translate."llm.model"``) 的全部取值; 只读这一个键, ``values`` 里别的键 (含已脱敏的密钥键名) 不碰."""
        async with self._session() as session:
            rows = (
                await session.exec(
                    select(func.json_extract(col(ScrapeProvenance.values), '$.translate."llm.model"')).distinct()
                )
            ).all()
        return {str(r) for r in rows if isinstance(r, str) and r}

    async def get_provenance(self, metadata_id: int) -> ScrapeProvenance | None:
        async with self._session() as session:
            return await session.get(ScrapeProvenance, metadata_id)

    async def recorded_stage_values(self, stage: str) -> dict[str, dict[str, Any]]:
        """该步骤记过的每种指纹 -> 当时的设置值 (指纹相同则值相同, 各取一部影片的). 一种指纹对应一份设置, 种数很少."""
        recorded_fp = _fingerprint_of(stage)
        sample = (
            select(func.max(col(ScrapeProvenance.metadata_id))).where(recorded_fp.is_not(None)).group_by(recorded_fp)
        )
        async with self._session() as session:
            rows = (
                await session.exec(select(ScrapeProvenance).where(col(ScrapeProvenance.metadata_id).in_(sample)))
            ).all()
        return {str(row.stages[stage]["fingerprint"]): row.values.get(stage, {}) for row in rows}

    async def provenance_counts(
        self, stale_fingerprints: Mapping[str, Collection[str]], current_code: str
    ) -> ProvenanceCounts:
        """各步骤的记录数与过期数; 哪些指纹算过期由调用方判定 (``observability/provenance.py::StageJudge``),
        影片没有该步骤的记录时不计入过期."""
        async with self._session() as session:
            total = (await session.exec(select(func.count()).select_from(Metadata))).one()
            with_row = (await session.exec(select(func.count()).select_from(ScrapeProvenance))).one()
            stages: dict[str, StageCounts] = {}
            for stage, stale in stale_fingerprints.items():
                recorded_fp = _fingerprint_of(stage)
                recorded_code = _code_of(stage)
                recorded = (
                    await session.exec(
                        select(func.count()).select_from(ScrapeProvenance).where(recorded_fp.is_not(None))
                    )
                ).one()
                stale_settings = (
                    await session.exec(
                        select(func.count()).select_from(ScrapeProvenance).where(recorded_fp.in_(list(stale)))
                    )
                ).one()
                stale_code = (
                    await session.exec(
                        select(func.count())
                        .select_from(ScrapeProvenance)
                        .where(recorded_code.is_not(None), recorded_code != current_code)
                    )
                ).one()
                stages[stage] = StageCounts(recorded=recorded, stale_settings=stale_settings, stale_code=stale_code)
        return ProvenanceCounts(total=total, without_row=total - with_row, stages=stages)

    async def list_stale_provenance(
        self,
        stage: str,
        stale_fingerprints: Collection[str],
        *,
        limit: int,
        offset: int,
        sort: StaleProvenanceSortField | None = None,
        order: SortOrder | None = None,
    ) -> tuple[list[StaleRow], int]:
        """该步骤的指纹在 ``stale_fingerprints`` 里的影片, 默认按影片 id 升序 (``sort`` 给定时按所选字段, 同键仍按影片 id); 同时返回总数."""
        recorded_fp = _fingerprint_of(stage)
        condition = recorded_fp.in_(list(stale_fingerprints))
        async with self._session() as session:
            total = (await session.exec(select(func.count()).select_from(ScrapeProvenance).where(condition))).one()
            stmt = (
                select(ScrapeProvenance, col(Metadata.number))
                .join(Metadata, col(Metadata.id) == col(ScrapeProvenance.metadata_id))
                .where(condition)
                .order_by(
                    *order_clauses(
                        {
                            StaleProvenanceSortField.NUMBER: [col(Metadata.number)],
                            StaleProvenanceSortField.RECORDED_AT: [
                                func.json_extract(col(ScrapeProvenance.stages), f"$.{stage}.at")
                            ],
                        },
                        sort,
                        order,
                        [col(ScrapeProvenance.metadata_id)],
                    )
                )
                .limit(limit)
                .offset(offset)
            )
            rows: list[StaleRow] = []
            for provenance, number in (await session.exec(stmt)).all():
                entry = provenance.stages[stage]
                rows.append(
                    StaleRow(
                        metadata_id=provenance.metadata_id,
                        number=number,
                        fingerprint=entry["fingerprint"],
                        recorded_at=entry.get("at"),
                        task_id=entry.get("task_id"),
                        code_version=entry.get("code_version"),
                        values=provenance.values.get(stage, {}),
                    )
                )
        return rows, total

    async def list_stale_provenance_ids(self, stage: str, stale_fingerprints: Collection[str]) -> list[int]:
        """该步骤的指纹在 ``stale_fingerprints`` 里的全部影片 id, 升序 (不分页, 供按步骤整批重做)."""
        recorded_fp = _fingerprint_of(stage)
        async with self._session() as session:
            stmt = (
                select(col(ScrapeProvenance.metadata_id))
                .where(recorded_fp.in_(list(stale_fingerprints)))
                .order_by(col(ScrapeProvenance.metadata_id))
            )
            return list((await session.exec(stmt)).all())

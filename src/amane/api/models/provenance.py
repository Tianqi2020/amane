from datetime import datetime
from typing import Any, Self

from pydantic import BaseModel, Field, model_validator

from ...observability.provenance import ProvenanceStage


class ProvenanceStageSummary(BaseModel):
    stage: ProvenanceStage
    fingerprint: str = Field(description="当前设置下该步骤的指纹")
    recorded: int = Field(description="该步骤有记录的影片数")
    unrecorded: int = Field(description="该步骤没有记录的影片数; 可选步骤未执行过的影片同样计入")
    stale_settings: int = Field(description="记录后改过会影响结果的设置的影片数; 同一档 Claude 型号之间的版本升级不算")
    stale_code: int = Field(description="记录的代码版本与当前不同的影片数")


class ProvenanceSummaryResponse(BaseModel):
    code_version: str
    total: int = Field(description="影片总数")
    without_record: int = Field(description="没有任何来历记录的影片数")
    stages: list[ProvenanceStageSummary]


class StaleProvenanceItem(BaseModel):
    metadata_id: int
    number: str
    recorded_fingerprint: str
    recorded_at: datetime | None
    task_id: int | None
    code_version: str | None
    changed_keys: list[str] = Field(description="记录后改过、且会影响结果的设置路径, 升序")


class StaleProvenanceResponse(BaseModel):
    stage: ProvenanceStage
    fingerprint: str = Field(description="当前设置下该步骤的指纹")
    items: list[StaleProvenanceItem]
    total: int
    seen: str = Field(default="", description="(fork) 全部过期影片的清单版本, all_stale 重做时带回")


class ProvenanceRedoRequest(BaseModel):
    stage: ProvenanceStage
    metadata_ids: list[int] = Field(default_factory=list, description="要重做该步骤的影片; 与 all_stale 二选一")
    all_stale: bool = Field(default=False, description="该步骤当前设置已过期的全部影片")
    seen: str | None = Field(default=None, description="(fork) all_stale 时必填: 过期清单的 ``seen``")

    @model_validator(mode="after")
    def _one_scope(self) -> Self:
        if self.all_stale == bool(self.metadata_ids):
            raise ValueError("metadata_ids 与 all_stale 须二选一")
        return self


class ProvenanceRedoResponse(BaseModel):
    stage: ProvenanceStage
    requested: int = Field(description="本次选中的影片数 (all_stale 为当时过期的影片数)")
    dispatched: int = Field(description="新派发了任务的影片数")
    already_queued: int = Field(description="已有排队或在跑的同类任务、没有重复派发的影片数")
    no_file: int = Field(
        description="该步骤需要挂载文件 (旧 NFO 导入读视频旁的 NFO; 写 NFO 对库里的文件整理) 而没有可用文件的影片数"
    )
    missing: int = Field(description="影片已不存在的数")
    task_ids: list[int] = Field(description="新派发的任务 id")


class FieldChangeItem(BaseModel):
    """(fork) 影片一个字段的一次改动."""

    changed_at: datetime
    field: str
    before: Any = None
    after: Any = None
    source: str
    """任务类型或 ``manual``."""
    task_id: int | None = None
    operator: str | None = None
    """``manual`` 改动是谁做的 (``amane.operator_context``); 旧记录没有."""


class FieldChangesResponse(BaseModel):
    items: list[FieldChangeItem]

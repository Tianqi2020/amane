from datetime import datetime

from pydantic import BaseModel, Field

from ...observability.provenance import ProvenanceStage


class ProvenanceStageSummary(BaseModel):
    stage: ProvenanceStage
    fingerprint: str = Field(description="当前设置下该步骤的指纹")
    recorded: int = Field(description="该步骤有记录的影片数")
    unrecorded: int = Field(description="该步骤没有记录的影片数; 可选步骤未执行过的影片同样计入")
    stale_settings: int = Field(description="记录的指纹与当前不同的影片数")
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
    changed_keys: list[str] = Field(description="记录时与当前取值不同的设置路径, 升序")


class StaleProvenanceResponse(BaseModel):
    stage: ProvenanceStage
    fingerprint: str = Field(description="当前设置下该步骤的指纹")
    items: list[StaleProvenanceItem]
    total: int

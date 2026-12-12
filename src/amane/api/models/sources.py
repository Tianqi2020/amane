from pydantic import BaseModel, Field

from ...sources.purge import PurgePackage, PurgeReport, RestoreReport

__all__ = [
    "PurgePackage",
    "PurgeReport",
    "RestoreReport",
    "SourcesBackfillResponse",
    "SourcesPurgeListResponse",
    "SourcesPurgeRequest",
]


class SourcesPurgeRequest(BaseModel):
    dry_run: bool = Field(default=True, description="为真只预览 (默认), 不改任何数据、不写回收包; 为假才真清")


class SourcesPurgeListResponse(BaseModel):
    purges: list[PurgePackage] = Field(description="每次清理一项, 新的在前; 含已还原 / 已到期的")
    trash_retention_days: int = Field(description="回收包保留天数 (``trash.retention_days``); 0 表示不按时间到期")


class SourcesBackfillResponse(BaseModel):
    task_id: int = Field(description="提交的 SOURCES_BACKFILL 任务 id")

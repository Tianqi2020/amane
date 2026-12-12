from typing import Self

from pydantic import BaseModel, Field, model_validator

from ...config.manager import SourcesPurgeScope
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
    cutoff: str | None = Field(default=None, description="真清必填: 预览返回的 ``cutoff``, 后端按它重算")
    scope: SourcesPurgeScope | None = Field(default=None, description="真清必填: 预览返回的 ``scope``")
    resource_fetches: int | None = Field(
        default=None, ge=0, description="真清必填: 预览返回的 ``resource_fetches``; 重算对不上就 409"
    )
    snapshots: int | None = Field(
        default=None, ge=0, description="真清必填: 预览返回的 ``snapshots``; 重算对不上就 409"
    )

    @model_validator(mode="after")
    def _confirmation_complete(self) -> Self:
        if not self.dry_run and (
            self.cutoff is None or self.scope is None or self.snapshots is None or self.resource_fetches is None
        ):
            raise ValueError("真清必须带上预览得到的 cutoff、scope、snapshots 和 resource_fetches")
        return self


class SourcesPurgeListResponse(BaseModel):
    purges: list[PurgePackage] = Field(description="每次清理一项, 新的在前; 含已还原 / 已到期的")
    trash_retention_days: int = Field(description="回收包保留天数 (``trash.retention_days``); 0 表示不按时间到期")
    unrecorded_packages: list[str] = Field(
        default_factory=list,
        description="回收包目录里清理记录没有登记的 ``purged-*.tar.zst`` (只列出, 不自动删: 可能是唯一的一份数据)",
    )


class SourcesBackfillResponse(BaseModel):
    task_id: int = Field(description="提交的 SOURCES_BACKFILL 任务 id")

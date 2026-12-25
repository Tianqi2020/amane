from typing import Self

from pydantic import BaseModel, Field, model_validator

from ...config.manager import SourcesPurgeScope
from ...handlers.models import PagesCheckItemRow
from ...sources.purge import PurgePackage, PurgeReport, RestoreReport

__all__ = [
    "PagesCheckItemsResponse",
    "PagesCheckRescrapeRequest",
    "PagesCheckRescrapeResponse",
    "PurgePackage",
    "PurgeReport",
    "RestoreReport",
    "SourcesBackfillResponse",
    "SourcesPagesCheckResponse",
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
    ids_digest: str | None = Field(
        default=None,
        description="真清必填: 预览返回的 ``ids_digest`` (待删行 id 集合的 sha256); 重算对不上 (条数一样、行换了一批) 就 409",
    )
    retention_days: int | None = Field(
        default=None, ge=1, description="真清必填: 预览返回的 ``retention_days``; 清理记录里记这个值"
    )

    @model_validator(mode="after")
    def _confirmation_complete(self) -> Self:
        if not self.dry_run and (
            self.cutoff is None
            or self.scope is None
            or self.snapshots is None
            or self.resource_fetches is None
            or self.ids_digest is None
            or self.retention_days is None
        ):
            raise ValueError(
                "真清必须带上预览得到的 cutoff、scope、snapshots、resource_fetches、ids_digest 和 retention_days"
            )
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


class SourcesPagesCheckResponse(BaseModel):
    task_id: int = Field(description="提交的 SOURCES_PAGES_CHECK 任务 id")


class PagesCheckItemsResponse(BaseModel):
    task_id: int
    total: int = Field(description="按类别 / 站点过滤后的总数 (实时核对的结果, 可能与任务当时的结果略有出入)")
    page: int
    page_size: int
    items: list[PagesCheckItemRow]


class PagesCheckRescrapeRequest(BaseModel):
    category: str = Field(
        description="要补抓的类别: hash_only_orphan / lost / snapshot_no_page_backfill / snapshot_no_page_observed"
    )
    site: str = Field(description="站点键 (``javlibrary``、``r18dev:jp`` 等); 补抓只请求这个站")
    limit: int = Field(
        default=50, ge=1, le=500, description="最多补抓几部 (按番号去重后, 跳过已有排队中或运行中刮削的番号)"
    )
    dry_run: bool = Field(default=False, description="(fork) 只算这次会补抓几部 (``submitted``), 不排任务")


class PagesCheckRescrapeResponse(BaseModel):
    submitted: int
    task_ids: list[int]

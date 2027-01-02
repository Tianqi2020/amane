from pydantic import BaseModel, ConfigDict, Field

from ...db.models import FacetKind


class OrphanCleanupRequest(BaseModel):
    model_config = ConfigDict(extra="forbid")  # (fork) 写错键名回 422, 不按「没给」执行

    dry_run: bool = Field(default=True, description="为真只统计不删除 (默认); 为假才删除")
    kinds: list[FacetKind] | None = Field(
        default=None,
        description="要处理的种类 (actor / director / tag / studio / publisher (发行商 / 厂牌) / series); 缺省为全部",
    )
    seen: str | None = Field(default=None, description="真删时必填: 预演给的清单版本; 之后清单变了返回 409")


class OrphanItem(BaseModel):
    id: int
    name: str


class OrphanKindReport(BaseModel):
    kind: FacetKind
    total: int = Field(description="可删的孤儿总数 (没有影片引用且用户没动过)")
    items: list[OrphanItem] = Field(description="清单, 最多前 200 条; 完整数量见 total")
    truncated: bool
    unreferenced: int = Field(description="没有影片引用的总数, 含因用户动过而保留的")
    protected: dict[str, int] = Field(description="没有影片引用但保留的数量, 按原因 (一个实体可能计入多个原因)")
    deleted: int = Field(default=0, description="实际删除数; dry_run 时为 0")


class RescueFilledListResponse(BaseModel):
    count: int = Field(description="现在是自动结案的兜底失败行数")
    seen: str = Field(description="清单版本, 撤销时带回")


class RescueFilledRevertRequest(BaseModel):
    model_config = ConfigDict(extra="forbid")

    seen: str


class RescueFilledRevertResponse(BaseModel):
    reopened: int = Field(description="恢复成未解决的兜底失败行数 (resolved_by=filled_elsewhere 的)")


class OrphanCleanupResponse(BaseModel):
    dry_run: bool
    kinds: list[OrphanKindReport]
    deleted_total: int = 0
    seen: str = ""
    """(fork) 预演的清单版本, 真删时带回."""
    backup: str | None = Field(default=None, description="删除前生成的数据库备份路径; dry_run 时为空")

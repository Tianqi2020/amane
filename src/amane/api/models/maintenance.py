from pydantic import BaseModel, Field

from ...db.models import FacetKind


class OrphanCleanupRequest(BaseModel):
    dry_run: bool = Field(default=True, description="为真只统计不删除 (默认); 为假才删除")
    kinds: list[FacetKind] | None = Field(
        default=None,
        description="要处理的种类 (actor / director / tag / studio / publisher (发行商 / 厂牌) / series); 缺省为全部",
    )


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


class RescueFilledRevertResponse(BaseModel):
    reopened: int = Field(description="恢复成未解决的兜底失败行数 (resolved_by=filled_elsewhere 的)")


class RestoredOrphan(BaseModel):
    """(fork) 放回一个条目的结果."""

    missing: int = Field(description="没能写回的连带记录行数 (别名、纠正记录等)")


class OrphanCleanupResponse(BaseModel):
    dry_run: bool
    kinds: list[OrphanKindReport]
    deleted_total: int = 0
    backup: str | None = Field(default=None, description="删除前生成的数据库备份路径; dry_run 时为空")
    archive: str | None = Field(
        default=None, description="被删实体的整行留档 (jsonl, 每行一个实体, 可据此追溯或重建); dry_run 时为空"
    )


class ArchivedOrphan(BaseModel):
    """(fork) 清理留档里的一个条目; 放回时原样带回."""

    file: str
    kind: FacetKind
    id: int
    name: str

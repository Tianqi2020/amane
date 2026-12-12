"""r18dev 本地库里的片商 (derived_maker) 与厂牌 (derived_label): 给「同步片商 / 厂牌名」读牌子的名字."""

from sqlalchemy import text

from ...db.facet_names import R18_TABLES, R18Row
from ...db.models import FacetKind
from .database import R18Database

__all__ = ["load_brand_rows"]


async def load_brand_rows(db: R18Database, kind: FacetKind) -> list[R18Row]:
    """整张表读出 (六千到一万多行); 查询失败照常抛出, 由调用方决定怎么降级."""
    table = R18_TABLES[kind]  # 来自硬编码常量, 非用户输入
    async with db.session() as session:
        result = await session.execute(text(f"SELECT id, name_ja, name_en FROM {table} ORDER BY id"))
        return [R18Row(id=int(i), name_ja=ja, name_en=en) for i, ja, en in result.all()]

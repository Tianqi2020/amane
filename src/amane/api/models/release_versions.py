"""影片版本 (fork) 的接口模型."""

from pydantic import BaseModel, Field


class ReleaseVersionProductItem(BaseModel):
    site: str
    service: str | None = Field(description="柜台: 配信 / 通販 / 租赁; 认不出为空")
    kind: str = Field(description="版次 (普通版 / 特典版 / 重制版 …)")
    runtime: int | None
    matched: bool = Field(description="与文件时长 (或影片片长) 对得上")


class ReleaseVersionInfo(BaseModel):
    """一部片的版本: 自动识别结果与手动选择. 版本只在程序内部用, 不写入 NFO."""

    metadata_id: int
    detected: str | None = Field(description="自动识别的版本; 认不出为空")
    basis: str = Field(description="识别依据")
    alternatives: list[str] = Field(description="片长相同、分不出的其它版本")
    undecided: bool = Field(description="原版与重制版分不出")
    manual: str | None = Field(description="手动选的版本; 没选为空")
    manual_known: bool = Field(description="手动选的版本仍在登记表里")
    effective: str | None = Field(description="生效的版本: 手动选的优先, 否则自动识别的")
    categories: list[str] = Field(description="登记表里的全部版本 (按顺序)")
    manual_only: list[str] = Field(description="只能手动选的版本 (条件都留空)")
    file_minutes: float | None = Field(description="文件实测时长 (分)")
    products: list[ReleaseVersionProductItem] = Field(description="各来源代表的商品")
    category_minutes: dict[str, int] = Field(
        description="选这个版本时片长取自的那件商品的片长 (分, 同手动选择时的取法); 没有对应商品的版本不列"
    )


class ReleaseVersionChoiceRequest(BaseModel):
    name: str | None = Field(description="手动选的版本名; 为空时撤销手动选择, 回到自动识别")

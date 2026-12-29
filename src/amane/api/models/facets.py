from datetime import datetime
from enum import StrEnum
from typing import Literal

from pydantic import BaseModel, Field, field_validator

from ...utils.collections import unique_ids
from .facet_covers import FacetCoverResponse  # (fork)
from .user_tags import UserTagResponse


class FacetResponse(BaseModel):
    id: int
    name: str
    count: int
    #: 不支持收藏的分类恒为假.
    is_favorite: bool
    #: (fork) 仅系列: 补全页上的正片总数 (「N/X 部」的 X); 没有补全数据时为空. 只在列表与单项读取时给.
    series_total: int | None = None
    #: (fork) 仅系列: X 里拥有的部数 (「N/X 部」的 N, 限定版与正片合算 1); 与 ``series_total`` 同时给或同时为空.
    series_owned: int | None = None
    #: (fork, 12-21 系列门槛) 仅系列: 还没激活 (本库只有 1 部, 「1 部, 未成系列」); 别的分类恒为假.
    inactive: bool = False
    #: (fork) 仅演员搜索: 展示名对不上搜索词时, 是靠哪个别名或中文名找到的.
    matched_name: str | None = None


class FacetBatchAction(StrEnum):
    """分类批量动作; 三个动作都是整体赋值且幂等.

    不设逐项取反 (toggle): 多选混合态下点「收藏」必须保持收藏, 取反会取消已收藏的条目. 枚举是
    动作信封的扩展位, 新增动作时 ``FacetBatchResponse`` 的字段按动作解释.
    """

    FAVORITE = "favorite"
    UNFAVORITE = "unfavorite"
    DELETE = "delete"


class FacetBatchRequest(BaseModel):
    """对一批分类执行同一个动作; 重复 id 去重, 使结果计数以去重后的条目数为准."""

    facet_ids: list[int] = Field(min_length=1, max_length=1000, description="分类 ID 列表")
    action: FacetBatchAction = Field(description="favorite 置为已收藏, unfavorite 置为未收藏, delete 删除; 三者均幂等")
    add_rule: bool = Field(
        default=False,
        description="仅 delete 生效, 其余动作静默忽略: 整批统一写入剔除规则, 后续刮削不再复活这些名字",
    )

    @field_validator("facet_ids")
    @classmethod
    def _normalize(cls, value: list[int]) -> list[int]:
        return unique_ids(value)


class FacetBatchResponse(BaseModel):
    """批量动作的结果计数, 字段按 action 解释; 三个已实现动作下三者之和等于去重后的条目数.

    `delete` 下 `unchanged` 恒为 0: 删掉的实体不存在「已处于目标态」.
    """

    changed: int = Field(description="收藏位或实体确实发生写入的分类数; delete 下为实际删除数")
    unchanged: int = Field(description="已处于目标取值的分类数; delete 下恒为 0")
    missing: int = Field(description="不存在的分类 id 数")


class FacetRuleBatchRequest(BaseModel):
    """批量删除规则; 重复 id 去重, 使结果计数以去重后的条目数为准.

    动作不进 body: 规则只有删除一种批量动作, 动作因此写在路径上.
    """

    rule_ids: list[int] = Field(min_length=1, max_length=1000, description="规则 ID 列表")

    @field_validator("rule_ids")
    @classmethod
    def _normalize(cls, value: list[int]) -> list[int]:
        return unique_ids(value)


class FacetRuleBatchResponse(BaseModel):
    """规则批量删除的结果计数; ``deleted`` 与 ``missing`` 之和等于去重后的规则 id 数."""

    deleted: int = Field(description="实际删除的规则数")
    missing: int = Field(description="不存在或不属于该分类的规则 id 数")


class FacetListResponse(BaseModel):
    items: list[FacetResponse]
    total: int
    #: (fork) 只在请求带 ``with_cover`` 时给出: 本页有带海报影片的分类各一项.
    covers: list[FacetCoverResponse] | None = None


class UserTagsCreateRequest(BaseModel):
    """批量取回或新建用户标签; 名称去重, 已存在的名称直接复用."""

    names: list[str] = Field(min_length=1, description="用户标签名称列表")

    @field_validator("names")
    @classmethod
    def _normalize(cls, value: list[str]) -> list[str]:
        unique = list(dict.fromkeys(name.strip() for name in value if name.strip()))
        if not unique:
            raise ValueError("名称不能为空")
        return unique


class UserTagsCreateResponse(BaseModel):
    items: list[UserTagResponse] = Field(description="与入参同序的标签")
    created: int = Field(description="本次新建的数量; 其余为已存在的名称")


class FacetRenameRequest(BaseModel):
    name: str = Field(min_length=1, description="新名称")
    reorganize: bool = Field(default=False, description="同步 NFO 后按模板整理受影响的文件 (会挪动文件夹)")


class FacetMergeRequest(BaseModel):
    target_id: int
    source_ids: list[int] = Field(min_length=1, max_length=1000, description="待合并的来源 facet id 列表")
    reorganize: bool = Field(default=False, description="同步 NFO 后按模板整理受影响的文件 (会挪动文件夹)")


class LockedPendingItem(BaseModel):
    """(fork) 用户锁住而统一写法没改的一部片."""

    metadata_id: int
    number: str
    before: list[str] = Field(description="库里现值 (标量分类至多一个元素)")
    after: list[str] = Field(description="统一写法会改成的值")


class LockedPendingResponse(BaseModel):
    items: list[LockedPendingItem]


class LockedPendingChange(BaseModel):
    """用户确认的一处: 原样带回清单里看到的改前改后."""

    metadata_id: int
    before: list[str]
    after: list[str]


class LockedPendingApplyRequest(BaseModel):
    items: list[LockedPendingChange] = Field(min_length=1, max_length=10000)


class LockedPendingApplyResponse(BaseModel):
    changed: int
    skipped: int = Field(description="确认之后值已经变了、没有改的处数")


class FacetRuleResponse(BaseModel):
    id: int
    kind: str
    source_name: str
    action: str
    target_name: str | None = None
    origin: str = Field(
        default="manual", description="manual 人手建的; r18dev 「同步片商 / 厂牌名」按 r18dev 牌子算出的"
    )
    evidence: dict[str, object] | None = Field(
        default=None, description="自动规则的依据 (r18dev 的表与 id、导入时间、代码版本)"
    )
    created_at: datetime | None = None
    updated_at: datetime | None = None


class FacetRuleListResponse(BaseModel):
    items: list[FacetRuleResponse]
    total: int = Field(default=0, description="符合筛选 (来路、搜索) 的规则总数; items 只有当页")
    counts: dict[str, int] = Field(
        default_factory=dict, description="这个分类各来路 (manual / r18dev) 的规则总条数, 不受搜索影响"
    )


class UnmappedByFilmBrand(BaseModel):
    name: str = Field(description="牌子的显示名; 牌子被跳过时是它的第一个名字")
    ids: list[int] = Field(description="r18dev 里的行 id (同一牌子的几行都列出)")
    films: int = Field(description="这个名字下指向这个牌子的片数")
    usable: bool = Field(
        description="牌子可用 (有唯一显示名, 或只因显示名被占而被跳过但争用的牌子不在库里); 为假的牌子不写规则、不改片"
    )


class UnmappedByFilm(BaseModel):
    """这个名字下每部片按番号在 r18dev 里反查牌子 (maker_id / label_id) 的统计."""

    films: int = Field(description="库里带这个名字的片数")
    resolved: int = Field(description="认到牌子的片数")
    not_in_r18: int = Field(description="r18dev 没有的片数")
    no_brand: int = Field(description="r18dev 有片但没有牌子编号的片数")
    brands: list[UnmappedByFilmBrand] = Field(description="认到的牌子, 每个牌子几部片")
    name_brands: int = Field(description="名字本身在 r18dev 里对应几个牌子 (按比对键); 0 表示 r18dev 没有这个名字")


class UnmappedFacetName(BaseModel):
    name: str
    count: int = Field(description="影片数")
    reason: Literal[
        "none",
        "multiple",
        "manual_conflict",
        "not_in_r18",
        "no_brand_in_r18",
        "contested_in_library",
        "split",
        "by_film_conflict",
        "owner_mismatch",
        "reverted_skip",
        "no_en_name",
        "en_name_taken",
    ] = Field(
        description=(
            "none: r18dev 里没有这个名字; multiple: 对应多个牌子, 对应关系不唯一; "
            "manual_conflict: 所属牌子的显示名来自手动规则、却属于别的牌子 (或显示名自己有手动规则), 不新写规则也不并入, 交人定; "
            "not_in_r18: 按片反查, 这些片 r18dev 都没有; "
            "no_brand_in_r18: 按片反查, r18dev 有片但没有牌子编号 (或同一个番号对应几个牌子、年份又对不上, 分不清); "
            "contested_in_library: 片指向的牌子的所有显示名写法都被别的 r18dev 牌子占着, 而争用的牌子在库里也有, 不猜; "
            "split: 认到牌子的片已按片改了 (片指向多个牌子, 或认到的片太少不写名字级规则), 仍剩认不到的片; "
            "by_film_conflict: 已有按片规则的来源名又出现在库里, 却有片指向别的牌子, 规则保留、片不动; "
            "owner_mismatch: 名字本身属于某些 r18dev 牌子, 片在 r18dev 里指向的却是别的牌子 (不是这个名字的拥有者), 不猜、不改; "
            "reverted_skip: 所属牌子的同步被撤回过, 不动规则、不改名, 清掉「撤销过」标记后才重新处理; "
            "no_en_name: 认得出牌子但 r18dev 没有英文名, 保持日文; "
            "en_name_taken: 认得出牌子但英文名和别的牌子撞了, 保持日文"
        )
    )
    by_film: UnmappedByFilm | None = Field(
        default=None, description="按片反查的统计; 没做按片反查 (排除名单、手动冲突、没有影片) 的名字为空"
    )


class UnmappedFacetResponse(BaseModel):
    """库里在用的片商 / 厂牌名中没有 r18dev 对应或对应不唯一的 (保持原名, 待人工补表)."""

    available: bool = Field(description="r18dev 已配置且可读; 否则清单为空")
    items: list[UnmappedFacetName]
    total: int


class FacetNameRevertResponse(BaseModel):
    """撤回过某次「同步片商 / 厂牌名」的标记: 之后的同步跳过名字落在 ``names_sample`` 里 (按比对键) 的牌子."""

    id: int
    kind: str
    task_id: int | None = Field(description="被撤回的同步任务号")
    names_sample: list[str] = Field(description="涉及的名字样例")
    name_count: int = Field(description="涉及的名字数 (比对键)")
    created_at: datetime


class FacetNameRevertListResponse(BaseModel):
    items: list[FacetNameRevertResponse]


class FacetFilmRuleResponse(BaseModel):
    """逐片结论: 这部片的片商 / 发行商字段写着 ``source_name`` 时改成 ``target_name`` (只管这一部片, 重刮时照此写回)."""

    id: int
    kind: str
    metadata_id: int
    number: str | None = Field(description="影片番号 (影片已不在时为空)")
    source_name: str
    target_name: str
    task_id: int | None = Field(description="写入 (或最后一次改写) 它的同步任务号")
    created_at: datetime = Field(
        description="写入时间: 这一行写进表的时间 (改写目标时不更新; 撤回补回的行按补回的时间); task_id 是最后一次写它的任务"
    )


class FacetFilmRuleListResponse(BaseModel):
    items: list[FacetFilmRuleResponse]
    total: int

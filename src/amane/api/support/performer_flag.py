"""变性/伪娘类演员标记 (fork): 存储的标记 -> 接口模型."""

from ...db.repos.performer_flags import StoredFlag
from ...performer_flag.kinds import FlagLevel, PerformerCategory
from ..models.performer_flag import PerformerFlagBasis, PerformerFlagInfo


def flag_info(flag: StoredFlag, *, include_silent: bool = False) -> PerformerFlagInfo | None:
    """不提示的标记 (单名演员只同名) 默认不进列表与详情; 按片库筛选查询时 (``include_silent``) 也返回, 让「只同名」筛出来的片卡看得到依据."""
    if not flag.prompted and not include_silent:
        return None
    return PerformerFlagInfo(
        level=FlagLevel(flag.level),
        prompted=flag.prompted,
        categories=[PerformerCategory(c) for c in flag.categories],
        category_conflict=flag.category_conflict,
        evidence=list(flag.evidence),
        category_bases=[PerformerFlagBasis(**b) for b in flag.category_bases],
    )

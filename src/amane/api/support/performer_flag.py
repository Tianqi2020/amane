"""竿あり演员标记 (fork): 存储的标记 -> 接口模型."""

from ...db.repos.performer_flags import StoredFlag
from ...performer_flag.kinds import FlagLevel, PerformerCategory
from ..models.performer_flag import PerformerFlagBasis, PerformerFlagInfo


def flag_info(flag: StoredFlag) -> PerformerFlagInfo | None:
    """不提示的标记 (单名演员只同名) 不进列表与详情; 只在「只同名」筛选里能查到."""
    if not flag.prompted:
        return None
    return PerformerFlagInfo(
        level=FlagLevel(flag.level),
        prompted=flag.prompted,
        categories=[PerformerCategory(c) for c in flag.categories],
        category_conflict=flag.category_conflict,
        evidence=list(flag.evidence),
        category_bases=[PerformerFlagBasis(**b) for b in flag.category_bases],
    )

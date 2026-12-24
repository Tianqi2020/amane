"""合集识别 (fork) 的列表徽标."""

from pydantic import BaseModel, Field

from ...compilation.kinds import CompilationKind, LinkLevel, SourcePresence


class CompilationBadge(BaseModel):
    """一部合集的种类与收录情况."""

    kind: CompilationKind
    total: int = Field(description="收录的部数, 不含可能的与用户去掉的")
    in_library: int = Field(description="其中片库里有的")
    level: LinkLevel | None = Field(description="名单里最可靠的一条; 没找到名单为空")
    presence: SourcePresence | None = Field(description="组成它的片在不在库里; 没找到名单为空")

from pydantic import BaseModel, ConfigDict, Field


class TestModeLibraryCount(BaseModel):
    __test__ = False

    library_id: int | None = None
    """库外条目 (链接树等) 没有所属库."""
    library_name: str | None = None
    entries: int


class TestModeResidue(BaseModel):
    __test__ = False

    path: str
    bytes: int


class TestModeStatusResponse(BaseModel):
    __test__ = False

    enabled: bool
    """热配置里的开关; 关闭后账本仍在, 仍可撤回或清空."""
    entries: int
    through_seq: int = 0
    """(fork) 账本现在到第几条; 撤回与清空记录要带回, 之后又有新记录就不做."""
    libraries: list[TestModeLibraryCount]
    storage_bytes: int
    """存放处 (.amane_undo) 里保留的原文件占用."""
    undo_running: bool
    undo_held: bool = False
    """(fork) 撤回只是排着队、现在认领不了 (队列暂停或类型被挡住)."""
    """有撤回任务在排队或运行."""
    residues: list[TestModeResidue] = []
    """库根 ``.amane_undo`` 下账本没记的存放目录 (清空记录时没删净的, 或账本丢失后遗留的)."""


class TestModeSeenRequest(BaseModel):
    """(fork) 用户确认时看到的账本."""

    __test__ = False
    model_config = ConfigDict(extra="forbid")

    through_seq: int


class TestModeClearResiduesRequest(BaseModel):
    """(fork) 只清界面上列出的这几个残留目录."""

    __test__ = False
    model_config = ConfigDict(extra="forbid")

    paths: list[str] = Field(min_length=1)


class TestModeUndoResponse(BaseModel):
    __test__ = False

    task_id: int


class TestModeCommitResponse(BaseModel):
    __test__ = False

    removed_stores: int
    """被永久删除的存放处个数."""
    orphans: list[str] = []
    """记录已清掉但没能删净的存放目录 (孤儿), 需要手动处理."""


class TestModeClearResiduesResponse(BaseModel):
    __test__ = False

    removed: int
    failed: list[str] = []

from pydantic import BaseModel


class TestModeLibraryCount(BaseModel):
    __test__ = False

    library_id: int | None = None
    """库外条目 (链接树等) 没有所属库."""
    library_name: str | None = None
    entries: int


class TestModeStatusResponse(BaseModel):
    __test__ = False

    enabled: bool
    """热配置里的开关; 关闭后账本仍在, 仍可撤回或清空."""
    entries: int
    libraries: list[TestModeLibraryCount]
    storage_bytes: int
    """存放处 (.amane_undo) 里保留的原文件占用."""
    undo_running: bool
    """有撤回任务在排队或运行."""


class TestModeUndoResponse(BaseModel):
    __test__ = False

    task_id: int


class TestModeCommitResponse(BaseModel):
    __test__ = False

    removed_stores: int
    """被永久删除的存放处个数."""
    orphans: list[str] = []
    """记录已清掉但没能删净的存放目录 (孤儿), 需要手动处理."""

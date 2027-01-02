"""(fork) 「有条目可能变空了」的标记: 影片删除、分类合并 / 删除、任务做完时置位, 定期清理 (``scheduler/orphan_sweep.py``) 取走.

进程内的一个标记就够: 重启丢掉也有启动后的那次清理和每天一次的补漏."""

_requested = False


def request_orphan_sweep() -> None:
    global _requested  # noqa: PLW0603 进程级标记, 删库内容的各处置位、清理任务取走
    _requested = True


def take_orphan_sweep_request() -> bool:
    global _requested
    requested, _requested = _requested, False
    return requested

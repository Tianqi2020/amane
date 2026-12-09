"""暂停库监控对指定目录的反应.

测试模式「全部还原」先把文件挪回原处、最后才把数据库路径改回: 这段时间里库监控看到的是「新文件」,
会新建一行并按库的自动化去刮削 / 整理, 原来的行成了幽灵记录. 还原期间让监控忽略受影响库的目录;
还原结束后各库另排一次 REFRESH 补上这段时间里真正新增的文件.

与账本一样是进程级单例, 监控 (scheduler) 与 handler 之间不必互相持有引用.
"""

import asyncio
import contextlib
from collections import Counter
from collections.abc import AsyncGenerator, Iterable

from ..utils.path import path_is_under, path_key

DEFAULT_GRACE_SECONDS = 10.0
"""还原结束后继续忽略的最短时长: 文件系统事件有防抖与延迟, 退出得太快会让迟到的事件漏进来."""


def grace_for_debounce(debounce_seconds: float) -> float:
    """宽限期随监控的防抖时长走: 至少 10 秒, 防抖时长的两倍再加 2 秒."""
    return max(DEFAULT_GRACE_SECONDS, debounce_seconds * 2 + 2)


class WatchSuspension:
    def __init__(self) -> None:
        self._roots: Counter[str] = Counter()
        self.grace = DEFAULT_GRACE_SECONDS

    def is_suspended(self, path: str | object) -> bool:
        """路径是否位于被暂停的目录之下."""
        return any(path_is_under(str(path), root) for root in self._roots)

    def reset(self) -> None:
        """清空全部暂停并恢复默认宽限期 (测试隔离用: 单例随进程活着, 事件循环关掉后 call_later 不会再解除)."""
        self._roots.clear()
        self.grace = DEFAULT_GRACE_SECONDS

    @property
    def active(self) -> bool:
        return bool(self._roots)

    def _add(self, roots: Iterable[str]) -> list[str]:
        keys = [path_key(root) for root in roots]
        self._roots.update(keys)
        return keys

    def _remove(self, keys: Iterable[str]) -> None:
        for key in keys:
            self._roots[key] -= 1
            if self._roots[key] <= 0:
                del self._roots[key]

    @contextlib.asynccontextmanager
    async def suspend(self, roots: Iterable[str], *, grace: float | None = None) -> AsyncGenerator[None]:
        """暂停 ``roots`` 下的监控反应; 退出后再延迟 ``grace`` 秒 (默认 ``self.grace``) 才恢复, 不阻塞退出."""
        keys = self._add(roots)
        grace = self.grace if grace is None else grace
        try:
            yield
        finally:
            if grace > 0:
                try:
                    asyncio.get_running_loop().call_later(grace, self._remove, keys)
                except RuntimeError:
                    self._remove(keys)
            else:
                self._remove(keys)


_SUSPENSION = WatchSuspension()


def get_watch_suspension() -> WatchSuspension:
    return _SUSPENSION

"""内存里的 115 云下载 (``CloudDownloadApi``): 下好的文件直接出现在 ``FakeCloud115`` 里."""

from __future__ import annotations

import hashlib
from dataclasses import dataclass, field, replace
from datetime import UTC, datetime
from typing import TYPE_CHECKING, Literal

from amane.cloud115.api import Rejected
from amane.cloud115.cloud_download.api import (
    AddedLink,
    AddOutcome,
    CloudQuota,
    CloudTask,
    CloudTaskPage,
    CloudTaskStatus,
)
from amane.cloud115.cloud_download.links import content_key

if TYPE_CHECKING:
    from collections.abc import Mapping, Sequence

    from ..repack.bench import DiskCourier


def magnet(name: str) -> str:
    return f"magnet:?xt=urn:btih:{hashlib.sha1(name.encode()).hexdigest()}&dn={name}"


def ed2k(name: str, size: int = 5) -> str:
    return f"ed2k://|file|{name}|{size}|{hashlib.md5(name.encode()).hexdigest()}|/"


@dataclass
class FakeLinks:
    courier: DiskCourier
    seeds: dict[str, Mapping[str, bytes]] = field(default_factory=dict)
    """``content_key`` → 下好后出现的文件 (相对路径 → 内容). 不在里面的一直没有进度."""
    dead: set[str] = field(default_factory=set)
    """115 报下载失败的."""
    slow: set[str] = field(default_factory=set)
    """进度停在 40% 的."""
    outcomes: dict[str, AddedLink] = field(default_factory=dict)
    """``content_key`` → 交链接时固定这样回."""
    result: Literal["own", "none", "folder", "unknown"] = "own"
    """下完后任务给的文件编号: 那一项自己、没有、所在文件夹、对不上."""
    tasks: dict[str, CloudTask] = field(default_factory=dict)
    left: int = 100
    canceled: list[str] = field(default_factory=list)
    added: list[tuple[str, ...]] = field(default_factory=list)
    pages: int = 0

    def seed(self, url: str, files: Mapping[str, bytes]) -> str:
        self.seeds[content_key(url)] = files
        return url

    async def quota(self) -> CloudQuota:
        return CloudQuota(self.left, self.left)

    async def add(self, urls: Sequence[str], folder_id: str) -> list[AddedLink]:
        self.added.append(tuple(urls))
        added = [self._add(url, folder_id) for url in urls]
        if len(added) == 1 and added[0].outcome is AddOutcome.EXISTS:
            return [replace(added[0], info_hash=None)]  # 115 只收到一条重复的时, 不说是哪个任务
        return added

    def _add(self, url: str, folder_id: str) -> AddedLink:
        key = content_key(url)
        if (fixed := self.outcomes.get(key)) is not None:
            return replace(fixed, url=url)
        if key in self.tasks:
            return AddedLink(url, AddOutcome.EXISTS, key, "任务已存在", 10008)
        self.left -= 1
        self.tasks = {
            key: CloudTask(
                key, key, CloudTaskStatus.RUNNING, 0, 100, url, folder_id=folder_id, added_at=datetime.now(UTC)
            ),
            **self.tasks,
        }
        return AddedLink(url, AddOutcome.ADDED, key)

    async def page(self, number: int) -> CloudTaskPage:
        self.pages += 1
        for key, task in self.tasks.items():
            if task.status is not CloudTaskStatus.RUNNING:
                continue
            if key in self.dead:
                self.tasks[key] = replace(task, status=CloudTaskStatus.FAILED)
            elif key in self.seeds:
                name, entry_id = self._drop(task)
                given = {"own": entry_id, "none": None, "folder": task.folder_id, "unknown": "0"}[self.result]
                done = replace(task, status=CloudTaskStatus.DONE, percent=100)
                self.tasks[key] = replace(done, name=name, entry_id=given)
            elif key in self.slow:
                self.tasks[key] = replace(task, percent=40)
        return CloudTaskPage(list(self.tasks.values()), 1)

    def _drop(self, task: CloudTask) -> tuple[str, str]:
        """一个文件直接放, 几个文件放在各自的文件夹里; 返回那一项的名称与 id."""
        assert task.folder_id is not None
        folder = self.courier.cloud.path_of(task.folder_id)
        ids = {name: self.courier.put(f"{folder}/{name}", data) for name, data in self.seeds[task.info_hash].items()}
        [top] = {name.split("/")[0] for name in ids}
        if top in ids:
            return top, ids[top]
        return top, next(
            node.id
            for node in self.courier.cloud.nodes.values()
            if self.courier.cloud.path_of(node.id) == f"{folder}/{top}"
        )

    async def cancel(self, info_hashes: Sequence[str]) -> None:
        self.canceled += info_hashes
        if not self.tasks.keys() & set(info_hashes):
            raise Rejected("没有这个任务")
        self.tasks = {key: task for key, task in self.tasks.items() if key not in info_hashes}

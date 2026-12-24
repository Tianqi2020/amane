"""整理范围 (纯函数): 盘点、清单与执行只涉及设置里指定的文件夹和归档文件夹.

网盘里可以有与影片无关的数据 (游戏、音频、文档). 范围外的文件夹不请求、不进索引, 其中的文件不删不移.
没有指定任何文件夹时范围是空的, 不等于整个网盘.
"""

from __future__ import annotations

from dataclasses import dataclass
from typing import TYPE_CHECKING

if TYPE_CHECKING:
    from ..config.manager import Cloud115Config


def _within(path: str, folder: str) -> bool:
    return path == folder or path.startswith(f"{folder}/")


STAGING = "打包暂存"
"""归档文件夹里放传到一半的新包的文件夹: 不盘点、不整理."""
REVIEW = "待审核"
"""归档文件夹里放等用户在 115 上看过的片的文件夹, 里面与原来的文件夹结构一样."""


@dataclass(frozen=True, slots=True)
class Scope:
    include: tuple[str, ...]
    """指定的文件夹 (从根目录写起的路径)."""
    exclude: tuple[str, ...]
    archive: str
    """归档文件夹的路径, 始终在范围内."""
    trusted: tuple[str, ...] = ()
    """内容核实过的文件夹."""
    unverified: str = ""
    """归档文件夹里放没核实过的片的文件夹路径."""
    cloud: str = ""
    """云下载存到的文件夹: 不盘点、不整理."""

    @classmethod
    def from_config(cls, cfg: Cloud115Config) -> Scope:
        archive = f"/{cfg.archive_root}"
        return cls(
            include=tuple(cfg.include_paths),
            exclude=tuple(cfg.exclude_paths),
            archive=archive,
            trusted=tuple(cfg.trusted_paths),
            unverified=f"{archive}/{cfg.unverified_folder}",
            cloud=cfg.cloud_folder,
        )

    @property
    def staging(self) -> str:
        return f"{self.archive}/{STAGING}"

    @property
    def roots(self) -> tuple[str, ...]:
        return (self.archive, *self.include)

    def covers(self, path: str) -> bool:
        """``path`` 是否在范围内 (排除的文件夹优先)."""
        if _within(path, self.staging) or (self.cloud and _within(path, self.cloud)):
            return False
        if any(_within(path, folder) for folder in self.exclude):
            return False
        return any(_within(path, folder) for folder in self.roots)

    def archived(self, path: str) -> bool:
        """在归档文件夹里."""
        return _within(path, self.archive)

    def reviewing(self, path: str) -> bool:
        """在「待审核」里: 用户说通过之前不归档、不删、不重新打包."""
        return _within(path, f"{self.archive}/{REVIEW}")

    def verified(self, path: str, manual_number: str | None, origin: str | None = None) -> bool:
        """内容是否核实过: 手动填过番号, 在核实过的文件夹里, 或已在归档分组里 (只有核实过的会归到那里).

        已放进「未核实」的看它归档前的位置 ``origin``: 那个文件夹后来标成核实过时, 它也算.
        """
        if manual_number:
            return True
        if self.unverified and _within(path, self.unverified):
            return origin is not None and self._trusts(origin)
        return self.archived(path) or self._trusts(path)

    def _trusts(self, path: str) -> bool:
        return any(_within(path, folder) for folder in self.trusted)

    def enters(self, path: str) -> bool:
        """盘点要不要列这个文件夹: 它在范围内, 或是某个指定文件夹的上级."""
        if path == "/" or self.covers(path):
            return True
        return any(_within(folder, path) and self.covers(folder) for folder in self.roots)

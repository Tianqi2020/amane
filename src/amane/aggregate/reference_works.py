"""(fork, Q563) 只有参考站 (JavLibrary) 列出的人: 参考站该演员的作品表, 及这些作品里别的独立来源有没有署她."""

from dataclasses import dataclass
from typing import Protocol, runtime_checkable


@dataclass(frozen=True, slots=True)
class ReferenceWorks:
    numbers: tuple[str, ...]
    """参考站作品表里的番号 (不含本片)."""
    independent: tuple[str, ...] = ()
    """其中库里有、且别的独立来源的名单也署着她的番号."""


@runtime_checkable
class ReferenceWorksLookup(Protocol):
    async def reference_works(self, name: str) -> ReferenceWorks | None:
        """取不到 (没配置 / 页上认不出她) 返回 ``None``, 调用方退回库内数据."""
        ...

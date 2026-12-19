"""同号撞片 (同一个番号在商品层面对应不同的两部片) 的文件线索.

(fork, A1) 以前这里按「文件是哪一部」给旧 NFO 与网上站点投票选边 (``pick_product``). 旧 NFO 不是可信来源 (用户 2026-12-19), 不能当一方,
选边函数已删; 文件片长对网上各站的比对在 ``aggregate.identity.duration_screen``. 这里只留文件本身带来的线索: 所在目录名
(``folder_names``) 与阈值设置 (``PickSettings``), 供选片使用.

纯函数, 不读配置、不联网; 阈值由调用方从设置里取 (``PickSettings``).
"""

from __future__ import annotations

import re
import unicodedata
from dataclasses import dataclass, field

__all__ = ["PickSettings", "ProductClues", "folder_names"]

_DECORATION = re.compile(r"\([^)]*\)|\[[^\]]*\]|（[^）]*）|【[^】]*】")
_NUMBER_LIKE = re.compile(r"^[a-z0-9]{0,6}[-_ ]?\d{2,6}[a-z]?$")


@dataclass(frozen=True)
class PickSettings:
    """选片阈值 (默认值与 ``scraping.product_pick_*`` 设置一致)."""

    runtime_margin_minutes: float = 5.0
    """文件片长更接近一边、且领先另一边至少这么多分钟才投票."""
    min_votes: int = 2
    """一边至少要有这么多张硬证据 (另一边没有) 才选它."""
    folder_min_ratio: float = 0.6
    """目录名的二字组有这么大比例出现在一边的文字里, 才算吻合."""
    folder_min_chars: int = 3
    """目录名去掉装饰后至少这么多字才拿来比 (太短的目录名没有区分力)."""


@dataclass(frozen=True)
class ProductClues:
    """文件带来的商品线索 (``FileWitness.clues``)."""

    folders: tuple[str, ...] = ()
    """文件所在的上级目录名 (已去掉番号目录, 最近的在前)."""
    nfo_cid: str | None = None
    """旧 NFO 里商品链接的 cid / 商品编号 (取不出为 None)."""
    settings: PickSettings = field(default_factory=PickSettings)


def _norm(text: str) -> str:
    folded = unicodedata.normalize("NFKC", text).casefold()
    return "".join(ch for ch in folded if unicodedata.category(ch)[0] not in "PZCS")


def folder_names(path: str, number: str, *, levels: int = 1) -> tuple[str, ...]:
    """文件路径里能说明「这是哪一部」的上级目录名: 跳过番号目录 (``FKA-023``) 与盘符 / 共享名, 取最近的 ``levels`` 个, 最近的在前."""
    parts = [p for p in re.split(r"[\\/]+", path) if p]
    dirs = parts[:-1]
    key = _norm(number)
    out: list[str] = []
    for name in reversed(dirs):
        core = _norm(_DECORATION.sub("", name))
        if not core or core == key or key in core or _NUMBER_LIKE.match(core) or core.isdigit():
            continue
        out.append(name)
        if len(out) >= levels:
            break
    return tuple(out)

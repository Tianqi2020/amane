"""同号撞片 (同一个番号在商品层面对应不同的两部片) 的选片证据.

旧 NFO 与网上站点对同一个番号描述的是两部不同的片时 (BUG-023: 奉行 2008 年的合集 / バミューダ 2018 年的单体; SKSK-001: AVS collector's / SUKESUKE),
按站点数投票会被「同一错片的镜像站」压倒 (r18dev、javbus、javlibrary 都抄 DMM). 这里改按「这个文件是哪一部」的独立证据选边, 选定一边后商品级字段
只从这一边取:

- ``runtime``: 文件实测片长与两边片长比, 一边比另一边近 ``runtime_margin_minutes`` 分钟以上才投票 (落在容差内两边都「吻合」时靠它拉开差距).
- ``folder``: 文件所在的上级目录名 (系列文件夹, 如「SUKESUKE#」「ロリ人形」) 与哪一边的标题 / 片商文字吻合. 旧 NFO 的系列字段不算
  (多半是照文件夹名写的, 循环印证).
- ``support``: 有独立站点组与旧 NFO 判为同一部 (说明旧 NFO 那部片确实存在, 不是杜撰).
- ``consensus``: 只给「站方」兜底: 没有任何指向旧 NFO 的证据, 而独立的站点组不少于 2 个都与旧 NFO 判为不同片.

判定 (``pick_product``): 指向一边的硬证据 (前三种) 不少于 ``min_votes`` 且另一边没有 → 选这一边; 站方只有 1 张硬证据、
旧 NFO 一边没有、又有 ``consensus`` → 选站方; 其余 (两边都有证据、证据不够) 为 ``undecided``, 交给原有的见证规则 (定不下的转冲突审核).

纯函数, 不读配置、不联网; 阈值由调用方从设置里取 (``PickSettings``).
"""

from __future__ import annotations

import re
import unicodedata
from collections.abc import Iterable, Sequence
from dataclasses import dataclass, field
from typing import Literal

__all__ = [
    "ProductClues",
    "ProductPick",
    "ProductSide",
    "ProductVote",
    "PickSettings",
    "folder_names",
    "pick_product",
]

type ProductSide = Literal["nfo", "site"]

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
    """文件与旧 NFO 带来的商品线索 (``FileWitness.clues``)."""

    folders: tuple[str, ...] = ()
    """文件所在的上级目录名 (已去掉番号目录, 最近的在前)."""
    nfo_cid: str | None = None
    """旧 NFO 里商品链接的 cid / 商品编号 (取不出为 None)."""
    settings: PickSettings = field(default_factory=PickSettings)


@dataclass(frozen=True)
class ProductVote:
    kind: str
    side: ProductSide
    detail: str


@dataclass(frozen=True)
class ProductPick:
    side: ProductSide | Literal["undecided"]
    votes: tuple[ProductVote, ...] = ()
    note: str = ""


def _norm(text: str) -> str:
    folded = unicodedata.normalize("NFKC", text).casefold()
    return "".join(ch for ch in folded if unicodedata.category(ch)[0] not in "PZCS")


def folder_names(path: str, number: str, *, levels: int = 1) -> tuple[str, ...]:
    """文件路径里能说明「这是哪一部」的上级目录名: 跳过番号目录 (``BUG-023``) 与盘符 / 共享名, 取最近的 ``levels`` 个, 最近的在前."""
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


def _bigrams(text: str) -> set[str]:
    return {text[i : i + 2] for i in range(len(text) - 1)}


def _coverage(core: str, haystack: str) -> float:
    grams = _bigrams(core)
    if not grams:
        return 0.0
    return sum(1 for g in grams if g in haystack) / len(grams)


def _runtime_vote(
    file_minutes: float | None, nfo_runtime: int | None, site_runtimes: Iterable[int | None], margin: float
) -> ProductVote | None:
    sites = [r for r in site_runtimes if r]
    if file_minutes is None or not nfo_runtime or not sites:
        return None
    d_nfo = abs(file_minutes - nfo_runtime)
    best = min(sites, key=lambda r: abs(file_minutes - r))
    d_site = abs(file_minutes - best)
    detail = f"文件 {file_minutes:.0f} 分, 旧 NFO {nfo_runtime} 分, 站点 {best} 分"
    if d_site - d_nfo >= margin:
        return ProductVote("runtime", "nfo", detail)
    if d_nfo - d_site >= margin:
        return ProductVote("runtime", "site", detail)
    return None


def _folder_vote(folders: Sequence[str], nfo_text: str, site_text: str, settings: PickSettings) -> ProductVote | None:
    nfo_hit = site_hit = False
    hit_name = ""
    for name in folders:
        core = _norm(_DECORATION.sub("", name))
        if len(core) < settings.folder_min_chars:
            continue
        on_nfo = _coverage(core, nfo_text) >= settings.folder_min_ratio
        on_site = _coverage(core, site_text) >= settings.folder_min_ratio
        if on_nfo != on_site:
            nfo_hit, site_hit, hit_name = on_nfo, on_site, name
            break
    if nfo_hit:
        return ProductVote("folder", "nfo", f"目录「{hit_name}」与旧 NFO 的标题 / 片商吻合")
    if site_hit:
        return ProductVote("folder", "site", f"目录「{hit_name}」与站点的标题 / 片商吻合")
    return None


def pick_product(
    *,
    file_minutes: float | None,
    nfo_runtime: int | None,
    nfo_text: Iterable[str | None],
    site_runtimes: Iterable[int | None],
    site_text: Iterable[str | None],
    support_groups: int,
    opposing_groups: int,
    clues: ProductClues,
) -> ProductPick:
    """旧 NFO 与对立站点是两部片时, 按文件的独立证据选边 (见模块说明)."""
    cfg = clues.settings
    nfo_blob = _norm(" ".join(t for t in nfo_text if t))
    site_blob = _norm(" ".join(t for t in site_text if t))
    votes: list[ProductVote] = []
    if (v := _runtime_vote(file_minutes, nfo_runtime, site_runtimes, cfg.runtime_margin_minutes)) is not None:
        votes.append(v)
    if (v := _folder_vote(clues.folders, nfo_blob, site_blob, cfg)) is not None:
        votes.append(v)
    if support_groups >= 1:
        votes.append(ProductVote("support", "nfo", f"{support_groups} 个独立站点组与旧 NFO 判为同一部"))
    for_nfo = [v for v in votes if v.side == "nfo"]
    for_site = [v for v in votes if v.side == "site"]
    link = f"; 旧 NFO 商品链接 {clues.nfo_cid}" if clues.nfo_cid else ""

    def summary(winner: list[ProductVote]) -> str:
        return "、".join(f"{v.kind}: {v.detail}" for v in winner) + link

    if len(for_nfo) >= cfg.min_votes and not for_site:
        return ProductPick("nfo", tuple(votes), f"文件指向旧 NFO 那部 ({summary(for_nfo)})")
    if len(for_site) >= cfg.min_votes and not for_nfo:
        return ProductPick("site", tuple(votes), f"文件指向网上那部 ({summary(for_site)})")
    if for_site and not for_nfo and support_groups == 0 and opposing_groups >= 2:
        votes.append(ProductVote("consensus", "site", f"{opposing_groups} 个独立站点组一致、没有站与旧 NFO 同片"))
        return ProductPick("site", tuple(votes), f"文件指向网上那部 ({summary([*for_site, votes[-1]])})")
    return ProductPick("undecided", tuple(votes), "证据不足或互相矛盾" + link if votes else "没有可用的文件证据")

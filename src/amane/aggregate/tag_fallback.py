"""(fork) 标签字段的退路: 字段链选中的站, 标签收敛后一个不剩时 (片商官网只给属性词), 按字段链顺序换下一个站的标签.

字段链在收敛之前取值 (``engine._resolve_scalars``), 跳过全属性词的站只认内置类别表与种子 (``parsing/genre_canon.py::only_attribute_tags``);
库里映射行判成属性或屏蔽的, 要到收敛 (``handlers/genre_canon.py``) 才知道一个不剩. 调用方收敛完为空时, 用这里给的候选逐个再收敛, 取第一个有剩的.
旧 NFO、兜底来源、身份被排除或未定的站、过期快照不当退路 (与证据过滤同一口径).
"""

from __future__ import annotations

from collections.abc import Mapping, Sequence

from ..enums import SiteName
from .reconcile import base_site
from .rescue import is_rescue_snapshot
from .stale import is_identity_marked, is_stale

__all__ = ["fallback_tag_sources"]


def fallback_tag_sources(
    raw: Mapping[str, Mapping[str, object]], chain: Sequence[str], current: str | None
) -> list[tuple[str, list[str]]]:
    """按 ``chain`` (标签字段链上的站名) 的顺序列出可以换用的 (快照键, 标签原文); ``current`` 是已经收敛成空的那个快照键.

    同一个站的几个语言快照 (``r18dev:zh_cn`` / ``r18dev:jp``) 按 ``raw`` 里的顺序排在该站的位置上. 链上没有的站不列.
    """
    out: list[tuple[str, list[str]]] = []
    for site in dict.fromkeys(chain):
        for key, snapshot in raw.items():
            if base_site(key) != site or key == current or base_site(key) == SiteName.LOCAL_NFO:
                continue
            if is_stale(snapshot) or is_identity_marked(snapshot) or is_rescue_snapshot(key, snapshot):
                continue
            value = snapshot.get("tags")
            tags = [tag for tag in value if isinstance(tag, str) and tag.strip()] if isinstance(value, list) else []
            if tags:
                out.append((key, tags))
    return out

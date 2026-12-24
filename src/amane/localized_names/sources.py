"""公认中文名的来源: MDCx 社区演员对照表与维基 (Wikipedia / Wikidata 算同一个来源).

两者都只按日文原名精确对上才用: MDCx 的别名关键字会串到别人, 维基实体的日文标签不是现在的展示名时, 它的中文标签可能是另一个艺名的写法.
"""

from __future__ import annotations

import hashlib
import html
import os
import re
import tempfile
import time
from collections.abc import Mapping
from dataclasses import dataclass
from pathlib import Path
from typing import TYPE_CHECKING, Any

import structlog

from .. import task_issues  # (fork)
from ..enums import Language
from .rules import fold, usable_candidate

if TYPE_CHECKING:
    from ..net.http import WebClient

logger = structlog.get_logger()

__all__ = ["MDCX_FILE", "SOURCE_MDCX", "SOURCE_WIKI", "MdcxMapping", "load_mdcx", "parse_mdcx_actor_xml", "wiki_labels"]

SOURCE_MDCX = "mdcx"
SOURCE_WIKI = "wiki"
MDCX_FILE = "mdcx_mapping_actor.xml"
MDCX_MAX_AGE_S = 7 * 24 * 3600
_ENTRY = re.compile(r"<a\s([^>]*?)/?>", re.DOTALL)
_ATTR = re.compile(r'(\w+)="([^"]*)"')
_ZH_ATTR = {Language.ZH_CN: "zh_cn", Language.ZH_TW: "zh_tw"}
_WIKI_SITES = ("wikipedia", "wikidata")
_JA_LABELS = ("ja",)
_ZH_LABELS = ("zh", "zh-hans", "zh-cn", "zh-hant", "zh-tw", "zh-hk")


@dataclass(frozen=True, slots=True)
class MdcxMapping:
    by_jp: dict[str, list[str]]
    """日文名 -> 中文名 (按目标简繁取列; 同一日文名多条时都收)."""
    fetched_at: float
    sha256: str


def parse_mdcx_actor_xml(text: str, target: Language) -> dict[str, list[str]]:
    """逐条读 ``<a zh_cn= zh_tw= jp= .../>`` (不走 XML 解析器, 外来文件不展开实体); 只收能当中文名的写法."""
    column = _ZH_ATTR.get(target, "zh_cn")
    out: dict[str, list[str]] = {}
    for match in _ENTRY.finditer(text):
        attrs = {k: html.unescape(v).strip() for k, v in _ATTR.findall(match.group(1))}
        jp, zh = attrs.get("jp", ""), attrs.get(column, "")
        if jp and usable_candidate(zh) and zh not in out.setdefault(jp, []):
            out[jp].append(zh)
    return {jp: values for jp, values in out.items() if values}


def _atomic_write(path: Path, text: str) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    fd, tmp = tempfile.mkstemp(dir=path.parent, prefix=f".{path.name}.")
    try:
        with os.fdopen(fd, "w", encoding="utf-8") as fh:
            fh.write(text)
        Path(tmp).replace(path)
    except BaseException:
        Path(tmp).unlink(missing_ok=True)
        raise


async def load_mdcx(
    data_dir: Path, client: WebClient | None, url: str, target: Language, *, now: float | None = None
) -> MdcxMapping | None:
    """数据目录里的对照表超过 7 天 (或没有) 就重新下载; 下载失败沿用旧文件, 都没有返回 ``None`` (这一来源本次缺席)."""
    path = data_dir / MDCX_FILE
    stamp = now if now is not None else time.time()
    text: str | None = None
    fetched_at = 0.0
    if path.exists():
        fetched_at = path.stat().st_mtime
        if stamp - fetched_at < MDCX_MAX_AGE_S:
            text = path.read_text(encoding="utf-8")
    if text is None and client is not None and url:
        try:
            downloaded = await client.get_text(url)
        except Exception as exc:
            task_issues.warn("下载演员名对照表 (沿用旧文件)", "", exc)  # (fork)
            logger.warning("mdcx actor mapping download failed", error=str(exc))
        else:
            if parse_mdcx_actor_xml(downloaded, target):
                _atomic_write(path, downloaded)
                text, fetched_at = downloaded, stamp
            else:
                logger.warning("mdcx actor mapping looks empty, keeping the old file", url=url)
    if text is None and path.exists():
        text = path.read_text(encoding="utf-8")
    if text is None:
        return None
    return MdcxMapping(
        by_jp=parse_mdcx_actor_xml(text, target),
        fetched_at=fetched_at,
        sha256=hashlib.sha256(text.encode()).hexdigest()[:16],
    )


def _labels(snapshot: Mapping[str, Any]) -> dict[str, str]:
    labels = snapshot.get("name_labels")
    if not isinstance(labels, Mapping):
        return {}
    return {str(k): str(v).strip() for k, v in labels.items() if isinstance(v, str) and v.strip()}


def wiki_labels(raw: Mapping[str, Mapping[str, Any]], name: str, target: Language) -> list[str]:
    """维基两站快照里的中文标签; 只在该站的日文标签就是 ``name`` (现在的展示名) 时才算."""
    key = fold(name, target)
    out: list[str] = []
    for site in _WIKI_SITES:
        snapshot = raw.get(site)
        if not isinstance(snapshot, Mapping):
            continue
        labels = _labels(snapshot)
        if not any(fold(labels[lang], target) == key for lang in _JA_LABELS if lang in labels):
            continue
        for lang in _ZH_LABELS:
            value = labels.get(lang)
            if value and usable_candidate(value) and value not in out:
                out.append(value)
    return out

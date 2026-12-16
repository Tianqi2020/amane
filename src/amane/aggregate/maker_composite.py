"""片商 / 发行商的复合写法 (「品牌/上级片商」「品牌（中间/上级）」) 入库前拆开.

DMM 对挂在上级片商 (妄想族、エマニエル、FALENO TUBE 等) 名下的小牌子, 在 maker / label 两栏都写成一个带斜杠的复合名:
``パコパコ団とゆかいな仲間たち/妄想族``、``ゴールドバグ（バミューダ/妄想族）``、``.WorKs/FALENO TUBE``. 这是来源原样给的写法, 不是解析错误
(dmm / r18dev / javbus 等站一致), 但同一家公司在库里于是有「复合」与「单名」两种写法 (同系列别的片 DMM 又分开给 ``FALENO TUBE`` 与 ``.WorKs``).
口径 (用户 2026-12-16 定):

- 发行商 (``publisher``) 取品牌段: 第一段, 去掉「/上级」与「（…）」注记.
- 片商 (``studio``) 取上级片商: 最后一段.
- 只在**确认斜杠后段是一家片商**时才拆; ``AC/DC`` 这种本身含斜杠的正名不拆. 判据 (任一成立, 见 ``decide``):
  ① 同一部片别的来源给的片商 / 发行商里有一个单名 (不含斜杠) 与前段或后段同键 (比对键);
  ② 库里的片商 / 发行商里有同键的单名 (``MakerLexicon.standalone``, 只看后段);
  ③ 后段在库里挂在两个以上不同的前段之后 (``MakerLexicon.parents``, 如 妄想族 下面有几十个牌子).
  都不成立的不拆、记 ``composite_unsure``, 由分类查重提成单名待审 (``handlers/facet_dedup.py``), 不硬拆.
- 原始快照 (``Metadata.raw``) 保留原值, 只在取值层 (``aggregate/engine.py``) 换成拆开的视图; 取值依据记进 ``field_notes``
  (``composite_split:<来源键>``).
"""

from __future__ import annotations

import re
from collections import defaultdict
from collections.abc import Iterable, Mapping
from dataclasses import dataclass, field

from ..crawlers.models import MediaMetadata
from ..enums import MetadataField
from ..utils.name_key import match_key

__all__ = [
    "CompositeName",
    "MakerLexicon",
    "NormalizedMakers",
    "decide",
    "normalize_makers",
    "parse_composite",
    "split_value",
]

_SLASH = re.compile(r"\s*[/／]\s*")
_NOTE = re.compile(r"^(?P<brand>.+?)\s*[（(](?P<inner>[^（()）]+)[)）]$")
"""品牌后面跟一对括号: ``ゴールドバグ（バミューダ/妄想族）``. 括号里没有斜杠的 (``VIVID（ドリームチケット）``) 不是复合, 保持原样."""
_MIN_PART = 2
"""段至少这么多个字符: ``A/B`` 这类单字母不当复合."""


@dataclass(frozen=True, slots=True)
class CompositeName:
    """一个复合写法拆出的各段."""

    brand: str
    """品牌 (发行商取它)."""
    parent: str
    """上级片商 (片商取它)."""
    middle: str | None = None
    """括号写法里夹在中间的一段 (``品牌（中间/上级）``); 只记录, 不进库."""


def parse_composite(name: str | None) -> CompositeName | None:
    """复合写法拆成品牌与上级; 不是复合 (没有斜杠、斜杠不止一个、括号里没斜杠、段太短) 返回 None."""
    if not name:
        return None
    text = name.strip()
    if "/" not in text and "／" not in text:
        return None
    noted = _NOTE.match(text)
    if noted is not None:
        parts = _SLASH.split(noted.group("inner").strip())
        if len(parts) == 2 and all(len(p.strip()) >= _MIN_PART for p in parts):
            brand = noted.group("brand").strip()
            if len(brand) >= _MIN_PART:
                return CompositeName(brand=brand, parent=parts[1].strip(), middle=parts[0].strip())
        return None
    parts = _SLASH.split(text)
    if len(parts) != 2 or any(len(p.strip()) < _MIN_PART for p in parts):
        return None
    first, last = parts[0].strip(), parts[1].strip()
    if any(ch in first + last for ch in "（()）"):
        return None  # 括号与斜杠混在一起、不是上面两种形状的, 不猜
    return CompositeName(brand=first, parent=last)


def _key(text: str) -> str:
    return match_key(text)


@dataclass(frozen=True, slots=True)
class MakerLexicon:
    """库里已经出现过的片商 / 发行商写法, 判定复合写法的后段是不是一家片商用 (只存比对键, 不存名字)."""

    standalone: frozenset[str] = frozenset()
    """不含斜杠的单名的比对键."""
    parents: frozenset[str] = frozenset()
    """在两个以上不同前段之后出现过的后段的比对键."""

    @classmethod
    def build(cls, names: Iterable[str | None]) -> MakerLexicon:
        standalone: set[str] = set()
        brands_by_parent: dict[str, set[str]] = defaultdict(set)
        for name in names:
            if not name or not name.strip():
                continue
            parsed = parse_composite(name)
            if parsed is None:
                if "/" not in name and "／" not in name:
                    standalone.add(_key(name))
                continue
            brands_by_parent[_key(parsed.parent)].add(_key(parsed.brand))
        parents = {key for key, brands in brands_by_parent.items() if len(brands) >= 2}
        return cls(frozenset(standalone), frozenset(parents))


@dataclass(frozen=True, slots=True)
class Decision:
    split: bool
    basis: str
    """``sibling`` / ``standalone`` / ``parent`` / ``unsure``."""


def decide(parsed: CompositeName, siblings: frozenset[str], lexicon: MakerLexicon | None) -> Decision:
    """要不要拆: 见模块说明的三条判据. ``siblings`` 是同一部片别的来源给的单名 (不含斜杠) 的比对键."""
    brand_key, parent_key = _key(parsed.brand), _key(parsed.parent)
    if brand_key in siblings or parent_key in siblings:
        return Decision(True, "sibling")
    if lexicon is not None:
        if parent_key in lexicon.standalone:
            return Decision(True, "standalone")
        if parent_key in lexicon.parents:
            return Decision(True, "parent")
    return Decision(False, "unsure")


def split_value(field_name: MetadataField, parsed: CompositeName) -> str:
    """拆开后该字段取的段: 片商取上级, 发行商取品牌."""
    return parsed.parent if field_name == MetadataField.STUDIO else parsed.brand


_FIELDS = (MetadataField.STUDIO, MetadataField.PUBLISHER)


@dataclass(slots=True)
class NormalizedMakers:
    """一部片所有来源的片商 / 发行商归一后的视图."""

    views: dict[str, MediaMetadata | None]
    """来源键 → 拆开后的结果 (没有复合写法的原样同一个对象)."""
    split: dict[tuple[str, MetadataField], str] = field(default_factory=dict)
    """(来源键, 字段) → 拆之前的原值 (只记真的拆了的)."""
    unsure: dict[tuple[str, MetadataField], str] = field(default_factory=dict)
    """(来源键, 字段) → 没能确认、保持原样的复合写法."""
    siblings: frozenset[str] = frozenset()
    """这部片所有来源给的单名 (比对键)."""
    lexicon: MakerLexicon | None = None

    def split_resolved(self, field_name: MetadataField, value: str | None) -> str | None:
        """规则 (别名) 套用之后的值若又是复合写法 (规则的目标是 DMM 复合写法), 按同一口径再拆一次."""
        parsed = parse_composite(value)
        if parsed is None or not decide(parsed, self.siblings, self.lexicon).split:
            return value
        return split_value(field_name, parsed)

    def note(self, cache_key: str, field_name: MetadataField) -> str | None:
        return f"composite_split:{cache_key}" if (cache_key, field_name) in self.split else None


def normalize_makers(
    fetched: Mapping[str, MediaMetadata | None], lexicon: MakerLexicon | None = None
) -> NormalizedMakers:
    """每个来源的片商 / 发行商里的复合写法按口径拆开 (返回拷贝, 原结果与快照不动).

    同一部片的所有来源一起看: 别的来源给了与前段或后段同键的单名, 就是确认.
    """
    siblings: set[str] = set()
    for data in fetched.values():
        if data is None:
            continue
        for name in (data.studio, data.publisher):
            if name and "/" not in name and "／" not in name:
                siblings.add(_key(name))
    frozen_siblings = frozenset(siblings)
    out = NormalizedMakers(views=dict(fetched), siblings=frozen_siblings, lexicon=lexicon)
    for key, data in fetched.items():
        if data is None:
            continue
        update: dict[str, str] = {}
        for field_name in _FIELDS:
            value = getattr(data, field_name, None)
            parsed = parse_composite(value)
            if parsed is None:
                continue
            if decide(parsed, frozen_siblings, lexicon).split:
                update[str(field_name)] = split_value(field_name, parsed)
                out.split[(key, field_name)] = str(value)
            else:
                out.unsure[(key, field_name)] = str(value)
        if update:
            out.views[key] = data.model_copy(update=update)
    return out


def part_names(value: str | None) -> list[str]:
    """复合写法的各段 (取规则时一并查: 拆开后的名字要能套上名字级规则); 不是复合时为空."""
    parsed = parse_composite(value)
    if parsed is None:
        return []
    return list(dict.fromkeys([parsed.brand, parsed.parent]))


def siblings_from_raw(raw: Mapping[str, object] | None) -> frozenset[str]:
    """影片 ``raw`` 里各来源快照给的单名 (比对键), 落库层拆复合写法时当同片佐证用."""
    found: set[str] = set()
    for snap in (raw or {}).values():
        if not isinstance(snap, Mapping):
            continue
        for name in (snap.get("studio"), snap.get("publisher")):
            if isinstance(name, str) and name.strip() and "/" not in name and "／" not in name:
                found.add(_key(name))
    return frozenset(found)

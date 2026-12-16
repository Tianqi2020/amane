"""从 Unicode 官方 Unihan 数据生成日文新字体 → 旧字体对照表 ``src/amane/data/jp_old_variants.json``.

用法: ``python scripts/gen_jp_old_variants.py <Unihan_Variants.txt>`` (取自 https://www.unicode.org/Public/UCD/latest/ucd/Unihan.zip).

只用 ``kJapaneseOldVariant`` (日本新字体与旧字体的对应). 旧字体再经 ``name_key.match_key`` 的繁转简, 就和中文的繁体、简体落到同一个键.
旧字体先做 NFKC (兼容汉字换成统一汉字), 做完和新字体相同的不收. 新字体只对应一个旧字体、且在中文里不是别的字的简体
(``kTraditionalVariant`` 没有指向别处) 的进 ``fold``,
查重时按它确定地折叠 (新字体能用 gb2312 编码、旧字体转简体后却不是它的, 即中文里另有其字的也进 ambiguous: 予/豫、欠/缺、浜/濱、糸/絲、缶/罐); 其余 (如「弁」对应「瓣辨辯」三个字, 「芸」在中文里另有其字) 进 ``ambiguous``, 只用来提待审候选.
不手写条目: 数据更新时重跑本脚本即可. Unicode 数据的使用条款见 https://www.unicode.org/terms_of_use.html.
"""

import json
import re
import sys
import unicodedata
from pathlib import Path

from amane.utils.name_key import match_key

_OUT = Path(__file__).resolve().parents[1] / "src" / "amane" / "data" / "jp_old_variants.json"
_LINE = re.compile(r"^U\+([0-9A-F]+)\t(k\w+)\t(.+)$")


def _chars(value: str) -> list[str]:
    return [chr(int(code.split("<")[0].removeprefix("U+"), 16)) for code in value.split()]


def _gb2312(char: str) -> bool:
    try:
        char.encode("gb2312")
    except UnicodeEncodeError:
        return False
    return True


def _distinct_in_chinese(new: str, old: str) -> bool:
    """新字体本身是简体中文里的字 (能用 gb2312 编码), 而旧字体经 ``match_key`` 繁转简后不是它: 中文里是两个不同的字 (予/豫、欠/缺)."""
    return _gb2312(new) and match_key(old) != match_key(new)


def build(text: str) -> dict[str, object]:
    version = next(
        (line.split("Unicode Version", 1)[1].strip() for line in text.splitlines() if "Unicode Version" in line), ""
    )
    old: dict[str, list[str]] = {}
    other: dict[str, set[str]] = {}
    for line in text.splitlines():
        found = _LINE.match(line)
        if found is None:
            continue
        char, field, value = chr(int(found.group(1), 16)), found.group(2), found.group(3)
        if field == "kJapaneseOldVariant":
            old[char] = _chars(value)
        elif field == "kTraditionalVariant":
            other.setdefault(char, set()).update(_chars(value))
    fold: dict[str, str] = {}
    ambiguous: dict[str, list[str]] = {}
    for new, raw_targets in sorted(old.items()):
        targets = list(dict.fromkeys(unicodedata.normalize("NFKC", t) for t in raw_targets))
        if targets == [new]:
            continue
        foreign = other.get(new, set()) - {new, *targets}
        if len(targets) == 1 and not foreign and not _distinct_in_chinese(new, targets[0]):
            fold[new] = targets[0]
        else:
            ambiguous[new] = targets
    return {"source": f"Unihan {version} kJapaneseOldVariant", "fold": fold, "ambiguous": ambiguous}


def main() -> None:
    data = build(Path(sys.argv[1]).read_text(encoding="utf-8"))
    fold_map, ambiguous_map = data["fold"], data["ambiguous"]
    assert isinstance(fold_map, dict) and isinstance(ambiguous_map, dict)
    fold, ambiguous = len(fold_map), len(ambiguous_map)
    _OUT.write_text(json.dumps(data, ensure_ascii=False, indent=1, sort_keys=True) + "\n", encoding="utf-8")
    sys.stdout.write(f"fold={fold} ambiguous={ambiguous} -> {_OUT}\n")


if __name__ == "__main__":
    main()

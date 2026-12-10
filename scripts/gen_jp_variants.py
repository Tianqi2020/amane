"""由 OpenCC 的 ``JPShinjitaiCharacters.txt`` 生成 ``src/amane/utils/_jp_variant_data.py`` (日文新旧字体对照).

用法: ``python scripts/gen_jp_variants.py <JPShinjitaiCharacters.txt 路径或 URL>``

数据来源: OpenCC (https://github.com/BYVoid/OpenCC, Apache-2.0) ``data/dictionary/JPShinjitaiCharacters.txt``:
常用漢字表的新字体、人名用漢字表的异体字与表外漢字字體表的簡易慣用字體, 每行 ``新字体<TAB>新字体 旧字体...``.
上游版本 (``_OPENCC_REF``): OpenCC master, 该文件最近一次提交 6aa8c54e (2026-07-03), 最新发行版 ver.1.4.2.
另加一小段手工补充 (OpenCC 不收的人名常见字形, 依据 Unihan kZVariant / 人名用漢字別表第二), 见 ``_SUPPLEMENT``.
"""

from __future__ import annotations

import sys
import urllib.request
from pathlib import Path

_OPENCC_REF = "OpenCC master @ 6aa8c54e (2026-07-03), release ver.1.4.2"
OUT = Path(__file__).resolve().parents[1] / "src" / "amane" / "utils" / "_jp_variant_data.py"
# (标准字, 异体字...): OpenCC 不收的人名常见写法. 𠮷 (U+20BB7) 与 﨑 (U+FA11) 等相容汉字另由 NFKC 折叠一部分.
_SUPPLEMENT: tuple[tuple[str, str], ...] = (
    ("高", "髙"),
    ("崎", "嵜"),
    ("島", "嶋嶌"),
    ("辺", "邉"),
    ("吉", "\U00020bb7"),
    ("柳", "栁"),
    ("浜", "濵"),
    ("渕", "淵"),
    ("塚", "塚"),
    ("崎", "﨑"),
)


def _read(src: str) -> str:
    if src.startswith(("http://", "https://")):
        with urllib.request.urlopen(src, timeout=60) as resp:
            return resp.read().decode("utf-8")
    return Path(src).read_text(encoding="utf-8")


def main(src: str) -> None:
    classes: dict[str, list[str]] = {}
    for line in _read(src).splitlines():
        if not line or line.startswith("#"):
            continue
        key, _, rest = line.partition("\t")
        variants = [v for v in rest.split() if v != key and len(v) == 1]
        if len(key) != 1 or not variants:
            continue
        classes.setdefault(key, [])
        classes[key].extend(v for v in variants if v not in classes[key])
    for key, extra in _SUPPLEMENT:
        bucket = classes.setdefault(key, [])
        bucket.extend(v for v in extra if v not in bucket)
    # 变体字自身又是别的标准字时 (如 弁/辨) 不当变体展开; 一个变体字只归第一个标准字.
    to_standard: dict[str, str] = {}
    for key, variants in classes.items():
        for v in variants:
            if v in classes:
                continue
            to_standard.setdefault(v, key)
    lines = [
        '"""日文新旧字体对照表 (机器生成, 勿手改; 生成方法与来源见 ``scripts/gen_jp_variants.py``).',
        "",
        f"来源: OpenCC ``JPShinjitaiCharacters.txt`` (Apache-2.0, https://github.com/BYVoid/OpenCC), 版本 {_OPENCC_REF}, 加少量人名异体字补充.",
        '"""',
        "",
        "from __future__ import annotations",
        "",
        "#: 异体字 / 旧字体 -> 标准字 (新字体).",
        "TO_STANDARD: dict[str, str] = {",
    ]
    lines += [f'    "{v}": "{k}",' for v, k in sorted(to_standard.items())]
    lines += ["}", ""]
    OUT.write_text("\n".join(lines), encoding="utf-8")
    sys.stdout.write(f"{len(to_standard)} variants -> {OUT}\n")


if __name__ == "__main__":
    main(sys.argv[1])

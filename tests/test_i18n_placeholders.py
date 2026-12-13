"""界面文案: 快照里已有键的插值变量不能变 (全局替换变量名曾把别人的文案改坏).

基线是 ``tests/i18n_placeholders.json`` (各语言文件现有键的插值变量快照), 不依赖 git. 有意改变量或新增键时更新快照:
``uv run python tests/test_i18n_placeholders.py --update`` (只存带变量的键; 只增补新键、不改已有键的变量, 改已有键的变量须手改快照并在评审里说明).
"""

import json
import re
import sys
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]
LOCALES = ROOT / "web" / "src" / "i18n" / "locales"
SNAPSHOT = Path(__file__).with_name("i18n_placeholders.json")
_VAR = re.compile(r"\{\{\s*([\w.]+)")


def _flatten(node: object, prefix: str = "") -> dict[str, str]:
    if isinstance(node, dict):
        return {k: v for key, child in node.items() for k, v in _flatten(child, f"{prefix}{key}.").items()}
    return {prefix[:-1]: node} if isinstance(node, str) else {}


def _current() -> dict[str, dict[str, list[str]]]:
    out: dict[str, dict[str, list[str]]] = {}
    for path in sorted(LOCALES.glob("*/*.json")):
        texts = _flatten(json.loads(path.read_text(encoding="utf-8")))
        out[f"{path.parent.name}/{path.name}"] = {
            k: sorted(set(_VAR.findall(t))) for k, t in texts.items() if "{{" in t
        }
    return out


def test_existing_keys_keep_their_interpolation_variables() -> None:
    baseline = json.loads(SNAPSHOT.read_text(encoding="utf-8"))
    current = _current()
    changed = {
        f"{file}:{key}": (variables, current[file][key])
        for file, keys in baseline.items()
        for key, variables in keys.items()
        if current.get(file, {}).get(key, variables) != variables
    }
    assert changed == {}, "插值变量变了; 有意改动请更新 tests/i18n_placeholders.json"


if __name__ == "__main__":
    if "--update" not in sys.argv:
        raise SystemExit("用法: python tests/test_i18n_placeholders.py --update")
    old = json.loads(SNAPSHOT.read_text(encoding="utf-8")) if SNAPSHOT.exists() else {}
    merged = {file: {**keys, **old.get(file, {})} for file, keys in _current().items()}
    SNAPSHOT.write_text(json.dumps(merged, ensure_ascii=False, indent=1, sort_keys=True) + "\n", encoding="utf-8")

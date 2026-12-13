"""界面文案: 同一个键在 en 与 zh-CN 里的插值变量集合必须一致 (全局替换变量名、删掉 ``{{x}}`` 都会让两边对不上).

不冻快照、不依赖 git: 新增键与合理的改动不会让测试变红, 只有两种语言的变量对不上才失败.
英文的复数键 (``_one`` / ``_other``) 中文没有对应键时跳过, 只比两边都有的键.
"""

import json
import re
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]
LOCALES = ROOT / "web" / "src" / "i18n" / "locales"
_VAR = re.compile(r"\{\{\s*([\w.]+)")


def _flatten(node: object, prefix: str = "") -> dict[str, str]:
    if isinstance(node, dict):
        return {k: v for key, child in node.items() for k, v in _flatten(child, f"{prefix}{key}.").items()}
    return {prefix[:-1]: node} if isinstance(node, str) else {}


def _load(lang: str) -> dict[str, str]:
    out: dict[str, str] = {}
    for path in sorted((LOCALES / lang).glob("*.json")):
        for key, text in _flatten(json.loads(path.read_text(encoding="utf-8"))).items():
            out[f"{path.name}:{key}"] = text
    return out


def _variables(text: str) -> set[str]:
    return set(_VAR.findall(text))


def _mismatches(en: dict[str, str], zh: dict[str, str]) -> dict[str, tuple[set[str], set[str]]]:
    return {
        key: (_variables(en[key]), _variables(zh[key]))
        for key in en.keys() & zh.keys()
        if _variables(en[key]) != _variables(zh[key])
    }


def test_en_and_zh_cn_use_the_same_interpolation_variables() -> None:
    en, zh = _load("en"), _load("zh-CN")
    assert en and zh
    assert _mismatches(en, zh) == {}


def test_detector_catches_a_deleted_placeholder() -> None:
    """变异: 删掉某个键里的某个 ``{{x}}`` (其余变量还在也算), 检查必须失败."""
    en, zh = _load("en"), _load("zh-CN")
    key = next(k for k in sorted(en.keys() & zh.keys()) if _variables(zh[k]))
    name = min(_variables(zh[key]))
    mutated = {**zh, key: re.sub(r"\{\{\s*" + re.escape(name) + r"[^}]*\}\}", "", zh[key])}
    assert _variables(mutated[key]) != _variables(zh[key])
    assert key in _mismatches(en, mutated)
    # 整个键的变量被删光: 同样必须被发现.
    stripped = {**zh, key: re.sub(r"\{\{[^}]*\}\}", "", zh[key])}
    assert key in _mismatches(en, stripped)

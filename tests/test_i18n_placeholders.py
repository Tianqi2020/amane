"""界面文案: 基线分支上已有的键, 插值变量不能变 (全局替换变量名曾把别人的文案改坏)."""

import json
import re
import subprocess
from pathlib import Path

import pytest

ROOT = Path(__file__).resolve().parents[1]
LOCALES = ROOT / "web" / "src" / "i18n" / "locales"
BASE_REF = "origin/main"
_VAR = re.compile(r"\{\{\s*([\w.]+)")


def _flatten(node: object, prefix: str = "") -> dict[str, str]:
    if isinstance(node, dict):
        return {k: v for key, child in node.items() for k, v in _flatten(child, f"{prefix}{key}.").items()}
    return {prefix[:-1]: node} if isinstance(node, str) else {}


def _base(path: str) -> dict[str, str] | None:
    try:
        out = subprocess.run(
            ["git", "show", f"{BASE_REF}:{path}"], cwd=ROOT, capture_output=True, check=True, timeout=30
        ).stdout
    except OSError, subprocess.SubprocessError:
        return None
    return _flatten(json.loads(out.decode("utf-8")))


@pytest.mark.parametrize("locale_file", sorted(LOCALES.glob("*/*.json")), ids=lambda p: f"{p.parent.name}/{p.name}")
def test_existing_keys_keep_their_interpolation_variables(locale_file: Path) -> None:
    rel = locale_file.relative_to(ROOT).as_posix()
    base = _base(rel)
    if base is None:
        pytest.skip(f"{BASE_REF} 不可用")
    current = _flatten(json.loads(locale_file.read_text(encoding="utf-8")))
    changed = {
        key: (sorted(set(_VAR.findall(text))), sorted(set(_VAR.findall(current[key]))))
        for key, text in base.items()
        if key in current and set(_VAR.findall(text)) != set(_VAR.findall(current[key]))
    }
    assert changed == {}

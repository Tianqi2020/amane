"""(fork) JavLibrary 的单部失败类别与停止原因代号在页面上都要有中英文说明."""

from __future__ import annotations

import json
import re
from pathlib import Path

import pytest

import amane.javlibrary_sync
from amane.javlibrary_sync.errors import StopReason
from amane.javlibrary_sync.gateway import translate_source_error
from amane.net.errors import FailureReason, SourceError

_LOCALES = Path(__file__).parents[2] / "web" / "src" / "i18n" / "locales"


def _item_categories() -> set[str]:
    """``ItemFailed`` 能带出的全部固定类别: 源码里写死的字符串与常量, 加请求失败里不算整体停的那些."""
    found: set[str] = {"interrupted"}  # 想要写到一半被取消 / 关停时记的
    for path in Path(amane.javlibrary_sync.__path__[0]).glob("*.py"):
        text = path.read_text(encoding="utf-8")
        constants = dict(re.findall(r'^([A-Z_]+) = "([a-z0-9_]+)"', text, re.MULTILINE))
        for literal, name in re.findall(r'ItemFailed\((?:"([a-z0-9_]+)"|([A-Z_]+)\b)', text):
            found.add(literal or constants[name])
    for reason in FailureReason:
        error = translate_source_error(SourceError(reason))
        found.add(getattr(error, "category", ""))
    return found - {""}


@pytest.mark.parametrize("locale", ["zh-CN", "en"])
def test_every_failure_code_has_a_label(locale: str) -> None:
    result = json.loads((_LOCALES / locale / "tasks.json").read_text(encoding="utf-8"))["result"]
    failures = result.get("javlibraryFailure", {})
    categories = _item_categories()
    assert {"page_unrecognized", "no_ajax_id", "number_mismatch", "parse_error", "timeout"} <= categories

    assert sorted((categories | {"site_error", "http"}) - set(failures)) == []
    for kind in ("javlibrarySync", "javlibraryWant"):
        assert sorted({r.value for r in StopReason} - set(result[kind]["stopped"])) == []

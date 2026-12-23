"""(fork) 使用说明、界面文案与提示信息里写的设置位置「设置 → 页 → 块或设置项」必须是设置页上现有的名称.

设置页的分页与分块由 ``web/src/components/settings-layout/layout.ts`` 登记, 名称在 ``settings.json``; 移动或更名后未同步的文案在此报出.
"""

import json
import re
from collections.abc import Iterator
from functools import cache
from pathlib import Path

import pytest

ROOT = Path(__file__).resolve().parents[1]
LOCALE = ROOT / "web/src/i18n/locales/zh-CN"

_PATH = re.compile(r"设置 (?:→|>) ([^」|\n]*)")
_SEPARATOR = re.compile(r" (?:→|>) ")
_TAIL = re.compile(r"[,;:()（\[\]{}\"`*]|\.(?!\w)")
"""位置之后的正文从这里开始; 名称自带的括号说明 (「来源顺序 (按类型)」) 同样不参与比较."""
_OTHER_PROGRAMS = {"Webhook"}
"""CloudDrive2 的设置页."""


def _name(text: str) -> str:
    return _TAIL.split(text)[0].strip()


def _strings(node: object, key: str = "") -> Iterator[tuple[str, str]]:
    if isinstance(node, dict):
        for child_key, child in node.items():
            yield from _strings(child, child_key)
    elif isinstance(node, str):
        yield key, node


@cache
def _known() -> tuple[frozenset[str], frozenset[str]]:
    """设置页的页名; 块与设置项的名称."""
    settings = json.loads((LOCALE / "settings.json").read_text("utf-8"))
    layout = settings["layout"]
    pages = {name for page, name in layout["pages"].items() if page != "javlibrary_sync"}  # 不在设置侧栏显示
    labels = {text for key, text in _strings(settings["fields"]) if key == "label"}
    inner = {*layout["blocks"].values(), *settings["tabs"].values(), layout["advanced"], *labels}
    return frozenset(map(_name, pages)), frozenset(map(_name, inner))


def _wrong(text: str) -> list[str]:
    pages, inner = _known()
    wrong: list[str] = []
    for found in _PATH.finditer(text):
        page, *rest = map(_name, _SEPARATOR.split(found[1]))
        if page not in _OTHER_PROGRAMS and (page not in pages or not set(rest[:1]) <= inner):
            wrong.append(" → ".join(["设置", page, *rest]))
    return wrong


def test_settings_paths_exist() -> None:
    files = [
        *(ROOT / "docs/user").glob("*.md"),
        *LOCALE.glob("*.json"),
        *(ROOT / "src/amane").rglob("*.py"),
    ]
    wrong = {str(path.relative_to(ROOT)): found for path in files if (found := _wrong(path.read_text("utf-8")))}
    assert wrong == {}


@pytest.mark.parametrize(
    ("text", "wrong"),
    [
        ("在「设置 → 网站与网络 → 站点配置 → javdb」中填写", []),
        ("在「设置 → 网站与网络 → r18.dev 数据库」中填写", []),
        ("| 设置 → 任务、文件监控与核对 → 文件监控 → 媒体扩展名 | 空 |", []),
        ("「设置 → 来源与取值 → 来源顺序 (按类型)」决定顺序", []),
        ("打开 **设置 → Webhook → 添加 Webhook**", []),
        ("在「设置 → 影片刮削 → 站点配置」中填写", ["设置 → 影片刮削 → 站点配置"]),
        ("相差超出容差 (设置 > 片长核对). 视频", ["设置 → 片长核对"]),
        ("「设置 → 网站与网络 → 没有这一块」", ["设置 → 网站与网络 → 没有这一块"]),
    ],
)
def test_detects_outdated_paths(text: str, wrong: list[str]) -> None:
    assert _wrong(text) == wrong

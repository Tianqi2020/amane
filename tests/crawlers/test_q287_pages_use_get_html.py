"""(fork) Q287 守卫: 影片站取网页一律经 ``get_html`` (被质询时按 ``use_browser`` 转浏览器 / 过盾).

绕开它的直接请求必须在下面登记并写明原因 (源码里同样要有说明)."""

from __future__ import annotations

import ast
from pathlib import Path

SITES = Path(__file__).parents[2] / "src" / "amane" / "crawlers" / "sites"

#: 不经浏览器的 ``client`` 方法 (``get_json`` / ``get_bytes`` 取的是接口与文件, 不是网页).
RAW = {"get_text", "post_html", "request"}

ALLOWED = {
    ("giga.py", "request"): "年龄确认入口: 要读应答头的 Set-Cookie, 渲染结果给不出",
    ("jav321.py", "post_html"): "检索只有 POST 表单, 浏览器渲染只支持 GET",
    ("surugaya.py", "request"): "检索页与按 404 返回正文的页: 过盾服务不转发 cookie, 经它取会静默变成 0 件",
    ("wayback_dmm.py", "request"): "HEAD 核对图片地址, 不取网页",
}


def _raw_calls() -> set[tuple[str, str]]:
    found: set[tuple[str, str]] = set()
    for path in SITES.glob("*.py"):
        for node in ast.walk(ast.parse(path.read_text(encoding="utf-8"))):
            if (
                isinstance(node, ast.Attribute)
                and node.attr in RAW
                and isinstance(node.value, ast.Attribute)
                and node.value.attr == "client"
            ):
                found.add((path.name, node.attr))
    return found


def test_q287_film_sites_fetch_pages_through_get_html() -> None:
    assert _raw_calls() - set(ALLOWED) == set()


def test_q287_allow_list_has_no_stale_entries() -> None:
    assert set(ALLOWED) - _raw_calls() == set()

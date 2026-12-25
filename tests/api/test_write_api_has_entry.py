"""(fork) 写接口要么界面上有入口, 要么在接口说明里写明只给程序 / 脚本用; 两样都没有的新接口在这里失败.

「界面上有入口」: 手写的前端代码里出现生成的调用名 (接口函数名的驼峰写法, 或加 ``Mutation`` / ``Options``), 或出现该接口的路径.
"""

import re
from pathlib import Path
from typing import NamedTuple

from amane.api.app import create_app

PROGRAM_ONLY = "只给程序 / 脚本用"
_WEB = Path(__file__).resolve().parents[2] / "web" / "src"
_WRITES = {"POST", "PUT", "PATCH", "DELETE"}

#: 前端没调用、也不写上面那句的接口, 各写理由 (键是接口函数名).
_EXCEPTIONS: dict[str, str] = {
    "manual_merge_facets": "人工确认重名组直接合并: 给脚本用, 那个路由文件这一批有别人在改, 说明下一批补",
}


def _hand_written() -> str:
    return "\n".join(
        path.read_text(encoding="utf-8")
        for path in sorted(_WEB.rglob("*.ts*"))
        if not {"client", "__tests__"} & set(path.relative_to(_WEB).parts)
    )


def _camel(name: str) -> str:
    head, *rest = name.split("_")
    return head + "".join(part[:1].upper() + part[1:] for part in rest)


class _Op(NamedTuple):
    method: str
    path: str
    name: str
    description: str


def _routes() -> list[_Op]:
    spec = create_app().openapi()
    ops = [
        _Op(method.upper(), path, op["operationId"], op.get("description", ""))
        for path, item in spec["paths"].items()
        for method, op in item.items()
        if method.upper() in _WRITES
    ]
    assert len(ops) > 200, "写接口没有列全"
    return ops


def _called(route: _Op, source: str, words: set[str]) -> bool:
    name = _camel(route.name)
    if words & {name, f"{name}Mutation", f"{name}Options"}:
        return True
    pattern = re.sub(r"\\\{[^}]+\\\}", r"[^`\"']*?", re.escape(route.path.removeprefix("/api")))
    return re.search(pattern + r"(?=[`\"'?])", source) is not None


def test_every_write_api_has_a_ui_entry_or_says_program_only() -> None:
    source = _hand_written()
    words = set(re.findall(r"\w+", source))
    missing = sorted(
        f"{r.method} {r.path} ({r.name})"
        for r in _routes()
        if r.name not in _EXCEPTIONS and PROGRAM_ONLY not in r.description and not _called(r, source, words)
    )
    assert not missing, f"写接口既没有界面入口, 说明里也没写「{PROGRAM_ONLY}」: {missing}"


def test_exceptions_are_still_needed() -> None:
    source = _hand_written()
    words = set(re.findall(r"\w+", source))
    routes = {r.name: r for r in _routes()}
    stale = sorted(n for n in _EXCEPTIONS if n not in routes or _called(routes[n], source, words))
    assert not stale, f"例外清单里的接口已不需要: {stale}"

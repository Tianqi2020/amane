"""(fork) fork_lint.py --fix 的函数内 import 部分: 能挪到模块顶部的挪上去, 不能挪的写上抑制理由.

不挪的情形 (按顺序判): 在 ``if`` / ``try`` 块里按条件导入; 原处注释说明了要延迟; 挪上去会成环 (按
``src`` 的模块级导入图判); 测试在来源模块上替换这个名字 (挪上去后替换不到); 只在某个系统有的模块或可选依赖;
模块顶部已有同名的别的绑定; 拿掉后代码块空了.
"""

import ast
import re
import sys
from collections.abc import Iterator
from pathlib import Path

PACKAGE = "amane"
DEFERRED = re.compile(r"延迟|延后|惰性|局部导入|成环|循环|导入环|放函数里|放在这里|重依赖|可选依赖|不能放模块顶部|只在")
PLATFORM = {"winreg", "msvcrt", "ctypes.wintypes", "fcntl", "pwd", "grp", "resource", "termios"}


def module_name(root: Path, path: Path) -> str:
    parts = list(path.relative_to(root / "src").with_suffix("").parts)
    if parts[-1] == "__init__":
        parts.pop()
    return ".".join(parts)


def targets(module: str, is_package: bool, node: ast.Import | ast.ImportFrom, known: set[str]) -> Iterator[str]:
    """一条 import 语句实际会加载的本包模块."""
    if isinstance(node, ast.Import):
        names = [alias.name for alias in node.names]
    else:
        prefix = node.module or ""
        if node.level:
            base = module.split(".")
            base = base[: len(base) - node.level + (1 if is_package else 0)]
            prefix = ".".join([*base, *([prefix] if prefix else [])])
        names = [prefix, *(f"{prefix}.{alias.name}" for alias in node.names)]
    for name in names:
        parts = name.split(".")
        for end in range(1, len(parts) + 1):
            candidate = ".".join(parts[:end])
            if candidate in known:
                yield candidate


def top_level(body: list[ast.stmt]) -> Iterator[ast.Import | ast.ImportFrom]:
    """导入模块时就执行的 import (不进函数体, 不算 ``if TYPE_CHECKING``)."""
    for node in body:
        if isinstance(node, ast.Import | ast.ImportFrom):
            yield node
        elif isinstance(node, ast.If):
            if "TYPE_CHECKING" not in ast.dump(node.test):
                yield from top_level(node.body)
            yield from top_level(node.orelse)
        elif isinstance(node, ast.Try):
            for block in (node.body, node.orelse, node.finalbody, *(handler.body for handler in node.handlers)):
                yield from top_level(block)
        elif isinstance(node, ast.ClassDef | ast.With):
            yield from top_level(node.body)


class Graph:
    def __init__(self, root: Path) -> None:
        self.root = root
        paths = sorted((root / "src" / PACKAGE).rglob("*.py"))
        self.paths = {module_name(root, path): path for path in paths}
        self.known = set(self.paths)
        self.edges: dict[str, set[str]] = {}
        self.third_party_at_top: set[str] = set()
        for name, path in self.paths.items():
            tree = ast.parse(path.read_text(encoding="utf-8"))
            self.edges[name] = set()
            for node in top_level(tree.body):
                self.add(name, node)
                if isinstance(node, ast.Import):
                    self.third_party_at_top.update(alias.name.split(".")[0] for alias in node.names)
                elif not node.level and node.module:
                    self.third_party_at_top.add(node.module.split(".")[0])

    def add(self, module: str, node: ast.Import | ast.ImportFrom) -> None:
        package = self.paths[module].name == "__init__.py"
        self.edges[module].update(set(targets(module, package, node, self.known)) - {module})

    def cycles(self, module: str, node: ast.Import | ast.ImportFrom) -> bool:
        """加上这条模块级 import 后, 目标能不能绕回本模块."""
        package = self.paths[module].name == "__init__.py"
        parents = {module.rsplit(".", n)[0] for n in range(1, module.count(".") + 1)}
        pending = [name for name in targets(module, package, node, self.known) if name not in parents]
        seen: set[str] = set()
        while pending:
            current = pending.pop()
            if current == module:
                return True
            if current in seen:
                continue
            seen.add(current)
            parts = current.split(".")
            pending.extend(self.edges.get(current, ()))
            # 导入子模块会先执行各级父包
            pending.extend(
                parent for n in range(1, len(parts)) if (parent := ".".join(parts[:n])) not in parents | seen
            )
        return False


def patched_names(root: Path) -> set[str]:
    """测试里按名字替换过的属性 (``setattr(mod, "x", ...)``、``patch("a.b.x")``、``mod.x = ...``)."""
    found: set[str] = set()
    for path in (root / "tests").rglob("*.py"):
        text = path.read_text(encoding="utf-8", errors="replace")
        found.update(re.findall(r"""(?:setattr|patch\.object)\(\s*[\w.\[\]]+,\s*["'](\w+)["']""", text))
        found.update(re.findall(r"""(?:setattr|patch)\(\s*["']amane\.[\w.]*?\.(\w+)["']""", text))
    return found


def top_bindings(tree: ast.Module) -> dict[str, str]:
    """模块级名字 -> 它的来源 (import 的写法, 其它绑定记空串)."""
    found: dict[str, str] = {}
    for node in tree.body:
        if isinstance(node, ast.Import | ast.ImportFrom):
            for alias in node.names:
                found[alias.asname or alias.name.split(".")[0]] = origin(node, alias)
        elif isinstance(node, ast.FunctionDef | ast.AsyncFunctionDef | ast.ClassDef):
            found[node.name] = ""
        elif isinstance(node, ast.Assign | ast.AnnAssign):
            for item in node.targets if isinstance(node, ast.Assign) else [node.target]:
                if isinstance(item, ast.Name):
                    found[item.id] = ""
    return found


def origin(node: ast.Import | ast.ImportFrom, alias: ast.alias) -> str:
    if isinstance(node, ast.Import):
        return alias.name
    return f"{'.' * node.level}{node.module or ''}:{alias.name}"


def reason_to_stay(
    graph: Graph, module: str, node: ast.Import | ast.ImportFrom, parent: ast.AST, lines: list[str], patched: set[str]
) -> str | None:
    if isinstance(parent, ast.If | ast.Try | ast.ExceptHandler):
        return "按条件导入"
    comment_lines = [lines[node.lineno - 1].partition("#")[2]]
    above = node.lineno - 2
    while above >= 0 and lines[above].lstrip().startswith("#"):
        comment_lines.append(lines[above])
        above -= 1
    if DEFERRED.search(" ".join(comment_lines)):
        return "延迟导入 (见注释)"
    if graph.cycles(module, node):
        return "避免循环导入"
    if hit := sorted(alias.name for alias in node.names if alias.name in patched):
        return f"测试在来源模块上替换 {hit[0]}, 用时再取"
    names = [alias.name for alias in node.names] if isinstance(node, ast.Import) else [node.module or ""]
    for name in names:
        if name in PLATFORM:
            return "只在部分系统上有的模块"
        top = name.split(".")[0]
        if (
            not (isinstance(node, ast.ImportFrom) and node.level)
            and top not in sys.stdlib_module_names
            and top != PACKAGE
            and top not in graph.third_party_at_top
        ):
            return "可选或启动时不需要的依赖"
    return None


def parents_of(tree: ast.Module) -> dict[ast.AST, ast.AST]:
    return {child: node for node in ast.walk(tree) for child in ast.iter_child_nodes(node)}


def fix_file(graph: Graph, path: Path, rows: set[int], patched: set[str]) -> tuple[int, int]:
    """处理一个文件里这些行上的函数内 import, 返回 (挪到顶部的条数, 写抑制的条数)."""
    module = module_name(graph.root, path)
    raw = path.read_bytes()
    newline = "\r\n" if b"\r\n" in raw else "\n"
    lines = raw.decode("utf-8").replace("\r\n", "\n").split("\n")
    hoisted: list[str] = []
    noqa = 0
    # 从下往上改, 上面的行号不动
    for row in sorted(rows, reverse=True):
        tree = ast.parse("\n".join(lines))
        parents = parents_of(tree)
        node = next(
            (n for n in ast.walk(tree) if isinstance(n, ast.Import | ast.ImportFrom) and n.lineno == row), None
        )
        if node is None:
            continue
        reason = reason_to_stay(graph, module, node, parents[node], lines, patched)
        bindings = top_bindings(tree)
        wanted = {alias.asname or alias.name.split(".")[0]: origin(node, alias) for alias in node.names}
        if reason is None and any(name in bindings and bindings[name] != source for name, source in wanted.items()):
            reason = "模块顶部有同名绑定"
        end = node.end_lineno or node.lineno
        if reason is None:
            rest = lines[: row - 1] + lines[end:]
            try:
                ast.parse("\n".join(rest))
            except SyntaxError:
                reason = "拿掉后代码块为空"
            else:
                lines = rest
                if any(name not in bindings for name in wanted):
                    hoisted.append(ast.unparse(node))
                    graph.add(module, node)
                continue
        code, mark, comment = lines[row - 1].partition("#")
        comment = comment.strip()
        if comment.startswith("noqa"):
            continue
        tail = f"; {comment}" if mark and comment else ""
        lines[row - 1] = f"{code.rstrip()}  # noqa: PLC0415 {reason}{tail}"
        noqa += 1
    if hoisted:
        tree = ast.parse("\n".join(lines))
        imports = [node for node in tree.body if isinstance(node, ast.Import | ast.ImportFrom)]
        if imports:
            at = imports[-1].end_lineno or imports[-1].lineno
        else:
            first = tree.body[0]
            at = (first.end_lineno or 1) if isinstance(first, ast.Expr) else first.lineno - 1
        lines[at:at] = list(reversed(hoisted))
    path.write_text("\n".join(lines), encoding="utf-8", newline=newline)
    return len(hoisted), noqa

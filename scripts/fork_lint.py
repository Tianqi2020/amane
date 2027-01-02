"""(fork) 只查 fork 加的行的规范检查 (上游原有代码不改, 方便以后同步上游).

用法::

    uv run python scripts/fork_lint.py            # 检查, 有违规退出码 1
    uv run python scripts/fork_lint.py --fix      # 补标注、挪函数内 import、还原只改排版的行
    uv run python scripts/fork_lint.py --only py  # 只查后端 (不需要 web/node_modules)

"fork 加的行" = 工作区相对上游基线 (``scripts/fork_upstream_base.txt``) 新增的行.

规则 (说明见 docs/dev/upstream-sync.md「检查脚本」):

- FORK001 上游文件里改动的代码块没有 ``(fork)`` 标注 (只改 import、注释、空行的不算)
- FORK002 函数内 import (ruff PLC0415); 确需延迟导入的写 ``# noqa: PLC0415 <理由>``
- FORK003 global 语句 (ruff PLW0603); 确需的写 ``# noqa: PLW0603 <理由>``
- FORK004 上面两种抑制没写理由
- FORK005 (只报不拦) 固定属性名的 getattr / hasattr; 确需的写 ``# fork-lint: getattr <理由>``
- FORK006 (只报不拦) 前端 ``as`` 类型断言, 本行和上一行都没有注释说明
- FORK007 上游代码只改了排版
"""

import argparse
import ast
import io
import json
import re
import shutil
import subprocess
import sys
from collections.abc import Iterable
from dataclasses import dataclass, field
from pathlib import Path

import fork_lint_imports

BASE_FILE = "scripts/fork_upstream_base.txt"
UPSTREAM_URL = "https://github.com/sqzw-x/amane.git"
SCOPES = {"py": ("src/amane",), "web": ("web/src",)}
SUFFIXES = {"py": (".py",), "web": (".ts", ".tsx")}
# 生成物与上游迁移, 不查
SKIPPED = re.compile(r"(^web/src/client/|routeTree\.gen\.ts$|\.d\.ts$|/__tests__/|\.test\.tsx?$)")
MARK = "(fork)"
WINDOW = 3
HUNK = re.compile(r"^@@ -(\d+)(?:,(\d+))? \+(\d+)(?:,(\d+))? @@")
NOQA = re.compile(r"#\s*noqa:\s*(?P<codes>[A-Z]+\d+(?:[,\s]+[A-Z]+\d+)*)(?P<reason>.*)$")
GETATTR_OK = re.compile(r"#\s*fork-lint:\s*getattr\s+\S")
ADVISORY = {"FORK005", "FORK006"}
"""只报不拦: 存量多, 逐处要人写理由; ``--strict`` 时同样算违规."""
RUFF_RULES = {"PLC0415": ("FORK002", "函数内 import"), "PLW0603": ("FORK003", "global 语句")}


@dataclass(frozen=True)
class Hunk:
    start: int
    """新文件里第一行 (从 1 起)."""
    added: tuple[str, ...]
    removed: tuple[str, ...]

    @property
    def lines(self) -> range:
        return range(self.start, self.start + len(self.added))


@dataclass
class ChangedFile:
    path: str
    lang: str
    upstream: bool
    hunks: list[Hunk] = field(default_factory=list)

    @property
    def added_lines(self) -> set[int]:
        return {line for hunk in self.hunks for line in hunk.lines}


@dataclass(frozen=True)
class Violation:
    rule: str
    path: str
    line: int
    message: str


@dataclass(frozen=True)
class Anchor:
    line: int
    jsx: bool
    headers: tuple[int, ...]


@dataclass
class Source:
    """一个文件里判规则要用到的信息."""

    text: str
    trivia: set[int]
    anchors: dict[int, Anchor]
    as_lines: list[tuple[int, int, int]] = field(default_factory=list)
    fingerprint: str = ""

    @property
    def lines(self) -> list[str]:
        return self.text.split("\n")


def git(root: Path, *args: str, check: bool = True) -> subprocess.CompletedProcess[str]:
    return subprocess.run(
        ["git", "-C", str(root), "-c", "core.quotepath=false", *args],
        capture_output=True,
        text=True,
        encoding="utf-8",
        errors="replace",
        check=check,
    )


def resolve_base(root: Path, override: str | None) -> str:
    """上游基线提交. 浅克隆里没有就按 sha 单独取一次."""
    base = override or (root / BASE_FILE).read_text(encoding="utf-8").split()[0]

    def present() -> bool:
        return git(root, "cat-file", "-e", f"{base}^{{commit}}", check=False).returncode == 0

    for remote in ("origin", UPSTREAM_URL):
        if present():
            break
        git(root, "fetch", "--quiet", "--depth=1", "--no-tags", remote, base, check=False)
    if not present():
        raise SystemExit(f"fork_lint: 取不到上游基线提交 {base}, 先 git fetch {UPSTREAM_URL}")
    if override is None:
        # 本地有 upstream 远端时顺带核对: 同步过上游却没改基线文件, 上游的新行会被当成 fork 的
        merged = git(root, "merge-base", "HEAD", "upstream/main", check=False).stdout.strip()
        full = git(root, "rev-parse", f"{base}^{{commit}}").stdout.strip()
        if merged and merged != full and git(root, "merge-base", "--is-ancestor", full, merged, check=False).returncode == 0:
            raise SystemExit(f"fork_lint: 已并入更新的上游 ({merged[:9]}), 把 {BASE_FILE} 改成它")
    return base


def parse_diff(diff: str) -> dict[str, list[Hunk]]:
    """解析 ``git diff -U0``: 新路径 -> 改动块."""
    found: dict[str, list[Hunk]] = {}
    path = ""
    start = 0
    added: list[str] = []
    removed: list[str] = []
    in_hunk = False

    def flush() -> None:
        if in_hunk and added:
            found.setdefault(path, []).append(Hunk(start, tuple(added), tuple(removed)))
        added.clear()
        removed.clear()

    for line in diff.split("\n"):
        header = HUNK.match(line)
        if header:
            flush()
            in_hunk = True
            start = int(header.group(3))
        elif line.startswith("diff --git "):
            flush()
            in_hunk = False
        elif not in_hunk:
            if line.startswith("+++ b/"):
                path = line[6:].rstrip("\t")
        elif line.startswith("+"):
            added.append(line[1:])
        elif line.startswith("-"):
            removed.append(line[1:])
    flush()
    return found


def changed_files(root: Path, base: str, langs: Iterable[str]) -> list[ChangedFile]:
    langs = tuple(langs)
    scopes = [scope for lang in langs for scope in SCOPES[lang]]
    upstream = set(git(root, "ls-tree", "-r", "--name-only", base, "--", *scopes).stdout.splitlines())
    hunks = parse_diff(git(root, "diff", "-U0", "-M", "--no-color", "--no-ext-diff", base, "--", *scopes).stdout)
    renamed = {
        parts[2]: parts[1]
        for line in git(root, "diff", "--name-status", "-M", base, "--", *scopes).stdout.splitlines()
        if (parts := line.split("\t"))[0].startswith("R")
    }
    for path in git(root, "ls-files", "--others", "--exclude-standard", "--", *scopes).stdout.splitlines():
        text = (root / path).read_text(encoding="utf-8", errors="replace")
        hunks[path] = [Hunk(1, tuple(text.split("\n")), ())]
    files: list[ChangedFile] = []
    for path, blocks in sorted(hunks.items()):
        lang = next((lang for lang in langs if path.endswith(SUFFIXES[lang])), None)
        if lang is None or SKIPPED.search(path) or "/alembic/versions/" in path:
            continue
        files.append(ChangedFile(path, lang, path in upstream or path in renamed, blocks))
    return files


# ---- 语法信息 ----


def python_source(text: str, wanted: Iterable[int]) -> Source:
    tree = ast.parse(text)
    lines = text.split("\n")
    trivia = {number for number, line in enumerate(lines, 1) if not line.strip() or line.lstrip().startswith("#")}
    strings: list[tuple[int, int]] = []
    headers: list[tuple[int, int, int]] = []
    for node in ast.walk(tree):
        if isinstance(node, ast.Import | ast.ImportFrom):
            trivia.update(range(node.lineno, (node.end_lineno or node.lineno) + 1))
        elif isinstance(node, ast.Expr) and isinstance(node.value, ast.Constant) and isinstance(node.value.value, str):
            trivia.update(range(node.lineno, (node.end_lineno or node.lineno) + 1))
        elif isinstance(node, ast.FunctionDef | ast.AsyncFunctionDef | ast.ClassDef):
            first = min([node.lineno, *(item.lineno for item in node.decorator_list)])
            headers.append((first, node.end_lineno or first, node.lineno))
        if isinstance(node, ast.JoinedStr | ast.Constant) and (node.end_lineno or 0) > node.lineno:
            strings.append((node.lineno, node.end_lineno or node.lineno))
    anchors: dict[int, Anchor] = {}
    for line in wanted:
        current = line
        while True:
            opening = min((start for start, end in strings if start < current <= end), default=current)
            while opening > 1 and lines[opening - 2].rstrip().endswith("\\"):
                opening -= 1
            if opening == current:
                break
            current = opening
        anchors[line] = Anchor(current, False, tuple(first for first, end, _ in headers if first < line <= end))
    return Source(text, trivia, anchors, fingerprint=ast.dump(tree))


def web_sources(root: Path, texts: dict[str, str], wanted: dict[str, list[int]]) -> dict[str, Source]:
    typescript = root / "web" / "node_modules" / "typescript"
    node = shutil.which("node")
    if not typescript.is_dir() or node is None:
        raise SystemExit("fork_lint: 查前端需要 node 和 web/node_modules (pnpm install), 或用 --only py")
    request = {
        "typescript": str(typescript),
        "files": [{"path": path, "text": text, "lines": wanted.get(path, [])} for path, text in texts.items()],
    }
    done = subprocess.run(
        [node, str(Path(__file__).with_name("fork_lint_ts.cjs"))],
        input=json.dumps(request),
        capture_output=True,
        text=True,
        encoding="utf-8",
        check=False,
    )
    if done.returncode != 0:
        raise SystemExit(f"fork_lint: 前端解析失败\n{done.stderr}")
    sources: dict[str, Source] = {}
    for (path, text), result in zip(texts.items(), json.loads(done.stdout), strict=True):
        anchors = {
            int(line): Anchor(item["line"], item["jsx"], tuple(item["headers"]))
            for line, item in result["anchors"].items()
        }
        as_lines = [(item[0], item[1], item[2]) for item in result["asLines"]]
        sources[path] = Source(text, set(result["trivia"]), anchors, as_lines, result["tokens"])
    return sources


def read(root: Path, path: str) -> str:
    return (root / path).read_text(encoding="utf-8").replace("\r\n", "\n")


def load_sources(root: Path, files: list[ChangedFile]) -> dict[str, Source]:
    sources: dict[str, Source] = {}
    texts: dict[str, str] = {}
    wanted: dict[str, list[int]] = {}
    for item in files:
        starts = [hunk.start for hunk in item.hunks]
        if item.lang == "py":
            sources[item.path] = python_source(read(root, item.path), starts)
        else:
            texts[item.path] = read(root, item.path)
            wanted[item.path] = starts
    if texts:
        sources.update(web_sources(root, texts, wanted))
    return sources


# ---- 规则 ----


def reformat_only(hunk: Hunk) -> bool:
    """删掉的上游行和新加的行去掉空白与逗号后相同, 且缩进没变 (整段挪进新代码块的不算)."""
    if not hunk.added or not hunk.removed or hunk.added == hunk.removed:
        return False

    def squeeze(lines: tuple[str, ...]) -> str:
        return re.sub(r"[\s,]", "", "".join(lines))

    def indent(line: str) -> int:
        return len(line) - len(line.lstrip())

    return bool(squeeze(hunk.added)) and squeeze(hunk.added) == squeeze(hunk.removed) and indent(
        hunk.added[0]
    ) == indent(hunk.removed[0])


def code_lines(hunk: Hunk, source: Source) -> list[int]:
    return [line for line in hunk.lines if line not in source.trivia]


def is_marked(hunk: Hunk, source: Source, added: set[int]) -> bool:
    lines = source.lines
    anchor = source.anchors[hunk.start].line

    def marked(first: int, last: int) -> bool:
        return any(MARK in line for line in lines[max(0, first - 1) : last])

    if marked(min(anchor, hunk.start) - WINDOW, hunk.start + len(hunk.added) - 1 + WINDOW):
        return True
    # fork 新增并已标注的函数内部
    return any(
        header in added and marked(header - WINDOW, header + WINDOW) for header in source.anchors[hunk.start].headers
    )


def unmarked_hunks(item: ChangedFile, source: Source) -> list[Hunk]:
    if not item.upstream:
        return []
    added = item.added_lines
    return [
        hunk
        for hunk in item.hunks
        if code_lines(hunk, source) and not reformat_only(hunk) and not is_marked(hunk, source, added)
    ]


def getattr_violations(item: ChangedFile, source: Source, added: set[int]) -> list[Violation]:
    lines = source.lines
    found: list[Violation] = []
    for node in ast.walk(ast.parse(source.text)):
        if (
            isinstance(node, ast.Call)
            and isinstance(node.func, ast.Name)
            and node.func.id in ("getattr", "hasattr")
            and len(node.args) >= 2
            and isinstance(node.args[1], ast.Constant)
            and node.lineno in added
            and not any(GETATTR_OK.search(line) for line in lines[node.lineno - 1 : node.end_lineno])
        ):
            found.append(Violation("FORK005", item.path, node.lineno, f"固定属性名的 {node.func.id}"))
    return found


def noqa_violations(item: ChangedFile, source: Source, added: set[int]) -> list[Violation]:
    lines = source.lines
    found: list[Violation] = []
    for number in sorted(added):
        match = NOQA.search(lines[number - 1]) if number <= len(lines) else None
        if match and set(re.split(r"[,\s]+", match["codes"])) & set(RUFF_RULES) and not match["reason"].strip(" :#-—"):
            found.append(Violation("FORK004", item.path, number, "抑制没写理由"))
    return found


def assertion_violations(item: ChangedFile, source: Source, added: set[int]) -> list[Violation]:
    lines = source.lines

    def commented(number: int) -> bool:
        return 0 < number <= len(lines) and any(token in lines[number - 1] for token in ("//", "/*", "*/"))

    return [
        Violation("FORK006", item.path, type_line, "as 断言没有说明理由")
        for type_line, start, end in source.as_lines
        if type_line in added and not any(commented(line) for line in (start - 1, start, end, type_line - 1, type_line))
    ]


def ruff_violations(root: Path, files: list[ChangedFile]) -> list[Violation]:
    targets = {item.path: item.added_lines for item in files if item.lang == "py"}
    if not targets:
        return []
    done = subprocess.run(
        [sys.executable, "-m", "ruff", "check", "--no-cache", "--output-format", "json", "--select"]
        + [",".join(RUFF_RULES), *SCOPES["py"]],
        cwd=root,
        capture_output=True,
        text=True,
        encoding="utf-8",
        check=False,
    )
    if done.returncode not in (0, 1):
        raise SystemExit(f"fork_lint: ruff 失败\n{done.stderr}")
    found: list[Violation] = []
    for entry in json.loads(done.stdout):
        path = Path(entry["filename"]).resolve().relative_to(root.resolve()).as_posix()
        line = entry["location"]["row"]
        if line in targets.get(path, set()):
            rule, message = RUFF_RULES[entry["code"]]
            found.append(Violation(rule, path, line, message))
    return found


def check(root: Path, base: str, langs: Iterable[str]) -> list[Violation]:
    files = changed_files(root, base, langs)
    sources = load_sources(root, files)
    found = ruff_violations(root, files)
    for item in files:
        source = sources[item.path]
        added = item.added_lines
        for hunk in unmarked_hunks(item, source):
            found.append(Violation("FORK001", item.path, code_lines(hunk, source)[0], "上游文件里的改动没标 (fork)"))
        if item.upstream:
            found.extend(
                Violation("FORK007", item.path, hunk.start, "上游代码只改了排版")
                for hunk in item.hunks
                if reformat_only(hunk)
            )
        if item.lang == "py":
            found.extend(getattr_violations(item, source, added))
            found.extend(noqa_violations(item, source, added))
        else:
            found.extend(assertion_violations(item, source, added))
    return sorted(found, key=lambda v: (v.path, v.line, v.rule))


# ---- 自动修复 ----


def mark_comment(lang: str, jsx: bool) -> str:
    if lang == "py":
        return f"# {MARK}"
    return f"{{/* {MARK} */}}" if jsx else f"// {MARK}"


def fixed_text(item: ChangedFile, source: Source) -> str:
    """补标注、还原只改了排版的上游行后的全文."""
    lines = source.lines
    edits: list[tuple[int, int, list[str]]] = []  # (起始下标, 替换行数, 新内容)
    if item.upstream:
        edits.extend(
            (hunk.start - 1, len(hunk.added), list(hunk.removed)) for hunk in item.hunks if reformat_only(hunk)
        )
    planned: list[int] = []
    for hunk in unmarked_hunks(item, source):
        anchor = source.anchors[hunk.start]
        if any(anchor.line - WINDOW <= line <= hunk.start + len(hunk.added) - 1 + WINDOW for line in planned):
            continue
        # 注释放在改动块第一行之上; 第一行是空行时顺着往下找有内容的行
        target = anchor.line
        while target < len(lines) and not lines[target - 1].strip():
            target += 1
        here = lines[target - 1]
        indent = here[: len(here) - len(here.lstrip())]
        edits.append((target - 1, 0, [indent + mark_comment(item.lang, anchor.jsx)]))
        planned.append(target)
    for index, count, replacement in sorted(edits, key=lambda e: (e[0], e[1]), reverse=True):
        lines[index : index + count] = replacement
    return "\n".join(lines)


def fix_imports(root: Path, base: str) -> None:
    """函数内 import 挪到顶部或写抑制理由, 再让 ruff 排好 import."""
    found = [item for item in ruff_violations(root, changed_files(root, base, ("py",))) if item.rule == "FORK002"]
    if not found:
        return
    rows: dict[str, set[int]] = {}
    for item in found:
        rows.setdefault(item.path, set()).add(item.line)
    graph = fork_lint_imports.Graph(root)
    patched = fork_lint_imports.patched_names(root)
    hoisted = noqa = 0
    for path, numbers in sorted(rows.items()):
        moved, suppressed = fork_lint_imports.fix_file(graph, root / path, numbers, patched)
        hoisted += moved
        noqa += suppressed
    for command in (["check", "--select", "I", "--fix"], ["format"]):
        subprocess.run([sys.executable, "-m", "ruff", *command, "--quiet", *rows], cwd=root, check=False)
    print(f"fork_lint: 函数内 import 挪到顶部 {hoisted} 条, 写抑制理由 {noqa} 条")


def fix(root: Path, base: str, langs: Iterable[str]) -> int:
    """返回改过的文件数. 改完语法树 (前端按记号串) 必须和改前一致, 否则该文件不写."""
    files = changed_files(root, base, langs)
    sources = load_sources(root, files)
    changed: dict[str, str] = {}
    for item in files:
        text = fixed_text(item, sources[item.path])
        if text != sources[item.path].text:
            changed[item.path] = text
    web = {path: text for path, text in changed.items() if not path.endswith(".py")}
    reparsed = web_sources(root, web, {}) if web else {}
    written = 0
    for path, text in changed.items():
        if path.endswith(".py"):
            same = ast.dump(ast.parse(text)) == sources[path].fingerprint
        else:
            # 排版还原会去掉多余的尾随逗号, 比对时不计逗号
            def bare(fingerprint: str) -> list[str]:
                return [token for token in fingerprint.split("\u0001") if token != ","]

            same = bare(reparsed[path].fingerprint) == bare(sources[path].fingerprint)
        if not same:
            print(f"fork_lint: {path} 补标注后语法树变了, 没写, 请手工处理", file=sys.stderr)
            continue
        raw = (root / path).read_bytes()
        newline = "\r\n" if b"\r\n" in raw else "\n"
        (root / path).write_text(text, encoding="utf-8", newline=newline)
        written += 1
    return written


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(description="只查 fork 加的行的规范检查")
    parser.add_argument("--fix", action="store_true", help="补 (fork) 标注、还原只改了排版的上游行")
    parser.add_argument("--base", help=f"上游基线提交, 默认读 {BASE_FILE}")
    parser.add_argument("--strict", action="store_true", help="FORK005 / FORK006 也算违规")
    parser.add_argument("--only", choices=sorted(SCOPES), help="只查一侧")
    parser.add_argument("--root", type=Path, default=Path(__file__).resolve().parent.parent)
    args = parser.parse_args(argv)
    langs = (args.only,) if args.only else tuple(SCOPES)
    base = resolve_base(args.root, args.base)
    if args.fix:
        if "py" in langs:
            fix_imports(args.root, base)
        # 插入注释会改变行号和相邻关系, 重复到没有可改为止
        for _ in range(3):
            written = fix(args.root, base, langs)
            print(f"fork_lint: 改了 {written} 个文件")
            if not written:
                break
    everything = check(args.root, base, langs)
    found = [item for item in everything if args.strict or item.rule not in ADVISORY]
    for item in found:
        print(f"{item.path}:{item.line}: {item.rule} {item.message}")

    def summary(items: list[Violation]) -> str:
        counts: dict[str, int] = {}
        for item in items:
            counts[item.rule] = counts.get(item.rule, 0) + 1
        return ", ".join(f"{rule} {count}" for rule, count in sorted(counts.items()))

    if advisory := [item for item in everything if item not in found]:
        print(f"fork_lint: 另有 {len(advisory)} 处只报不拦 ({summary(advisory)}), --strict 查看")
    print(f"fork_lint: {len(found)} 处违规" + (f" ({summary(found)})" if found else ""))
    return 1 if found else 0


if __name__ == "__main__":
    if isinstance(sys.stdout, io.TextIOWrapper):
        sys.stdout.reconfigure(encoding="utf-8")
    sys.exit(main())

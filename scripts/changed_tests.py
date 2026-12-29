"""(fork) 推送前在本机先跑跟改动相关的测试: ``just test-changed [base] [pytest 参数...]``. 整套仍以 GitHub CI 为准.

改动 = ``base`` (默认 origin/main) 与当前工作区的差异, 含已提交、未提交与未跟踪的文件. 按下面的规则挑测试文件:

- 改了的测试文件 (``tests/**/test_*.py``) 本身;
- 改了 ``tests/<目录>/conftest.py``: 跑那个目录; 改了 ``tests/`` 下的辅助模块 (如 ``tests/helpers.py``) 或被别的测试 import 的测试文件:
  跑引用它的测试 (含同目录 ``from .x import``);
- 改了 ``src/amane/a/b.py``: 跑源码里提到 ``amane.a.b`` 的测试 (import 与 monkeypatch 的字符串都算), 以及
  ``tests/a/`` 下文件名含 ``b`` 的测试; 包的 ``__init__.py`` 按包名 ``amane.a`` 找;
- 改了 ``scripts/x.py``: 跑提到 ``scripts.x`` 的测试.

根目录的 ``conftest.py``、``tests/conftest.py``、``pyproject.toml``、``uv.lock`` 影响整套, 只提示, 不在本机跑整套.
挑出的文件交给 pytest; 照常经 ``tests/pytest_slot_queue.py`` 全机排队, 名额被占时会等. 挑中超过 ``--max`` (默认 150) 个只列不跑.
"""

from __future__ import annotations

import argparse
import re
import subprocess
import sys
from pathlib import Path

ROOT = Path(__file__).resolve().parent.parent
WHOLE_SUITE = {"conftest.py", "tests/conftest.py", "pyproject.toml", "uv.lock"}
_SMALL = 3  # 不多于这么多个文件时不开 xdist: 起 4 个进程各自收集反而更慢
_MAX = 150  # 挑中再多就接近整套了: 本机只列不跑, 交给 CI


def _git(*args: str) -> list[str]:
    out = subprocess.run(["git", *args], cwd=ROOT, capture_output=True, text=True, encoding="utf-8", check=True).stdout
    return [line.strip() for line in out.splitlines() if line.strip()]


def changed_files(base: str) -> list[str]:
    merge_base = _git("merge-base", base, "HEAD")[0]
    files = set(_git("diff", "--name-only", merge_base)) | set(_git("ls-files", "--others", "--exclude-standard"))
    return sorted(files)


def _module_patterns(dotted: str) -> list[re.Pattern[str]]:
    package, _, name = dotted.rpartition(".")
    patterns = [re.compile(rf"\b{re.escape(dotted)}(?![\w.])"), re.compile(rf"\b{re.escape(dotted)}\.")]
    if package:
        imported = rf"from\s+{re.escape(package)}\s+import\s+(?:\([^)]*\b{name}\b[^)]*\)|[^\n]*\b{name}\b)"
        patterns.append(re.compile(imported))
    return patterns


def select(changed: list[str], test_texts: dict[str, str]) -> tuple[dict[str, str], list[str]]:
    """挑出的测试文件 → 原因; 另返回只提示不跑的说明."""
    picked: dict[str, str] = {}
    notes: list[str] = []

    def pick(path: str, reason: str) -> None:
        picked.setdefault(path, reason)

    def referencing(dotted: str, reason: str) -> None:
        patterns = _module_patterns(dotted)
        package, _, name = dotted.rpartition(".")
        folder = package.replace(".", "/") + "/"
        # 同目录的相对导入: ``from .name import x`` / ``from . import name``
        relative = re.compile(rf"from\s+\.{re.escape(name)}\s+import|from\s+\.\s+import\s+[^\n]*\b{re.escape(name)}\b")
        for path, text in test_texts.items():
            if any(p.search(text) for p in patterns) or (path.startswith(folder) and relative.search(text)):
                pick(path, reason)

    for file in changed:
        rel = Path(file)
        if file in WHOLE_SUITE:
            notes.append(f"{file} 影响整套测试: 本机不跑整套, 交给 GitHub CI")
        elif file in test_texts:
            pick(file, "改了这个测试")
            referencing(".".join(rel.with_suffix("").parts), f"引用了 {file}")
        elif rel.parts[:1] == ("tests",) and rel.name == "conftest.py":
            folder = rel.parent.as_posix() + "/"
            for path in test_texts:
                if path.startswith(folder):
                    pick(path, f"{file} 改了")
        elif rel.parts[:1] == ("tests",) and rel.suffix == ".py":
            referencing(".".join(rel.with_suffix("").parts), f"引用了 {file}")
        elif rel.parts[:2] == ("src", "amane") and rel.suffix == ".py":
            parts = rel.with_suffix("").parts[1:]
            if parts[-1] == "__init__":
                parts = parts[:-1]
            referencing(".".join(parts), f"引用了 {file}")
            if len(parts) >= 3 and len(parts[-1]) >= 4:
                folder = "tests/" + "/".join(parts[1:-1]) + "/"
                for path in test_texts:
                    if path.startswith(folder) and parts[-1] in Path(path).stem:
                        pick(path, f"与 {file} 同名")
        elif rel.parts[:1] == ("scripts",) and rel.suffix == ".py":
            referencing(".".join(rel.with_suffix("").parts), f"引用了 {file}")
    return dict(sorted(picked.items())), notes


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(prog="just test-changed", description=(__doc__ or "").splitlines()[0])
    parser.add_argument("--base", default="origin/main", help="跟哪个提交比 (默认 origin/main)")
    parser.add_argument("--list", action="store_true", help="只列出挑中的测试和原因, 不跑")
    parser.add_argument(
        "--max", type=int, default=_MAX, help=f"挑中超过这么多个文件就只列不跑, 交给 CI (默认 {_MAX}; 0 不设上限)"
    )
    args, pytest_args = parser.parse_known_args(argv)

    test_texts = {
        path.relative_to(ROOT).as_posix(): path.read_text(encoding="utf-8", errors="replace")
        for path in (ROOT / "tests").rglob("test_*.py")
    }
    picked, notes = select(changed_files(args.base), test_texts)
    for note in notes:
        sys.stdout.write(f"[提示] {note}\n")
    if not picked:
        sys.stdout.write("没有跟改动相关的 Python 测试.\n")
        return 0
    sys.stdout.write(f"挑中 {len(picked)} 个测试文件 (与 {args.base} 比):\n")
    for path, reason in picked.items():
        sys.stdout.write(f"  {path}  ← {reason}\n")
    if args.list:
        return 0
    if args.max and len(picked) > args.max:
        sys.stdout.write(f"挑中 {len(picked)} 个, 超过 {args.max} 个: 本机不跑, 交给 GitHub CI (要跑加 --max 0).\n")
        return 0
    parallel = ["-n", "4", "--dist", "worksteal"] if len(picked) > _SMALL else []
    command = [sys.executable, "-m", "pytest", "-q", *parallel, *pytest_args, *picked]
    sys.stdout.flush()
    return subprocess.run(command, cwd=ROOT, check=False).returncode


if __name__ == "__main__":
    raise SystemExit(main())

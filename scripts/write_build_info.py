"""打包前写出 ``src/amane/_build_commit.py``, 供打包版的 ``amane.build_info.code_version`` 读取.

用法: ``python scripts/write_build_info.py [--remove]``. 打包脚本在 PyInstaller 之前调用, 结束后加 ``--remove``
删除; 生成文件已列入 .gitignore, 留在源码树里会让源码运行误读过期提交号 (源码运行优先取 git, 仅 git 不可用时才读它).
"""

from __future__ import annotations

import argparse
import sys
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT / "src"))

from amane.build_info import git_commit_id  # noqa: E402

TARGET = ROOT / "src" / "amane" / "_build_commit.py"


def main() -> int:
    parser = argparse.ArgumentParser()
    parser.add_argument("--remove", action="store_true", help="删除已生成的文件")
    args = parser.parse_args()
    if args.remove:
        TARGET.unlink(missing_ok=True)
        return 0
    commit = git_commit_id()
    if commit is None:
        sys.stderr.write("git 提交号不可用, 无法写出 _build_commit.py\n")
        return 1
    TARGET.write_text(f'"""由 scripts/write_build_info.py 生成, 不入库."""\n\nCOMMIT = "{commit}"\n', encoding="utf-8")
    sys.stdout.write(f"写出 {TARGET}: {commit}\n")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())

"""数据目录不能放在源码仓库里 (Q126).

从源码检出 (有 ``pyproject.toml`` 与 ``.git``) 直接运行时, 没设 ``AMANE_DATA_DIR`` 会落到相对路径 ``./data``;
在仓库目录里跑一次就会在仓库里建出库文件 (哪怕只是 0 字节的空库), 和别处的真实数据混淆, 也可能被误提交.
这里在建目录 / 建库之前检查, 落在仓库里就直接报错, 不建任何文件. 打包后的程序与容器没有这样的检出, 不受影响.
"""

from pathlib import Path

import amane


class DataDirInSourceTreeError(RuntimeError):
    """数据目录落在源码仓库里."""


def source_checkout_root() -> Path | None:
    """当前运行的 amane 来自源码检出时返回仓库根目录, 否则 (打包、装成普通包) 返回 ``None``."""
    root = Path(amane.__file__).resolve().parents[2]
    if (root / "pyproject.toml").is_file() and (root / ".git").exists():
        return root
    return None


def ensure_outside_source_checkout(path: Path, *, root: Path | None = None) -> None:
    """``path`` (数据目录或库文件) 落在源码仓库里时抛 ``DataDirInSourceTreeError``; ``root`` 缺省为当前检出."""
    root = root if root is not None else source_checkout_root()
    if root is None:
        return
    target = Path(path).resolve()
    if target == root or target.is_relative_to(root):
        raise DataDirInSourceTreeError(
            f"数据目录不能放在源码仓库里: {target} 在 {root} 下. "
            "请用环境变量 AMANE_DATA_DIR 指到仓库外的目录 (例如 E:\\Claude\\NAS-Emby\\amane-dev\\data) 再运行."
        )

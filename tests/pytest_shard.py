"""pytest 插件: 把整套测试按文件拆成 N 份, CI 的几台机器各跑一份 (说明见 docs/dev/testing.md「CI 分片」).

``--shard=I/N`` (I 从 1 起) 只收集分到第 I 份的测试文件; 别的文件在收集阶段就跳过, 连导入都不做, 所以收集时间也跟着拆开.

分法: 每个测试文件的权重取 ``tests/shard_weights.json`` 里按平台 (linux / windows) 记的秒数, 由
``python -m tests.pytest_shard update`` 从 CI 的 junit 结果生成; 表里没有的文件 (新加的) 按文件大小折算成秒数.
按权重从大到小依次放进当前最轻的一份. 同一份代码在同一平台上算出的分法处处相同, 每个文件恰好落在一份里,
N 份合起来就是整套 (``tests/test_pytest_shard.py`` 守这一点). 表过时只影响各份是否均匀, 不会漏测.

不带 ``--shard`` 时本插件什么都不做.
"""

from __future__ import annotations

import argparse
import fnmatch
import heapq
import json
import math
import re
import sys
import xml.etree.ElementTree as ET
import zlib
from dataclasses import dataclass, field
from pathlib import Path
from typing import TYPE_CHECKING, Final

import pytest

if TYPE_CHECKING:
    from collections.abc import Iterable, Mapping, Sequence

WEIGHTS_FILE: Final = Path(__file__).with_name("shard_weights.json")
_SKIP_DIRS: Final = frozenset({"__pycache__", "node_modules"})
_STATE = pytest.StashKey["ShardState"]()


def platform_key() -> str:
    return "windows" if sys.platform == "win32" else "linux"


def parse_shard(text: str) -> tuple[int, int]:
    """``"2/6"`` → ``(2, 6)``; 格式不对或越界抛 ``ValueError``."""
    index_text, sep, total_text = text.partition("/")
    if not sep:
        raise ValueError(f"--shard 要写成 I/N (如 2/6), 收到 {text!r}")
    index, total = int(index_text), int(total_text)
    if total < 1 or not 1 <= index <= total:
        raise ValueError(f"--shard 越界: {text!r} (要 1 <= I <= N)")
    return index, total


def assign(files: Mapping[str, float], total: int) -> dict[str, int]:
    """按权重把文件分成 ``total`` 份 (份号从 1 起): 权重大的先放, 每次放进当前最轻的一份, 同样轻时放份号小的."""
    loads: list[tuple[float, int]] = [(0.0, shard) for shard in range(1, total + 1)]
    result: dict[str, int] = {}
    for path, weight in sorted(files.items(), key=lambda kv: (-kv[1], kv[0])):
        load, shard = heapq.heappop(loads)
        result[path] = shard
        heapq.heappush(loads, (load + weight, shard))
    return result


def estimate_weights(sizes: Mapping[str, int], known: Mapping[str, float]) -> dict[str, float]:
    """每个文件的权重: 表里有的用表里的秒数, 没有的按「表里文件的总秒数 / 总字节数」把文件大小折成秒数."""
    measured = {path: known[path] for path in sorted(sizes) if path in known}
    measured_bytes = sum(sizes[path] for path in measured)
    rate = math.fsum(measured.values()) / measured_bytes if measured_bytes else 1.0  # 与目录读取顺序无关
    return {path: measured.get(path, sizes[path] * rate) for path in sizes}


def load_weights(path: Path = WEIGHTS_FILE, platform: str | None = None) -> dict[str, float]:
    try:
        data = json.loads(path.read_text(encoding="utf-8"))
    except FileNotFoundError:
        return {}
    return {str(k): float(v) for k, v in data.get("platforms", {}).get(platform or platform_key(), {}).items()}


def discover(root: Path, patterns: Sequence[str]) -> dict[str, int]:
    """``root/tests`` 下所有测试文件 → 字节数 (键是相对 ``root`` 的 posix 路径)."""
    sizes: dict[str, int] = {}
    for file in (root / "tests").rglob("*.py"):
        rel = file.relative_to(root)
        if any(part.startswith(".") or part in _SKIP_DIRS for part in rel.parts[:-1]):
            continue
        if any(fnmatch.fnmatch(file.name, pattern) for pattern in patterns):
            sizes[rel.as_posix()] = file.stat().st_size
    return sizes


def fallback_shard(rel: str, total: int) -> int:
    """不在 ``tests/`` 下 (命令行另给的路径) 的文件按路径的 crc32 定份, 各台机器结果一样."""
    return zlib.crc32(rel.encode("utf-8")) % total + 1


@dataclass
class ShardState:
    index: int
    total: int
    root: Path
    patterns: tuple[str, ...]
    _plan: dict[str, int] | None = None
    _weights: dict[str, float] = field(default_factory=dict)

    def plan(self) -> dict[str, int]:
        if self._plan is None:
            self._weights = estimate_weights(discover(self.root, self.patterns), load_weights())
            self._plan = assign(self._weights, self.total)
        return self._plan

    def shard_of(self, rel: str) -> int:
        return self.plan().get(rel) or fallback_shard(rel, self.total)

    def summary(self) -> str:
        mine = [path for path, shard in self.plan().items() if shard == self.index]
        seconds = sum(self._weights[path] for path in mine)
        return f"分片 {self.index}/{self.total} ({platform_key()}): {len(mine)} 个测试文件, 按记录约 {seconds:.0f} 秒 (单进程)"


def pytest_addoption(parser: pytest.Parser) -> None:
    parser.addoption(
        "--shard",
        default=None,
        metavar="I/N",
        help="(amane) 只跑 N 份里的第 I 份 (按文件分, 见 tests/pytest_shard.py)",
    )


def pytest_configure(config: pytest.Config) -> None:
    text = config.getoption("--shard")
    if not text:
        return
    try:
        index, total = parse_shard(text)
    except ValueError as exc:
        raise pytest.UsageError(str(exc)) from None
    patterns = tuple(config.getini("python_files"))
    config.stash[_STATE] = ShardState(index, total, config.rootpath, patterns)


def pytest_report_header(config: pytest.Config) -> str | None:
    state = config.stash.get(_STATE, None)
    return state.summary() if state else None


def pytest_ignore_collect(collection_path: Path, config: pytest.Config) -> bool | None:
    state = config.stash.get(_STATE, None)
    if state is None or collection_path.suffix != ".py":
        return None
    if not any(fnmatch.fnmatch(collection_path.name, pattern) for pattern in state.patterns):
        return None
    try:
        rel = collection_path.relative_to(state.root).as_posix()
    except ValueError:
        rel = collection_path.as_posix()
    return True if state.shard_of(rel) != state.index else None


# ---- 生成权重表: python -m tests.pytest_shard update --run <Actions 运行号>  (或直接给 junit 文件 / 文件夹) ----


def _file_of(classname: str, root: Path) -> str | None:
    """junit 的 classname (``tests.api.test_x`` 或 ``tests.api.test_x.TestY``) → 测试文件的相对路径."""
    parts = classname.split(".")
    if not all(parts):
        return None
    for end in range(len(parts), 0, -1):
        candidate = Path(*parts[:end]).with_suffix(".py")
        if (root / candidate).is_file():
            return candidate.as_posix()
    return None


def durations_from_junit(paths: Iterable[Path], root: Path) -> dict[str, float]:
    """各测试文件的总秒数 (junit 默认记的是每个用例 setup + call + teardown 的合计)."""
    totals: dict[str, float] = {}
    for path in paths:
        for case in ET.parse(path).iter("testcase"):
            rel = _file_of(case.get("classname", ""), root)
            if rel is not None:
                totals[rel] = totals.get(rel, 0.0) + float(case.get("time") or 0.0)
    return totals


def junit_by_platform(paths: Iterable[Path]) -> dict[str, list[Path]]:
    """按路径里的 ``linux`` / ``windows`` 分平台 (CI 的产物名是 ``junit-linux-I`` / ``junit-windows-I``)."""
    found: dict[str, list[Path]] = {}
    for path in paths:
        files = sorted(path.rglob("*.xml")) if path.is_dir() else [path]
        for file in files:
            text = f"{file.parent.name}/{file.name}".lower()  # 只看产物目录名与文件名, 不看上层路径
            platform = "windows" if "windows" in text else "linux" if "linux" in text else None
            if platform:
                found.setdefault(platform, []).append(file)
    return found


def write_weights(platform: str, totals: Mapping[str, float], path: Path = WEIGHTS_FILE) -> None:
    try:
        data = json.loads(path.read_text(encoding="utf-8"))
    except FileNotFoundError:
        data = {}
    platforms = data.setdefault("platforms", {})
    platforms[platform] = {file: round(seconds, 1) for file, seconds in sorted(totals.items())}
    data["platforms"] = dict(sorted(platforms.items()))
    path.write_text(json.dumps(data, ensure_ascii=False, indent=1) + "\n", encoding="utf-8", newline="\n")


def origin_repo(url: str) -> str | None:
    """``git remote get-url origin`` → ``owner/name`` (GitHub 的 https / ssh 地址); 认不出返回 None."""
    match = re.search(r"github\.com[:/]+([^/\s]+/[^/\s]+?)(?:\.git)?/?$", url.strip())
    return match.group(1) if match else None


def _main(argv: Sequence[str] | None = None) -> int:
    import subprocess
    import tempfile

    parser = argparse.ArgumentParser(prog="python -m tests.pytest_shard")
    sub = parser.add_subparsers(dest="command", required=True)
    update = sub.add_parser("update", help="用 junit 结果整平台改写权重表")
    update.add_argument("--run", help="Actions 运行号: 用 gh 下载这一轮的 junit-* 产物")
    update.add_argument("--repo", help="owner/name; 默认取 git 的 origin (gh 自己的默认可能是上游仓库)")
    update.add_argument("paths", nargs="*", type=Path, help="junit 文件或文件夹 (路径里要有 linux / windows)")
    args = parser.parse_args(argv)

    root = WEIGHTS_FILE.parent.parent
    with tempfile.TemporaryDirectory(prefix="amane-shard-junit-") as tmp:
        paths = list(args.paths)
        if args.run:
            repo = args.repo
            if repo is None:
                url = subprocess.run(
                    ["git", "remote", "get-url", "origin"], cwd=root, capture_output=True, text=True, check=False
                )
                repo = origin_repo(url.stdout)
            command = ["gh", "run", "download", args.run, "--pattern", "junit-*", "--dir", tmp]
            subprocess.run([*command, "--repo", repo] if repo else command, check=True)
            paths.append(Path(tmp))
        grouped = junit_by_platform(paths)
        if not grouped:
            sys.stderr.write("没有找到 junit 结果 (路径里要有 linux / windows), 没改\n")
            return 1
        for platform, files in sorted(grouped.items()):
            totals = durations_from_junit(files, root)
            write_weights(platform, totals)
            sys.stdout.write(
                f"{platform}: {len(files)} 份结果, {len(totals)} 个文件, 合计 {sum(totals.values()):.0f} 秒 → {WEIGHTS_FILE.name}\n"
            )
    return 0


if __name__ == "__main__":
    raise SystemExit(_main())

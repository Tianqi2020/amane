"""CI 与打包的守卫检查 (Q344, Q345, Q347): 只读仓库里的配置文件."""

from __future__ import annotations

import re
import tomllib
from pathlib import Path

import pytest
import yaml

ROOT = Path(__file__).resolve().parents[1]


def _workflows() -> list[Path]:
    """手写的工作流. ``*.lock.yml`` 由 gh-aw 生成, 不手改."""
    folder = ROOT / ".github" / "workflows"
    return sorted(p for p in folder.iterdir() if p.suffix in (".yml", ".yaml") and not p.name.endswith(".lock.yml"))


def test_q344_a_stuck_case_is_reported_by_name() -> None:
    """Q344: 单个用例卡住时打印栈 (栈里有用例名) 并结束进程, 不拖到作业时限."""
    options = tomllib.loads((ROOT / "pyproject.toml").read_text(encoding="utf-8"))["tool"]["pytest"]
    options = options.get("ini_options", options)
    assert 0 < int(options["faulthandler_timeout"]) <= 300
    assert options["faulthandler_exit_on_timeout"] is True


def test_q344_the_running_pytest_knows_the_exit_option(pytestconfig: pytest.Config) -> None:
    """Q344: 装着的 pytest 认得这个选项 (不认得的话写了也不生效)."""
    assert pytestconfig.getini("faulthandler_exit_on_timeout") is True


@pytest.mark.parametrize("workflow", _workflows(), ids=lambda p: p.name)
def test_q345_every_job_has_a_time_limit(workflow: Path) -> None:
    """Q345: 每个作业都写 timeout-minutes (缺省是 6 小时). 调用可复用工作流的作业不能写, 除外."""
    jobs = yaml.safe_load(workflow.read_text(encoding="utf-8"))["jobs"]
    assert [name for name, job in jobs.items() if "uses" not in job and "timeout-minutes" not in job] == []


def test_q347_windows_shell_targets_a_supported_dotnet() -> None:
    """Q347: 桌面外壳的目标框架还在支持期 (.NET 8 于 2026-11-10 停止支持), 打包工作流装同一大版本."""
    project = (ROOT / "winapp" / "Amane.csproj").read_text(encoding="utf-8")
    target = re.search(r"<TargetFramework>net(\d+)\.\d+-windows</TargetFramework>", project)
    assert target is not None
    assert int(target[1]) >= 10
    workflow = (ROOT / ".github" / "workflows" / "windows-app.yml").read_text(encoding="utf-8")
    assert re.findall(r'dotnet-version:\s*"(\d+)\.', workflow) == [target[1]]

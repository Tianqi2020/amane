"""(fork) .github/workflows 里的门: 预发布 tag 不当正式版发 (Q346), CI 里漏跑的测试看得见、有上限 (Q348, Q472)."""

from pathlib import Path
from typing import Any

import pytest
import yaml

_WORKFLOWS = Path(__file__).resolve().parents[2] / ".github" / "workflows"
# 打本体版本 tag 时会发 GitHub Release 的工作流
_RELEASES = ["cli-release.yaml", "macos-app.yml", "windows-app.yml"]
_STABLE_TAG = r"^v[0-9]+\.[0-9]+\.[0-9]+$"


def _jobs(name: str) -> dict[str, Any]:
    return yaml.safe_load((_WORKFLOWS / name).read_text(encoding="utf-8"))["jobs"]


def _steps(name: str, job: str) -> list[dict[str, Any]]:
    return _jobs(name)[job]["steps"]


def _all_steps(name: str) -> list[dict[str, Any]]:
    return [step for job in _jobs(name).values() for step in job["steps"]]


def _using(name: str, action: str) -> dict[str, Any]:
    [step] = [step for step in _all_steps(name) if step.get("uses", "").startswith(action)]
    return step


def test_every_release_workflow_is_covered() -> None:
    publishing = {
        path.name for path in _WORKFLOWS.glob("*.y*ml") if "softprops/action-gh-release" in path.read_text("utf-8")
    }

    assert publishing == {*_RELEASES, "android-app.yml"}
    # APP 的发版只认 app-* tag, 且不占 Latest
    assert _using("android-app.yml", "softprops/action-gh-release")["with"]["make_latest"] is False


@pytest.mark.parametrize("name", _RELEASES)
def test_only_a_plain_version_tag_is_a_release(name: str) -> None:
    [kind] = [step for step in _all_steps(name) if step.get("id") == "kind"]

    assert _STABLE_TAG in kind["run"]
    published = _using(name, "softprops/action-gh-release")["with"]
    assert published["prerelease"] == "${{ steps.kind.outputs.prerelease == 'true' }}"
    assert any("scripts/changelog.py extract" in step.get("run", "") for step in _all_steps(name))


def test_docker_latest_only_for_a_plain_version_tag() -> None:
    [kind] = [step for step in _all_steps("docker.yml") if step.get("id") == "kind"]
    meta = _using("docker.yml", "docker/metadata-action")["with"]

    assert _STABLE_TAG in kind["run"]
    assert "latest=false" in meta["flavor"]
    [latest] = [line for line in meta["tags"].splitlines() if "value=latest" in line]
    assert "enable=${{ steps.kind.outputs.prerelease == 'false' }}" in latest


def test_docs_deploy_is_gated() -> None:
    [decide] = [step for step in _steps("docs.yaml", "build") if step.get("id") == "pages"]

    assert _STABLE_TAG in decide["run"]  # 预发布 tag 不部署
    assert "HTTP 404" in decide["run"]  # 没开 Pages 时跳过, 不让发布失败
    assert _jobs("docs.yaml")["deploy"]["if"] == "needs.build.outputs.deploy == 'true'"


@pytest.mark.parametrize("job", ["test", "windows"])
def test_ci_test_jobs_install_ffmpeg(job: str) -> None:
    assert any("scripts/ci_ffmpeg.py" in step.get("run", "") for step in _steps("ci.yaml", job))


def test_ci_can_install_rar_when_the_owner_turns_it_on() -> None:
    found = [step for step in _steps("ci.yaml", "test") if step.get("name") == "Setup rar"]

    assert found, "CI 没有装 rar 的步骤"
    [rar] = found
    # rar 是收费软件: 默认不装, 由仓库变量打开
    assert rar["if"] == "vars.CI_INSTALL_RAR == 'true'"
    assert "AMANE_REAL_RAR=" in rar["run"]


def test_ci_fails_when_more_tests_run_nowhere() -> None:
    jobs = _jobs("ci.yaml")

    assert "skips" in jobs, "CI 没有核「哪边都没跑到」的任务"
    job = jobs["skips"]

    assert job["needs"] == ["test", "windows"]
    assert any("scripts/check_skips.py" in step.get("run", "") for step in job["steps"])

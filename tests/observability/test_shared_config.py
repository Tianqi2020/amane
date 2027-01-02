"""(fork) 任务设置快照: 内容相同的只存一份; 旧副本转换与没人用的清理."""

import json
import os
import zipfile
from io import BytesIO
from pathlib import Path
from types import SimpleNamespace
from typing import Any, cast
from unittest.mock import AsyncMock

import pytest

from amane.app.trash_janitor import TrashJanitor
from amane.config import HotSettings
from amane.db.models import Task, TaskStatus, TaskType
from amane.observability import shared_config
from amane.observability.export import build_record_zip
from amane.observability.export_redact import Redactor
from amane.observability.recorder import Recorder, task_dir_for

_OLD = 1_767_225_600
_TEXT = '{\n  "llm": {\n    "api_key": "***"\n  }\n}\n'


def _record(log_dir: Path, task_id: int, hot: HotSettings | None = None) -> Path:
    task = Task(id=task_id, type=TaskType.SCRAPE, status=TaskStatus.RUNNING, payload={"number": "ABC-123"}, priority=0)
    rec = Recorder.begin(log_dir, task, hot or HotSettings())
    root = task_dir_for(log_dir, task_id)
    assert json.loads((root / "task.json").read_text(encoding="utf-8"))["config_hot"]
    task.status = TaskStatus.DONE
    rec.finalize(task, success=True, error=None, debug_capture=False)
    return root


def _ident(root: Path) -> str:
    return json.loads((root / "task.json").read_text(encoding="utf-8"))["config_hot"]


def _copies(tasks: Path) -> list[Path]:
    return sorted((tasks / "config").glob("*"))


def _legacy(tasks: Path, task_id: int, *, task_json: str | None = None, mtime: float = _OLD) -> Path:
    """旧版本的任务目录: 自带一份设置快照 (Windows 上 ``write_text`` 写成 CRLF)."""
    root = tasks / f"task-{task_id}"
    root.mkdir(parents=True)
    body = task_json if task_json is not None else json.dumps({"id": task_id, "type": "scrape", "status": "done"})
    (root / "task.json").write_text(body, encoding="utf-8")
    (root / "config.hot.json").write_bytes(_TEXT.replace("\n", "\r\n").encode())
    for path in root.iterdir():
        os.utime(path, (mtime, mtime))
    return root


def _age(tasks: Path) -> None:
    for path in _copies(tasks):
        os.utime(path, (_OLD, _OLD))


def test_same_settings_are_stored_once(tmp_path: Path):
    changed = HotSettings()
    changed.llm.api_key = "sk-secret"
    first, second, third = _record(tmp_path, 1), _record(tmp_path, 2), _record(tmp_path, 3, changed)

    assert _ident(first) == _ident(second) != _ident(third)
    assert len(_copies(tmp_path / "tasks")) == 2
    assert not any((root / "config.hot.json").exists() for root in (first, second, third))
    assert json.loads(shared_config.read(third))["llm"]["api_key"] == "***"


def test_begin_removes_leftover_own_copy(tmp_path: Path):
    root = task_dir_for(tmp_path, 1)
    root.mkdir(parents=True)
    (root / "config.hot.json").write_text("{}", encoding="utf-8")
    _record(tmp_path, 1)
    assert not (root / "config.hot.json").exists()


def test_begin_falls_back_to_own_copy(tmp_path: Path):
    (tmp_path / "tasks").mkdir()
    (tmp_path / "tasks" / "config").write_text("占位", encoding="utf-8")  # 建不出目录
    task = Task(id=1, type=TaskType.SCRAPE, status=TaskStatus.RUNNING, payload={}, priority=0)
    Recorder.begin(tmp_path, task, HotSettings()).close()
    root = task_dir_for(tmp_path, 1)
    assert json.loads((root / "config.hot.json").read_text(encoding="utf-8"))["llm"]
    assert json.loads((root / "task.json").read_text(encoding="utf-8"))["config_hot"] is None


def test_export_puts_shared_copy_back(tmp_path: Path):
    root = _record(tmp_path, 1)
    with zipfile.ZipFile(BytesIO(build_record_zip(tmp_path, 1))) as zf:
        assert zf.read("task-1/config.hot.json").decode() == Redactor()(shared_config.read(root))
    for path in _copies(tmp_path / "tasks"):
        path.unlink()
    with zipfile.ZipFile(BytesIO(build_record_zip(tmp_path, 1))) as zf:
        assert "task-1/config.hot.json" not in zf.namelist()


def test_convert_keeps_content_fields_and_mtime(tmp_path: Path):
    tasks = tmp_path / "tasks"
    roots = [_legacy(tasks, 1), _legacy(tasks, 2)]
    before = json.loads((roots[0] / "task.json").read_text(encoding="utf-8"))

    outcome = shared_config.convert(tasks, set())

    assert (outcome.converted, outcome.errors, sorted(outcome.task_ids)) == (2, 0, [1, 2])
    assert outcome.bytes == 2 * len(_TEXT.replace("\n", "\r\n").encode())
    (copy,) = _copies(tasks)
    assert copy.read_bytes() == _TEXT.encode()
    for root in roots:
        assert not (root / "config.hot.json").exists()
        assert not (root / "task.json.tmp").exists()
        assert shared_config.read(root) == _TEXT
        assert (root / "task.json").stat().st_mtime == _OLD
    assert json.loads((roots[0] / "task.json").read_text(encoding="utf-8")) == {**before, "config_hot": copy.stem}


def test_convert_leaves_active_recent_and_broken_tasks(tmp_path: Path):
    tasks = tmp_path / "tasks"
    active = _legacy(tasks, 1)
    recent = _legacy(tasks, 2)
    os.utime(recent / "task.json")
    broken = _legacy(tasks, 3, task_json="{坏")

    outcome = shared_config.convert(tasks, {1})

    assert (outcome.converted, outcome.errors) == (0, 1)
    assert all((root / "config.hot.json").is_file() for root in (active, recent, broken))
    assert (broken / "task.json").read_text(encoding="utf-8") == "{坏"


def test_convert_keeps_original_when_shared_copy_differs(tmp_path: Path):
    tasks = tmp_path / "tasks"
    ident = shared_config.store(tasks, _TEXT.encode())
    (tasks / "config" / f"{ident}.json").write_text("别的内容", encoding="utf-8")
    root = _legacy(tasks, 1)

    outcome = shared_config.convert(tasks, set())

    assert (outcome.converted, outcome.errors) == (0, 1)
    assert (root / "config.hot.json").is_file()
    assert "config_hot" not in (root / "task.json").read_text(encoding="utf-8")


def test_convert_does_not_overwrite_an_existing_reference(tmp_path: Path):
    tasks = tmp_path / "tasks"
    ident = shared_config.store(tasks, b"new")
    root = _legacy(tasks, 1, task_json=json.dumps({"id": 1, "config_hot": ident}))

    assert shared_config.convert(tasks, set()).converted == 1
    assert shared_config.read(root) == "new"


def test_sweep_removes_only_unused_old_copies(tmp_path: Path):
    tasks = tmp_path / "tasks"
    used = _ident(_record(tmp_path, 1))
    unused = shared_config.store(tasks, b"unused")
    _age(tasks)
    recent = shared_config.store(tasks, b"recent")

    outcome = shared_config.sweep(tasks)

    assert (outcome.removed, outcome.freed, outcome.remaining) == (1, len(b"unused"), 2)
    assert unused not in (used, recent)
    assert sorted(p.stem for p in _copies(tasks)) == sorted([used, recent])


def test_sweep_keeps_everything_when_a_task_json_is_unreadable(tmp_path: Path):
    tasks = tmp_path / "tasks"
    shared_config.store(tasks, b"unused")
    _age(tasks)
    _legacy(tasks, 1, task_json="{坏")

    outcome = shared_config.sweep(tasks)

    assert (outcome.removed, outcome.settled) == (0, False)
    assert len(_copies(tasks)) == 1


@pytest.mark.asyncio
async def test_janitor_converts_then_sweeps(tmp_path: Path):
    tasks = tmp_path / "tasks"
    root = _legacy(tasks, 1)
    shared_config.store(tasks, b"unused")
    _age(tasks)
    limits = SimpleNamespace(retention_days=30, app_log_keep_days=0, keep_below_bytes=1 << 30, max_total_bytes=1 << 30)
    config = SimpleNamespace(cold=SimpleNamespace(log_dir=tmp_path), hot=SimpleNamespace(logging=limits))
    forgotten: list[int] = []
    janitor = TrashJanitor(
        cast("Any", SimpleNamespace(list_task_ids=AsyncMock(return_value=set()))),
        cast("Any", config),
        cast("Any", None),
        forget_task_logs=forgotten.extend,
    )

    await janitor.run_logs_once()

    assert forgotten == [1]
    assert shared_config.read(root) == _TEXT
    assert [p.stem for p in _copies(tasks)] == [_ident(root)]

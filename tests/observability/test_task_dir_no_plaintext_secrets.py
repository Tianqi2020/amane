"""Q116: 任务目录 (含 archive 归档与导出包) 里任何文件都不得出现配置中的密钥原值."""

import json
import logging
import re
import shutil
import zipfile
from io import BytesIO
from pathlib import Path
from types import UnionType
from typing import Any, Union, get_args, get_origin

import pytest
import structlog
from pydantic import BaseModel

from amane.config import HotSettings
from amane.db.models import TaskStatus, TaskType
from amane.db.repository import Repository
from amane.handlers.protocol import TaskHandler, TaskResult
from amane.observability import setup_logging, shared_config
from amane.observability.export import build_record_zip
from amane.observability.recorder import get_recorder, task_dir_for
from amane.observability.redact import redact_hot
from amane.scheduler.worker import AsyncWorker
from amane.secret_scrub import is_secret_key, register_secrets
from tests.helpers import LOAD_TOLERANT_TIMEOUT
from tests.scheduler.test_worker import recv, stop_worker

_URL_FIELD_SUFFIXES = ("url", "dsn", "proxy")


def _unwrap(annotation: Any) -> tuple[str, Any]:
    """把字段类型归成 ("str" | "list_str" | "dict_str" | "model" | "dict_model" | "other", 内部类型)."""
    origin = get_origin(annotation)
    args = [a for a in get_args(annotation) if a is not type(None)]
    if origin in (Union, UnionType) and len(args) == 1:
        return _unwrap(args[0])
    if annotation is str:
        return "str", None
    if origin is list and args == [str]:
        return "list_str", None
    if origin is dict and len(args) == 2:
        if args[1] is str:
            return "dict_str", None
        if isinstance(args[1], type) and issubclass(args[1], BaseModel):
            return "dict_model", args[1]
    if isinstance(annotation, type) and issubclass(annotation, BaseModel):
        return "model", annotation
    return "other", None


def _fill(model: type[BaseModel], dump: dict[str, Any], path: str, markers: list[str]) -> None:
    """按模型结构递归: 名字像密钥 / URL 的 str、list[str]、dict[str, str] 字段填唯一假值 (dict 取默认里已有的条目)."""
    for name, field in model.model_fields.items():
        kind, inner = _unwrap(field.annotation)
        here = f"{path}.{name}" if path else name
        tag = re.sub(r"[^A-Z0-9]", "-", here.upper())
        secret = is_secret_key(name)
        urlish = name.endswith(_URL_FIELD_SUFFIXES)
        if kind == "model" and isinstance(dump.get(name), dict):
            _fill(inner, dump[name], here, markers)
        elif kind == "dict_model" and isinstance(dump.get(name), dict):
            for k, v in dump[name].items():
                _fill(inner, v, f"{here}.{k}", markers)
        elif kind in ("str", "list_str", "dict_str") and (secret or urlish):
            marker = f"FAKE-{tag}-{len(markers):03d}"
            markers.append(marker)
            if name.endswith("dsn"):
                value = f"postgresql://reader:{marker}@db.invalid:5432/r18"
            elif name.endswith("proxy"):
                value = f"http://user:{marker}@127.0.0.1:1"
            elif name.endswith("url"):
                value = f"https://user:{marker}@example.invalid/p?token={marker}-Q&x=1"
            else:
                value = marker
            dump[name] = [value] if kind == "list_str" else {"k": value} if kind == "dict_str" else value


def _fake_hot(*, debug_capture: bool) -> tuple[HotSettings, list[str]]:
    """按 HotSettings 的模型结构自动给所有密钥 / URL 类字段填假值, 不靠手写名单."""
    dump = HotSettings().model_dump(mode="json")
    markers: list[str] = []
    _fill(HotSettings, dump, "", markers)
    dump["plugins"] = {"acme.fake": {"enabled": True, "config": {"api_key": "FAKE-PLUGIN-KEY-0f1e2d"}}}
    markers.append("FAKE-PLUGIN-KEY-0f1e2d")
    dump["logging"]["debug_capture"] = debug_capture
    return HotSettings.model_validate(dump), markers


class _RecordingHandler(TaskHandler):
    """走真实 Recorder 的所有写入口: 叙事日志、出站 HTTP (含 body)、结果."""

    payload_type = dict

    def __init__(self, *, success: bool) -> None:
        self.success = success

    async def handle(self, payload: dict):
        rec = get_recorder()
        assert rec is not None
        logger = structlog.get_logger()
        logger.info("handler start", payload=payload)
        rec.record_http(
            method="GET",
            url="https://example.invalid/search?q=ABC-123",
            status=200 if self.success else 503,
            error=None if self.success else "boom",
            content_type="text/html",
            body=b"<html>page</html>",
            elapsed_ms=3,
        )
        rec.update_summary(sites_queried=["javdb"])
        if self.success:
            return TaskResult(success=True, result={})
        return TaskResult(success=False, error="boom")


def _scan_tree(root: Path, secrets: list[str]) -> list[str]:
    """返回出现密钥原值的文件 (相对路径); zip 逐项解开再查."""
    needles = [s.encode() for s in secrets]
    hits: list[str] = []
    for path in sorted(root.rglob("*")):
        if not path.is_file():
            continue
        data = path.read_bytes()
        blobs = [data]
        if zipfile.is_zipfile(path):
            with zipfile.ZipFile(path) as zf:
                blobs += [zf.read(n) for n in zf.namelist()]
        if any(n in b for n in needles for b in blobs):
            hits.append(str(path.relative_to(root)))
    return hits


@pytest.mark.asyncio(loop_scope="function")
@pytest.mark.parametrize("success", [True, False])
@pytest.mark.parametrize("debug_capture", [True, False])
async def test_task_dir_has_no_plaintext_secrets(repo: Repository, tmp_path: Path, success: bool, debug_capture: bool):
    log_dir = tmp_path / "logs"
    hot, secrets = _fake_hot(debug_capture=debug_capture)
    worker = AsyncWorker(
        repo=repo,
        handlers={
            TaskType.SCRAPE: _RecordingHandler(success=success),
            TaskType.ORGANIZE: _RecordingHandler(success=success),
        },
        poll_interval=0.05,
        log_dir=log_dir,
        get_hot=lambda: hot,
    )
    t1 = await repo.create_task(TaskType.SCRAPE, {"number": "ABC-123"})
    t2 = await repo.create_task(TaskType.ORGANIZE, {"library_id": 1})
    worker.start()
    try:
        await recv(worker, 2, timeout=LOAD_TOLERANT_TIMEOUT)
    finally:
        await stop_worker(worker)

    exports: list[Path] = []
    for task in (t1, t2):
        assert task.id is not None
        done = await repo.get_task(task.id)
        assert done is not None and done.status in (TaskStatus.DONE, TaskStatus.FAILED)
        root = task_dir_for(log_dir, task.id)
        assert shared_config.read(root)  # 确实走了真实的 begin
        assert not list(root.rglob(".secrets*"))
        export = tmp_path / f"export-{task.id}.zip"
        export.write_bytes(build_record_zip(log_dir, task.id))
        exports.append(export)

    # 启动器会把整个 logs 挪进 archive/<时间>/: 用复制模拟归档, 归档后同样不得有密钥
    shutil.copytree(log_dir, tmp_path / "archive" / "20260101-000000")
    assert list((log_dir / "tasks" / "config").glob("*.json"))  # 共用设置副本也在下面的扫描里
    assert _scan_tree(log_dir, secrets) == []
    assert _scan_tree(tmp_path / "archive", secrets) == []
    for export in exports:
        with zipfile.ZipFile(export) as zf:
            for name in zf.namelist():
                blob = zf.read(name)
                assert not any(s.encode() in blob for s in secrets), name
    # config.hot.json 脱敏而非丢弃: 结构仍在
    cfg = json.loads(shared_config.read(task_dir_for(log_dir, t1.id or 0)))
    assert cfg["llm"]["api_key"] == "***"


def test_fake_config_is_structure_driven_and_redact_hot_hides_all():
    """假值由模型结构自动生成: 新增密钥 / URL 字段会被自动填入, redact_hot 漏处理就失败."""
    hot, markers = _fake_hot(debug_capture=False)
    assert len(markers) >= 20  # 站点 cookie / token / proxy 等按站点展开, 数量只会增加
    dumped = json.dumps(redact_hot(hot.model_dump(mode="json")), ensure_ascii=False)
    leaked = [m for m in markers if m in dumped]
    assert leaked == []
    # 填值确实进了配置 (没被校验器吞掉)
    raw = json.dumps(hot.model_dump(mode="json"), ensure_ascii=False)
    assert all(m in raw for m in markers)


class _CrashingHandler(TaskHandler):
    """异常消息里拼进整份配置的 repr, 并在日志里直接记 settings: 模拟「出错时打印 settings」."""

    payload_type = dict

    def __init__(self, hot: HotSettings) -> None:
        self.hot = hot

    async def handle(self, payload: dict):
        structlog.get_logger().warning("settings at failure", dump=repr(self.hot), api_key="whatever-value")
        raise RuntimeError(f"upstream failed with settings {self.hot!r}")


@pytest.fixture
def _logging_to_files(tmp_path: Path):
    root = logging.getLogger("amane")
    saved = list(root.handlers)
    root.handlers.clear()
    logging.getLogger("amane.request").handlers.clear()
    structlog.reset_defaults()
    setup_logging(level="DEBUG", log_dir=tmp_path / "applogs")
    yield tmp_path / "applogs"
    for h in list(root.handlers):
        h.close()
    root.handlers.clear()
    root.handlers.extend(saved)
    structlog.reset_defaults()
    register_secrets({})


@pytest.mark.asyncio(loop_scope="function")
async def test_exception_with_settings_repr_never_reaches_logs(repo: Repository, tmp_path: Path, _logging_to_files):
    """M2/M3: handler 抛出带 repr(hot) 的异常: task.log / app.log / 任务目录 / 导出包里都没有假密钥."""
    hot, secrets = _fake_hot(debug_capture=False)
    register_secrets(hot.model_dump(mode="json"))  # 与 ConfigManager 加载 / 变更配置时一致
    log_dir = tmp_path / "logs"
    worker = AsyncWorker(
        repo=repo,
        handlers={TaskType.SCRAPE: _CrashingHandler(hot)},
        poll_interval=0.05,
        log_dir=log_dir,
        get_hot=lambda: hot,
    )
    task = await repo.create_task(TaskType.SCRAPE, {"number": "ABC-123"})
    worker.start()
    try:
        await recv(worker, 1, timeout=LOAD_TOLERANT_TIMEOUT)
    finally:
        await stop_worker(worker)
    for handler in logging.getLogger("amane").handlers:
        handler.flush()

    assert task.id is not None
    root = task_dir_for(log_dir, task.id)
    task_log = (root / "task.log").read_text(encoding="utf-8")
    assert ("settings at failure" in task_log and "task crashed" in task_log) or "upstream failed" in task_log
    app_log = (tmp_path / "applogs" / "app.log").read_text(encoding="utf-8")
    assert "upstream failed" in app_log  # 日志确实写了, 只是密钥被遮蔽
    assert "***" in app_log
    assert _scan_tree(log_dir, secrets) == []
    assert _scan_tree(tmp_path / "applogs", secrets) == []
    export = build_record_zip(log_dir, task.id)
    with zipfile.ZipFile(BytesIO(export)) as zf:
        assert not any(s.encode() in zf.read(n) for n in zf.namelist() for s in secrets)


def test_ws_log_handler_scrubs_stdlib_records():
    """L-a: WS 处理标准 logging 记录的分支也经过兜底遮蔽."""
    import asyncio

    from amane.observability.logging import WSEventLogHandler

    register_secrets({"llm": {"api_key": "FAKE-WS-KEY-123456"}})
    emitted: list[dict] = []

    class _Bus:
        async def emit(self, _type: object, data: dict) -> None:
            emitted.append(data)

    async def run() -> None:
        handler = WSEventLogHandler(_Bus())  # type: ignore[arg-type]
        record = logging.LogRecord("amane.x", logging.INFO, __file__, 1, "key FAKE-WS-KEY-123456 used", None, None)
        record.api_key = "whatever"
        handler.emit(record)
        await asyncio.sleep(0.05)

    asyncio.run(run())
    assert emitted and "FAKE-WS-KEY" not in json.dumps(emitted)
    assert emitted[0]["api_key"] == "***"


@pytest.mark.asyncio(loop_scope="function")
async def test_failed_result_error_field_is_scrubbed_before_storage(repo: Repository):
    """handler 返回的 result.error 带密钥原值时, 入库的 task.error 与 task.result["error"] 都已遮蔽."""
    secret = "FAKE-RESULT-KEY-9f8e7d6c"
    register_secrets({"llm": {"api_key": secret}})

    class _Failing(TaskHandler):
        payload_type = dict

        def __init__(self) -> None:
            pass

        async def handle(self, payload: dict):
            return TaskResult(success=False, error=f"bad {secret}", result={"error": f"detail {secret}", "n": 1})

    worker = AsyncWorker(repo=repo, handlers={TaskType.SCRAPE: _Failing()}, poll_interval=0.05)
    task = await repo.create_task(TaskType.SCRAPE, {})
    worker.start()
    try:
        await recv(worker, 1, timeout=LOAD_TOLERANT_TIMEOUT)
    finally:
        await stop_worker(worker)
    stored = await repo.get_task(task.id or 0)
    assert stored is not None
    assert secret not in json.dumps([stored.error, stored.result], ensure_ascii=False)
    assert stored.result is not None and stored.result["n"] == 1 and stored.result["error"] == "detail ***"


@pytest.mark.asyncio(loop_scope="function")
@pytest.mark.parametrize("password", ["84629173", "中文密码测试"])
async def test_digit_and_cjk_discard_password_in_task_error_is_masked(repo: Repository, password: str):
    hot = HotSettings()
    hot.discard.password = password
    register_secrets(hot.model_dump(mode="json"))

    class _Failing(TaskHandler):
        payload_type = dict

        def __init__(self) -> None:
            pass

        async def handle(self, payload: dict):
            raise RuntimeError(f"rar failed with password {password}")

    worker = AsyncWorker(repo=repo, handlers={TaskType.SCRAPE: _Failing()}, poll_interval=0.05)
    task = await repo.create_task(TaskType.SCRAPE, {})
    worker.start()
    try:
        await recv(worker, 1, timeout=LOAD_TOLERANT_TIMEOUT)
    finally:
        await stop_worker(worker)
    stored = await repo.get_task(task.id or 0)
    assert stored is not None and stored.error is not None
    detail = str((stored.result or {}).get("_error_detail", ""))  # 原文挪到详情里, 那里照样要掩掉
    shown = f"{stored.error}\n{detail}"  # 中文原文本来就直接当任务错误, 不另放详情
    assert password not in shown and "***" in shown

"""Q116: 任务目录 (含 archive 归档与导出包) 里任何文件都不得出现配置中的密钥原值."""

import json
import shutil
import zipfile
from pathlib import Path

import pytest
import structlog

from amane.config import HotSettings
from amane.db.models import TaskStatus, TaskType
from amane.db.repository import Repository
from amane.handlers.protocol import TaskHandler, TaskResult
from amane.observability.export import build_record_zip
from amane.observability.recorder import get_recorder, task_dir_for
from amane.plugins.models import PluginConfig
from amane.scheduler.worker import AsyncWorker
from tests.helpers import LOAD_TOLERANT_TIMEOUT
from tests.scheduler.test_worker import recv, stop_worker

# 合成的假密钥, 互相不是子串; 复合值 (代理 / DSN) 的密码部分单独作为标记, 用户名与主机不算密钥.
SECRETS: dict[str, str] = {
    "agent.api_key": "FAKE-AGENT-KEY-7f3a91",
    "llm.api_key": "FAKE-LLM-KEY-2b8c04",
    "nfo_import.api_key": "FAKE-NFO-KEY-91d5e6",
    "media_server.api_key": "FAKE-MEDIA-KEY-c40a17",
    "r18.dsn_password": "FAKE-DSN-PW-5e2b88",
    "r18.read_password": "FAKE-READ-PW-1a9d33",
    "network.proxy_password": "FAKE-PROXY-PW-8c7f20",
    "site.proxy_password": "FAKE-SITEPROXY-PW-3d6e51",
    "discard.password": "FAKE-RAR-PW-a1b2c3",
    "discard.previous": "FAKE-OLD-RAR-PW-d4e5f6",
    "plugin.api_key": "FAKE-PLUGIN-KEY-0f1e2d",
}


def _fake_hot(*, debug_capture: bool) -> tuple[HotSettings, list[str]]:
    hot = HotSettings()
    values = dict(SECRETS)
    hot.agent.api_key = values["agent.api_key"]
    hot.llm.api_key = values["llm.api_key"]
    hot.nfo_import.api_key = values["nfo_import.api_key"]
    hot.media_server.api_key = values["media_server.api_key"]
    hot.r18.dsn = f"postgresql://reader:{values['r18.dsn_password']}@db.invalid:5432/r18"
    hot.r18.read_password = values["r18.read_password"]
    hot.network.proxy = f"http://user:{values['network.proxy_password']}@127.0.0.1:1"
    hot.discard.password = values["discard.password"]
    hot.discard.previous_passwords = [values["discard.previous"]]
    hot.plugins["acme.fake"] = PluginConfig(config={"api_key": values["plugin.api_key"]})
    extra: list[str] = []
    for i, (name, cfg) in enumerate(hot.scraping.site_config.items()):
        cfg.cookie = {"session": f"FAKE-COOKIE-{i}-{name}"}
        extra.append(cfg.cookie["session"])
        if name == "theporndb":
            cfg.api_token = "FAKE-SITE-TOKEN-6a7b8c"
            extra.append(cfg.api_token)
    hot.scraping.site_config["javbus"].proxy = f"http://u:{values['site.proxy_password']}@127.0.0.1:2"
    hot.logging.debug_capture = debug_capture
    return hot, [*values.values(), *extra]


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
        assert (root / "config.hot.json").is_file()  # 确实走了真实的 begin
        assert not list(root.rglob(".secrets*"))
        export = tmp_path / f"export-{task.id}.zip"
        export.write_bytes(build_record_zip(log_dir, task.id))
        exports.append(export)

    # 启动器会把整个 logs 挪进 archive/<时间>/: 用复制模拟归档, 归档后同样不得有密钥
    shutil.copytree(log_dir, tmp_path / "archive" / "20260101-000000")
    assert _scan_tree(log_dir, secrets) == []
    assert _scan_tree(tmp_path / "archive", secrets) == []
    for export in exports:
        with zipfile.ZipFile(export) as zf:
            for name in zf.namelist():
                blob = zf.read(name)
                assert not any(s.encode() in blob for s in secrets), name
    # config.hot.json 脱敏而非丢弃: 结构仍在
    cfg = json.loads((task_dir_for(log_dir, t1.id or 0) / "config.hot.json").read_text(encoding="utf-8"))
    assert cfg["llm"]["api_key"] == "***"


def test_fake_config_covers_every_secret_field():
    """假配置填满了 HotSettings 里所有名字像密钥的字段: 新增密钥字段没被填进来会让这里失败."""
    from amane.observability.redact import _is_secret_key

    hot, secrets = _fake_hot(debug_capture=False)

    def walk(value: object, path: str, key: str | None) -> list[tuple[str, str]]:
        if isinstance(value, dict):
            return [x for k, v in value.items() for x in walk(v, f"{path}.{k}", str(k))]
        if isinstance(value, list):
            return [x for v in value for x in walk(v, path, key)]
        if key is not None and _is_secret_key(key) and isinstance(value, str) and value:
            return [(path, value)]
        return []

    leaves = walk(hot.model_dump(mode="json"), "", None)
    assert leaves
    uncovered = [path for path, value in leaves if not any(s in value for s in secrets)]
    assert uncovered == []

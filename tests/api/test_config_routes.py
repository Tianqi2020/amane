"""配置 API 端点的集成测试"""

import asyncio
from typing import TYPE_CHECKING

import pytest

from amane.config import HotSettings
from amane.config.secrets import redact_secrets
from tests.api.conftest import hot_for_tests
from tests.helpers import wait_until

if TYPE_CHECKING:
    from httpx2 import AsyncClient


class TestConfigHttp:
    @pytest.mark.asyncio(loop_scope="function")
    async def test_get_patch_schema(self, client: AsyncClient):
        resp = await client.get("config")
        assert resp.status_code == 200
        assert resp.json() == redact_secrets(HotSettings, hot_for_tests().model_dump(mode="json"))
        data = resp.json()
        assert isinstance(data["scraping"]["download_resources"], list)
        assert isinstance(data["worker"]["concurrency"], int)
        assert isinstance(data["worker"]["poll_interval"], float)

        schema = await client.get("config/schema")
        assert schema.status_code == 200
        assert schema.json()["type"] == "object"
        assert "properties" in schema.json()

        empty = await client.patch("config", json={})
        assert empty.status_code == 200
        assert empty.json() == redact_secrets(HotSettings, hot_for_tests().model_dump(mode="json"))
        assert (await client.patch("config", json={"worker": {"concurrency": 999}})).status_code == 422

        patched = await client.patch(
            "config",
            json={
                "network": {"proxy": "http://new"},
                "worker": {"concurrency": 8},
                "scraping": {
                    "crop_poster": False,
                    "field_priority": {"actors": ["javdb", "theporndb"]},
                    "field_blacklist": {"title": ["javbus"]},
                },
            },
        )
        assert patched.status_code == 200
        body = patched.json()
        assert body["worker"]["concurrency"] == 8
        assert body["scraping"]["crop_poster"] is False
        assert body["scraping"]["field_priority"]["actors"] == ["javdb", "theporndb"]
        assert body["scraping"]["field_blacklist"]["title"] == ["javbus"]

        await client.patch("config", json={"network": {"proxy": "socks5://test"}})
        got = await client.get("config")
        assert got.json()["network"]["proxy"] == "socks5://test"
        assert got.json()["worker"]["concurrency"] == 8

    @pytest.mark.asyncio(loop_scope="function")
    async def test_feature_tag_name_normalized(self, client: AsyncClient):
        """功能标签名去掉首尾空白; 空名不能表达「关闭」, 直接拒绝."""
        default = await client.get("config")
        assert default.json()["feature_tags"]["favorite"] == "收藏"

        patched = await client.patch("config", json={"feature_tags": {"favorite": "  红心 "}})
        assert patched.status_code == 200
        assert patched.json()["feature_tags"]["favorite"] == "红心"

        for bad in ("", "   ", "\t"):
            assert (await client.patch("config", json={"feature_tags": {"favorite": bad}})).status_code == 422

    @pytest.mark.asyncio(loop_scope="function")
    async def test_library_defaults_roundtrip(self, client: AsyncClient):
        """新建媒体库默认模板: 初始全 None, PATCH 后可读回, 传 null 还原单项, 类型错误 422."""
        default = (await client.get("config")).json()["library_defaults"]
        assert default["video_template"] is None
        assert all(v is None for v in default.values())

        patched = await client.patch(
            "config", json={"library_defaults": {"video_template": "{number}/{number}.{ext}", "nfo_template": "a.nfo"}}
        )
        assert patched.status_code == 200
        got = (await client.get("config")).json()["library_defaults"]
        assert got["video_template"] == "{number}/{number}.{ext}"
        assert got["nfo_template"] == "a.nfo"

        await client.patch("config", json={"library_defaults": {"nfo_template": None}})
        got = (await client.get("config")).json()["library_defaults"]
        assert got["nfo_template"] is None
        assert got["video_template"] == "{number}/{number}.{ext}"

        assert (await client.patch("config", json={"library_defaults": {"video_template": 1}})).status_code == 422


class TestConfigRebuild:
    """PUT /config 触发 runtime rebuild + event broadcast"""

    @pytest.mark.asyncio(loop_scope="function")
    async def test_update_triggers_worker_rebuild(self, client: AsyncClient, app):
        old_concurrency = app.state.runtime.worker._concurrency

        resp = await client.patch("config", json={"worker": {"concurrency": 3}})
        assert resp.status_code == 200
        assert resp.json()["worker"]["concurrency"] == 3

        new_concurrency = app.state.runtime.worker._concurrency
        assert new_concurrency == 3
        assert new_concurrency != old_concurrency

    @pytest.mark.asyncio(loop_scope="function")
    async def test_update_preserves_worker_functionality(self, client: AsyncClient, safe_path):
        scan_dir = safe_path / "after-rebuild"
        scan_dir.mkdir()

        await client.patch("config", json={"worker": {"concurrency": 5}})

        lib = (await client.post("libraries", json={"path": str(scan_dir)})).json()
        resp = await client.post("tasks", json={"type": "refresh", "library_id": lib["id"]})
        task_id = resp.json()["id"]

        async def finished() -> bool:
            return (await client.get(f"tasks/{task_id}")).json()["status"] in ("done", "failed")

        await wait_until(finished, interval=0.05)

        final = await client.get(f"tasks/{task_id}")
        assert final.json()["status"] == "done"

    @pytest.mark.asyncio(loop_scope="function")
    async def test_r18_dsn_change_rebuilds_read_engine(self, client: AsyncClient, app):
        runtime = app.state.runtime
        assert runtime.r18_db is None

        resp = await client.patch(
            "config", json={"r18": {"dsn": "postgresql://u:p@127.0.0.1:5432/postgres", "db_name": "r18dev"}}
        )
        assert resp.status_code == 200

        assert runtime.r18_db is not None
        assert runtime.r18_handle is not None
        assert runtime.r18_handle.engine is runtime.r18_db
        crawler = await runtime.factory.get("r18dev")
        assert crawler is not None
        assert crawler._db is runtime.r18_db

    @pytest.mark.asyncio(loop_scope="function")
    async def test_browser_change_rebuilds_pool_and_unrelated_change_keeps_it(self, client: AsyncClient, app):
        runtime = app.state.runtime
        pool = runtime.browser
        assert pool is not None

        resp = await client.patch("config", json={"network": {"browser": {"backend": "solver"}}})
        assert resp.status_code == 200

        rebuilt = runtime.browser
        assert rebuilt is not None
        assert rebuilt is not pool

        # 旧池随使用它的退役 worker 排空后关闭
        await asyncio.gather(*list(runtime._retire_tasks), return_exceptions=True)
        assert pool._closed is True

        resp = await client.patch("config", json={"worker": {"concurrency": 4}})
        assert resp.status_code == 200
        assert runtime.browser is rebuilt
        assert rebuilt._closed is False


class TestConfigValidationRoutes:
    """PATCH 校验失败不落盘; 重建失败时配置与文件一并回退."""

    @pytest.mark.asyncio(loop_scope="function")
    @pytest.mark.parametrize(
        "patch",
        [
            {"network": {"rate_limits": {"a.test": 0}}},
            {"network": {"rate_limits": {"a.test": -1}}},
            {"network": {"rate_limits": {"": 2}}},
            {"network": {"no_such": 1}},
            {"network": {"browser": {"no_such": 1}}},
            {"llm": {"field_prompts": {"actors": "x"}}},
            {"llm": {"translate_fields": ["title", "series"]}},
            {"watcher": {"media_extensions": ["a/b"]}},
        ],
    )
    async def test_invalid_patch_is_422_and_changes_nothing(self, client: AsyncClient, app, patch: dict):
        path = app.state.runtime.config.cold.config_path
        file_before = path.read_bytes()
        hot_before = (await client.get("config")).json()

        resp = await client.patch("config", json=patch)

        assert resp.status_code == 422
        assert resp.json()["detail"]
        assert path.read_bytes() == file_before
        assert (await client.get("config")).json() == hot_before

    @pytest.mark.asyncio(loop_scope="function")
    async def test_normalized_values_are_returned(self, client: AsyncClient):
        resp = await client.patch(
            "config",
            json={
                "network": {"rate_limits": {"HTTPS://Img.Example.COM:8443/x": 1.5}},
                "watcher": {"media_extensions": ["mp4", "MP4", " .Mkv "]},
            },
        )
        assert resp.status_code == 200
        body = resp.json()
        assert body["network"]["rate_limits"] == {"img.example.com": 1.5}
        assert body["watcher"]["media_extensions"] == [".mp4", ".mkv"]

    @pytest.mark.asyncio(loop_scope="function")
    async def test_rebuild_failure_rolls_back_file_and_memory(self, client: AsyncClient, app, monkeypatch):
        runtime = app.state.runtime
        path = runtime.config.cold.config_path
        file_before = path.read_bytes()
        hot_before = (await client.get("config")).json()

        real = runtime.apply_rebuild
        calls: list[bool] = []

        async def failing(*, skip_if_unchanged: bool = False) -> bool:
            calls.append(skip_if_unchanged)
            if len(calls) == 1:
                raise RuntimeError("boom")
            return await real(skip_if_unchanged=skip_if_unchanged)

        monkeypatch.setattr(runtime, "apply_rebuild", failing)
        resp = await client.patch("config", json={"worker": {"concurrency": 5}})

        assert resp.status_code == 422
        assert "boom" in resp.json()["detail"]
        assert path.read_bytes() == file_before
        assert (await client.get("config")).json() == hot_before
        assert calls == [True, False]


@pytest.mark.asyncio(loop_scope="function")
async def test_logging_level_change_applies_to_logger_immediately(client: AsyncClient) -> None:
    """logging.level: 经 PATCH 修改后 amane 日志器的级别立即随之改变 (不依赖重建)."""
    import logging

    logger = logging.getLogger("amane")
    original = logger.level
    levels: dict[str, int] = {}
    try:
        for name in ("INFO", "DEBUG"):
            resp = await client.patch("config", json={"logging": {"level": name}})
            assert resp.status_code == 200
            levels[name] = logger.level
    finally:
        logger.setLevel(original)
    assert levels == {"INFO": logging.INFO, "DEBUG": logging.DEBUG}


class TestRestartPending:
    """(fork) 重启生效的设置改了要能查到, 改回去就消失."""

    @pytest.mark.asyncio(loop_scope="function")
    async def test_restart_pending_tracks_restart_fields(self, client: AsyncClient):
        first = (await client.get("config/restart-pending")).json()
        assert first["fields"] == []
        assert isinstance(first["can_restart"], bool)

        await client.patch("config", json={"worker": {"concurrency": 2}})
        assert (await client.get("config/restart-pending")).json()["fields"] == []

        current = (await client.get("config")).json()["watcher"]["debounce_seconds"]
        await client.patch("config", json={"watcher": {"debounce_seconds": current + 1}})
        assert (await client.get("config/restart-pending")).json()["fields"] == ["watcher.debounce_seconds"]

        await client.patch("config", json={"watcher": {"debounce_seconds": current}})
        assert (await client.get("config/restart-pending")).json()["fields"] == []

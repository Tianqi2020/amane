"""外部智能体接口: 工具目录与派发.

工具定义复用助理工具层, 这里验证对外契约: 名字、Schema、错误映射与无会话的交付语义.
"""

import os
import re
from pathlib import Path
from typing import TYPE_CHECKING

import pytest
import pytest_asyncio
import tomli_w
from httpx2 import ASGITransport, AsyncClient

from amane.agent import external_guard
from amane.api.app import create_app
from amane.api.routes import API_PREFIX
from amane.db.models import SavedQueryEntity, TaskType
from amane.handlers.models import Cloud115ApplyPayload
from amane.semantic import SemanticHit
from tests.api.conftest import hot_for_tests
from tests.helpers import write_text
from tests.schema_template import copy_schema

if TYPE_CHECKING:
    from collections.abc import AsyncGenerator

    from fastapi import FastAPI

TOKEN = "secret-token"


def _make_token_app(tmp_path: Path) -> FastAPI:
    """开启 token 的应用: 用于验证「只有引导端点公开」."""
    data_dir = tmp_path / "data"
    for path in (data_dir, tmp_path / "files", tmp_path / "logs"):
        path.mkdir(parents=True, exist_ok=True)
    copy_schema(data_dir / "amane.db")
    write_text(data_dir / "config.toml", tomli_w.dumps(hot_for_tests().model_dump(mode="json", exclude_none=True)))

    os.environ["AMANE_DATA_DIR"] = str(data_dir)
    os.environ["AMANE_SAFE_DIRS"] = str(tmp_path / "files")
    os.environ["AMANE_LOG_DIR"] = str(tmp_path / "logs")
    os.environ["AMANE_TOKEN"] = TOKEN
    return create_app()


@pytest_asyncio.fixture
async def token_app(tmp_path: Path) -> AsyncGenerator[tuple[FastAPI, Path]]:
    """开启 token 的应用; 调用方自建客户端以分别访问带 / 不带 /api 前缀的路径."""
    app = _make_token_app(tmp_path)
    ctx = app.router.lifespan_context(app)
    await ctx.__aenter__()
    yield app, tmp_path / "data"
    await ctx.__aexit__(None, None, None)


@pytest.mark.asyncio
async def test_catalog_lists_every_tool(client: AsyncClient) -> None:
    resp = await client.get("tools")
    assert resp.status_code == 200
    body = resp.json()

    names = [tool["name"] for tool in body["tools"]]
    assert names == sorted(names), "目录按名字排序, 便于逐字比对"
    assert len(names) == len(set(names)), "派发按名字寻址, 名字不允许重复"

    assert {"sql_explore", "sql_deliver", "inspect_result"} <= set(names)
    assert {"update_metadata", "delete_metadata", "submit_task", "create_library"} <= set(names)
    # 新增能力必须出现在目录里, 否则调用方无从发现.
    assert {"create_comment", "ensure_user_tags", "set_metadata_locks", "delete_saved_queries"} <= set(names)

    by_name = {tool["name"]: tool for tool in body["tools"]}
    for tool in body["tools"]:
        assert tool["group"], f"{tool['name']} 缺少工具组"
        assert tool["summary"], f"{tool['name']} 缺少一行描述"

    # 无参工具的签名为空, 是「不需要入参」的表达, 不是缺字段.
    assert by_name["delete_metadata"]["signature"] == "metadata_id: int"
    assert by_name["list_feeds"]["signature"] == ""

    assert "schema_doc" not in body, "库结构体积大且只在写 SQL 时需要, 单独取"
    assert "returns" not in body["tools"][0], "返回结构不对外"


@pytest.mark.asyncio
async def test_catalog_omits_params(client: AsyncClient) -> None:
    """索引只给签名: 完整 Schema 一个工具约 160 tokens, 索引里一个约 30."""
    body = (await client.get("tools")).json()
    assert all("params" not in tool for tool in body["tools"])


@pytest.mark.asyncio
async def test_tool_detail_gives_full_params(client: AsyncClient) -> None:
    resp = await client.get("tools/update_metadata")
    assert resp.status_code == 200
    body = resp.json()
    assert body["name"] == "update_metadata"
    assert body["params"]["type"] == "object"
    assert "metadata_id" in body["params"]["properties"]
    assert body["description"]
    assert "returns" not in body


@pytest.mark.asyncio
async def test_tool_detail_unknown_is_404(client: AsyncClient) -> None:
    resp = await client.get("tools/no_such_tool")
    assert resp.status_code == 404
    assert "no_such_tool" in resp.json()["detail"]


@pytest.mark.asyncio
async def test_schema_doc_is_separate(client: AsyncClient) -> None:
    resp = await client.get("db-schema")
    assert resp.status_code == 200
    assert resp.json()["schema_doc"].startswith("Read-only SQLite schema")


@pytest.mark.asyncio
async def test_catalog_reports_runtime_paths(client: AsyncClient, app: FastAPI) -> None:
    """路径供智能体自行读日志与配置, 必须与运行中的实例一致."""
    resp = await client.get("tools")
    paths = resp.json()["paths"]

    cold = app.state.runtime.config.cold
    assert paths["data_dir"] == str(cold.data_dir.resolve())
    assert paths["db_path"] == str(cold.db_path.resolve())
    assert paths["log_dir"] == str(cold.log_dir.resolve())
    # 只列决定这些路径的环境变量; AMANE_TOKEN 是鉴权用的, 与路径无关.
    assert "AMANE_TOKEN" not in paths["env"]


@pytest.mark.asyncio
async def test_semantic_search_tool_restricts_candidates(client: AsyncClient, app: FastAPI) -> None:
    """预设与 SQL 都先变成 id 集合再交给检索; 工具本身不做词拆分或二次筛选."""
    service = app.state.runtime.agent_service
    assert service is not None
    repo = app.state.runtime.repo
    first = await repo.upsert_metadata(number="TOOL-001")
    second = await repo.upsert_metadata(number="TOOL-002")
    assert first.id is not None and second.id is not None
    saved = await repo.create_saved_query(
        name="only second",
        sql="SELECT id FROM metadata WHERE number = 'TOOL-002'",
        entity=SavedQueryEntity.METADATA,
    )
    captured: dict[str, object] = {}

    async def fake_search(query: str, limit: int, kind: object, allowed_ids: list[int] | None) -> list[SemanticHit]:
        captured.update(query=query, limit=limit, kind=kind, allowed_ids=allowed_ids)
        return []

    service.bridge.semantic_search = fake_search

    response = await client.post("tools/semantic_search", json={"args": {"query": "红色", "saved_query_id": saved.id}})
    assert response.status_code == 200
    assert captured["allowed_ids"] == [second.id]

    response = await client.post(
        "tools/semantic_search",
        json={"args": {"query": "红色", "sql": "SELECT id FROM metadata WHERE number = 'TOOL-001'"}},
    )
    assert response.status_code == 200
    assert captured["allowed_ids"] == [first.id]

    both = await client.post(
        "tools/semantic_search",
        json={"args": {"query": "红色", "saved_query_id": saved.id, "sql": "SELECT 1"}},
    )
    assert "只能传一个" in both.json()["error"]


@pytest.mark.asyncio
async def test_registry_is_built_once(client: AsyncClient, app: FastAPI) -> None:
    """工具目录由工具组装配而成, 单次约十几毫秒. 每次请求重建会让每个调用白付这笔开销."""
    service = app.state.runtime.agent_service
    assert service is not None
    registry = service.tool_registry

    await client.get("tools")
    await client.post("tools/sql_explore", json={"args": {"sql": "SELECT 1"}})

    assert service.tool_registry is registry, "派发与目录必须复用同一份注册表"


@pytest.mark.asyncio
async def test_unknown_tool_is_404(client: AsyncClient) -> None:
    resp = await client.post("tools/no_such_tool", json={"args": {}})
    assert resp.status_code == 404
    assert "no_such_tool" in resp.json()["detail"]


@pytest.mark.asyncio
async def test_invalid_args_are_422(client: AsyncClient) -> None:
    """缺必填字段时回字段路径, 客户端不必猜."""
    resp = await client.post("tools/update_metadata", json={"args": {"patch": {}}})
    assert resp.status_code == 422
    assert "metadata_id" in resp.json()["detail"]


@pytest.mark.asyncio
async def test_tool_error_stays_200(client: AsyncClient) -> None:
    """工具自身的 error 是结果而非传输失败, 与助理看到的形态一致."""
    resp = await client.post("tools/sql_explore", json={"args": {"sql": "SELECT nope FROM metadata"}})
    assert resp.status_code == 200
    assert "error" in resp.json()


@pytest.mark.asyncio
async def test_read_tool_returns_rows(client: AsyncClient) -> None:
    resp = await client.post("tools/sql_explore", json={"args": {"sql": "SELECT COUNT(*) AS n FROM metadata"}})
    assert resp.status_code == 200
    body = resp.json()
    assert body["columns"] == ["n"]
    assert body["row_count"] == 1


@pytest.mark.asyncio
async def test_destructive_tool_needs_confirm(client: AsyncClient, app: FastAPI) -> None:
    """外部通道没有审批弹窗: 删除类调用不带 confirm 就拒绝, 什么也不动."""
    repo = app.state.runtime.repo
    film = await repo.upsert_metadata(number="TOOL-101")
    assert film.id is not None

    for args in ({"metadata_id": film.id}, {"metadata_id": film.id, "confirm": "yes"}):
        refused = await client.post("tools/delete_metadata", json={"args": args})
        assert refused.status_code == 409
        assert "confirm" in refused.json()["detail"]
        assert await repo.get_metadata(film.id) is not None

    done = await client.post("tools/delete_metadata", json={"args": {"metadata_id": film.id, "confirm": True}})
    assert done.status_code == 200
    assert await repo.get_metadata(film.id) is None


@pytest.mark.parametrize(
    ("tool", "args"),
    [
        ("submit_task", {"submission": {"type": "cleanup"}}),
        ("submit_task", {"submission": {"type": "refresh", "library_id": 1, "scan": ["remove"]}}),
        ("enqueue_library_refresh", {"library_id": 1, "scan_remove": True}),
        ("batch_feed_items", {"feed_id": 1, "request": {"action": "delete", "ids": [1]}}),
    ],
)
@pytest.mark.asyncio
async def test_file_changing_calls_need_confirm(client: AsyncClient, tool: str, args: dict[str, object]) -> None:
    resp = await client.post(f"tools/{tool}", json={"args": args})
    assert resp.status_code == 409


@pytest.mark.asyncio
async def test_ordinary_calls_need_no_confirm(client: AsyncClient) -> None:
    """只读与普通写入照旧; 多带一个 confirm 也不算入参错误."""
    resp = await client.post("tools/sql_explore", json={"args": {"sql": "SELECT 1", "confirm": True}})
    assert resp.status_code == 200
    assert "error" not in resp.json()


@pytest.mark.asyncio
async def test_retrying_a_cloud115_apply_needs_confirm(client: AsyncClient, app: FastAPI, stop_worker: None) -> None:
    """(fork) 重跑 115 整理或撤销会动 115 上的文件: 不带 confirm 不建任务."""
    repo = app.state.runtime.repo
    task = await repo.create_task(TaskType.CLOUD115_APPLY, Cloud115ApplyPayload(undo_batch=3))
    assert task.id is not None
    await repo.fail_queued_tasks(error="x", task_ids=[task.id])

    refused = await client.post("tools/retry_task", json={"args": {"task_id": task.id}})
    assert refused.status_code == 409 and "confirm" in refused.json()["detail"]
    assert len(await repo.find_tasks(task_types=[TaskType.CLOUD115_APPLY])) == 1

    done = await client.post("tools/retry_task", json={"args": {"task_id": task.id, "confirm": True}})
    assert done.status_code == 200
    assert len(await repo.find_tasks(task_types=[TaskType.CLOUD115_APPLY])) == 2


def test_every_gated_tool_needs_confirm() -> None:
    """内置助理要审批的写操作, 外部通道都要列进确认名单; 新增一个而漏登记时这里会红."""
    gated: set[str] = set()
    for source in Path(external_guard.__file__).parent.glob("*.py"):
        gated.update(re.findall(r'tool="(\w+)",', source.read_text(encoding="utf-8")))
    gated -= {"sql_explore", "sql_deliver", "semantic_search"}  # 慢查询闸门, 只读
    gated -= {"batch_feed_items"}  # 只有 delete 动作要确认, 上面单独测
    # 按请求内容另判: 重试 / 提交看任务类型 (needs_confirm), 建库与改整理设置在外部通道要带用户同意原话
    gated -= {"submit_task", "retry_task", "create_library", "update_library"}
    # (fork) 看定时任务的类型、看设置 facet_dedup.sync_nfo (needs_confirm)
    gated -= {"create_schedule", "update_schedule", "trigger_schedule", "enqueue_actor_scrape"}
    assert gated, "匹配写法变了"
    assert gated <= external_guard.ALWAYS_CONFIRM


@pytest.mark.asyncio
async def test_deliver_is_persisted_and_session_free(client: AsyncClient) -> None:
    """无会话交付的预设直接进入预设列表, 不随会话清理."""
    resp = await client.post(
        "tools/sql_deliver",
        json={"args": {"sql": "SELECT id FROM metadata", "entity": "metadata", "name": "外部交付"}},
    )
    assert resp.status_code == 200
    saved_query_id = resp.json()["saved_query_id"]

    presets = await client.get("saved-queries", params={"persisted_only": True})
    listed = {item["id"]: item for item in presets.json()["items"]}
    assert saved_query_id in listed
    assert listed[saved_query_id]["session_id"] is None


@pytest.mark.asyncio
async def test_explore_view_is_not_persisted(client: AsyncClient) -> None:
    """探查视图只按 id 取行, 不进预设列表."""
    resp = await client.post(
        "tools/sql_explore",
        json={"args": {"sql": "SELECT id FROM metadata", "create_view": True}},
    )
    assert resp.status_code == 200
    view_id = resp.json()["saved_query_id"]
    assert view_id is not None

    presets = await client.get("saved-queries", params={"persisted_only": True})
    assert view_id not in {item["id"] for item in presets.json()["items"]}

    rows = await client.post("tools/inspect_result", json={"args": {"saved_query_id": view_id}})
    assert rows.status_code == 200
    assert rows.json()["columns"] == ["id"]


@pytest.mark.asyncio
async def test_guide_is_public_and_constant(token_app: tuple[FastAPI, Path]) -> None:
    """引导端点免鉴权, 且响应是常量: 两次请求逐字相同, 不含任何实例数据."""
    app, data_dir = token_app
    async with AsyncClient(transport=ASGITransport(app=app), base_url="http://test") as client:
        first = await client.get("/api/agent-guide")
        second = await client.get("/api/agent-guide")

    assert first.status_code == 200, "引导端点必须免鉴权"
    assert first.text == second.text
    assert TOKEN not in first.text
    assert str(data_dir) not in first.text, "公开端点不得泄露实例路径"
    assert "amane skill install" in first.text
    # (fork, Q350) 只提示自己打包, 不给上游的下载地址.
    assert "这是改过的版本, 请合并上游后自己打包" in first.text
    assert "releases/latest/download" not in first.text
    assert "https://github.com/sqzw-x/amane" not in first.text
    assert "SHA256SUMS" not in first.text


@pytest.mark.asyncio
async def test_tools_require_token(token_app: tuple[FastAPI, Path]) -> None:
    """派发端点仍需 token: 免鉴权只有 health 与引导两条, 均在豁免表里显式登记."""
    app, _ = token_app
    async with AsyncClient(transport=ASGITransport(app=app), base_url=f"http://test{API_PREFIX}/") as client:
        assert (await client.get("tools")).status_code == 401
        assert (await client.post("tools/sql_explore", json={"args": {"sql": "SELECT 1"}})).status_code == 401


@pytest.mark.asyncio
async def test_api_docs_require_token(token_app: tuple[FastAPI, Path]) -> None:
    """文档与 schema 暴露全部接口结构, 因此和普通 API 一样要 token."""
    app, _ = token_app
    async with AsyncClient(transport=ASGITransport(app=app), base_url="http://test") as client:
        assert (await client.get("/api/docs")).status_code == 401
        assert (await client.get("/api/docs/openapi.json")).status_code == 401


@pytest.mark.asyncio
async def test_api_docs_work_with_bearer(token_app: tuple[FastAPI, Path]) -> None:
    """带上 token 后可正常打开: 能力保留, 只是不再对匿名开放."""
    app, _ = token_app
    auth = {"Authorization": f"Bearer {TOKEN}"}
    async with AsyncClient(transport=ASGITransport(app=app), base_url="http://test") as client:
        page = await client.get("/api/docs", headers=auth)
        schema = await client.get("/api/docs/openapi.json", headers=auth)

    assert page.status_code == 200
    assert "swagger" in page.text.lower()
    assert schema.status_code == 200
    assert schema.json()["info"]["title"] == "Amane API"


@pytest.mark.parametrize("path", ["/docs", "/redoc", "/openapi.json"])
@pytest.mark.asyncio
async def test_legacy_doc_paths_are_gone(token_app: tuple[FastAPI, Path], path: str) -> None:
    """根级文档路径不再提供; 即便带 token 也是 404, 避免留着一条无人维护的公开入口."""
    app, _ = token_app
    async with AsyncClient(transport=ASGITransport(app=app), base_url="http://test") as client:
        resp = await client.get(path, headers={"Authorization": f"Bearer {TOKEN}"})
    assert resp.status_code == 404

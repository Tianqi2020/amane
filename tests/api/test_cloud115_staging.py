"""115 打包暂存里没人认领的包 (Q511): 能列出, 用户确认后删进 115 回收站. 不连真实的 115."""

from __future__ import annotations

from datetime import UTC, datetime
from typing import TYPE_CHECKING

import pytest

from amane.api.routes import cloud115 as routes
from amane.cloud115.api import Cloud115LoginApp, Session
from amane.cloud115.session_store import save_session
from amane.db.cloud115_models import Cloud115Job, Cloud115JobKind, Cloud115JobStatus, Cloud115OpKind

from ..cloud115.fake import FakeCloud115

if TYPE_CHECKING:
    from fastapi import FastAPI
    from httpx2 import AsyncClient

    from amane.db.repository import Repository

pytestmark = pytest.mark.asyncio(loop_scope="function")


async def _setup(
    app: FastAPI, client: AsyncClient, repo: Repository, monkeypatch: pytest.MonkeyPatch
) -> tuple[FakeCloud115, dict[str, str]]:
    session = Session(
        cookies={"UID": "1"}, user_id="1", user_name="t", app=Cloud115LoginApp.TV, logged_in_at=datetime.now(UTC)
    )
    save_session(app.state.runtime.config.cold.data_dir, session)
    fake = FakeCloud115()
    monkeypatch.setattr(routes, "build_web_api", lambda *_, **__: fake)
    root = app.state.runtime.config.hot.cloud115.archive_root.strip("/")
    staging = f"/{root}/打包暂存"

    async def job(status: Cloud115JobStatus) -> int:
        row = await repo.cloud115_add_job(
            Cloud115Job(kind=Cloud115JobKind.UPLOAD, status=status, number="AAA-001", match_key="AAA001")
        )
        assert row.id is not None
        return row.id

    done, waiting = await job(Cloud115JobStatus.CANCELED), await job(Cloud115JobStatus.PENDING)
    names = {
        "canceled": f"片 ~j{done}.rar",
        "no_record": "片 ~r999.rar",
        "claimed": f"片 ~j{waiting}.rar",
        "unmarked": "别人放的.rar",
    }
    ids = {key: fake.add(f"{staging}/{name}", size=5, sha1="A" * 40) for key, name in names.items()}
    return fake, ids


async def test_orphan_packs_are_listed_and_removed_after_confirmation(
    app: FastAPI, client: AsyncClient, repo: Repository, monkeypatch: pytest.MonkeyPatch
) -> None:
    fake, ids = await _setup(app, client, repo, monkeypatch)
    listed = await client.get("cloud115/staging/orphans")
    assert listed.status_code == 200, listed.text
    assert {item["id"] for item in listed.json()["items"]} == {ids["canceled"], ids["no_record"]}
    assert "delete" not in fake.calls  # 只列出, 不动

    asked = [ids["canceled"], ids["claimed"], ids["unmarked"]]
    removed = await client.post("cloud115/staging/orphans/delete", json={"ids": asked})
    assert removed.status_code == 200, removed.text
    assert removed.json() == {"deleted": [ids["canceled"]], "kept": [ids["claimed"], ids["unmarked"]]}
    assert ids["canceled"] not in fake.nodes and len(fake.recycle) == 1  # 进 115 回收站
    assert all(ids[key] in fake.nodes for key in ("claimed", "unmarked", "no_record"))

    batches = await repo.cloud115_batches()
    assert batches[1] == 0  # 不混进整理批次
    ops = await repo.cloud115_staging_ops()
    assert [(op.kind, op.file_id, op.status) for op in ops] == [(Cloud115OpKind.DELETE, ids["canceled"], "done")]
    assert ops[0].path_before is not None and ops[0].path_before.endswith(".rar")


async def test_no_staging_folder_lists_nothing(
    app: FastAPI, client: AsyncClient, repo: Repository, monkeypatch: pytest.MonkeyPatch
) -> None:
    fake, _ = await _setup(app, client, repo, monkeypatch)
    fake.nodes.clear()
    listed = await client.get("cloud115/staging/orphans")
    assert listed.status_code == 200, listed.text
    assert listed.json() == {"items": []}
    assert "mkdir" not in fake.calls

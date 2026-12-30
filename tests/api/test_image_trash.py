"""/libraries/{id}/image-trash: 旧图片回收站的列出与还原."""

from __future__ import annotations

import json
from datetime import datetime, timedelta
from pathlib import Path
from typing import TYPE_CHECKING

import pytest

from amane.library import BATCH_MANIFEST_NAME, TRASH_DIRNAME, trash_janitor

if TYPE_CHECKING:
    from fastapi import FastAPI
    from httpx2 import AsyncClient, Response


async def _library(client: AsyncClient, root: Path) -> int:
    root.mkdir(parents=True, exist_ok=True)
    created = await client.post("libraries", json={"path": str(root), "scan": False})
    assert created.status_code == 201
    return int(created.json()["id"])


def _batch(root: Path, name: str, **files: bytes) -> Path:
    batch_dir = root / TRASH_DIRNAME / name
    batch_dir.mkdir(parents=True)
    started = datetime(2026, 12, 7, 22, 30).astimezone().isoformat()
    (batch_dir / BATCH_MANIFEST_NAME).write_text(
        json.dumps({"kind": "organize", "started_at": started}), encoding="utf-8"
    )
    for rel, content in files.items():
        (batch_dir / rel).parent.mkdir(parents=True, exist_ok=True)
        (batch_dir / rel).write_bytes(content)
    return batch_dir


@pytest.mark.asyncio(loop_scope="function")
async def test_list_image_trash(client: AsyncClient, safe_path: Path) -> None:
    root = safe_path / "lib"
    library_id = await _library(client, root)
    _batch(root, "20261207-223000", **{"A/thumb.jpg": b"12"})
    (root / TRASH_DIRNAME / "legacy").mkdir()
    (root / TRASH_DIRNAME / "legacy" / "x.jpg").write_bytes(b"x")
    (root / "A").mkdir()
    (root / "A" / "thumb.jpg").write_bytes(b"cur")

    resp = await client.get(f"libraries/{library_id}/image-trash")

    assert resp.status_code == 200
    body = resp.json()
    assert body["truncated"] is False
    (batch,) = body["batches"]
    assert batch["name"] == "20261207-223000"
    assert batch["manifest"]["kind"] == "organize"
    assert batch["entries"] == [{"path": "A/thumb.jpg", "size": 2, "original_exists": True}]


@pytest.mark.asyncio(loop_scope="function")
@pytest.mark.parametrize("method", ["get", "post"])
async def test_image_trash_missing_library_or_root(client: AsyncClient, safe_path: Path, method: str) -> None:
    """库不存在或库根不在磁盘上都是 404, 与回收目录展开接口一致."""
    root = safe_path / "lib"
    library_id = await _library(client, root)
    body = {"items": [{"batch": "b", "path": "a.jpg"}]}

    async def call(lib: int) -> Response:
        url = f"libraries/{lib}/image-trash" + ("/restore" if method == "post" else "")
        return await (client.post(url, json=body) if method == "post" else client.get(url))

    assert (await call(library_id + 999)).status_code == 404
    root.rmdir()
    assert (await call(library_id)).status_code == 404


@pytest.mark.asyncio(loop_scope="function")
async def test_restore_image_trash(client: AsyncClient, safe_path: Path) -> None:
    """成功 / 缺失 / 非法路径逐条返回; 原位置已有文件挪进还原批次; 批次清空后目录删除."""
    root = safe_path / "lib"
    library_id = await _library(client, root)
    batch_dir = _batch(root, "b1", **{"A/thumb.jpg": b"old", "A/poster.jpg": b"oldp"})
    (root / "A").mkdir()
    (root / "A" / "thumb.jpg").write_bytes(b"current")

    resp = await client.post(
        f"libraries/{library_id}/image-trash/restore",
        json={
            "items": [
                {"batch": "b1", "path": "A/thumb.jpg"},
                {"batch": "b1", "path": "A/poster.jpg"},
                {"batch": "b1", "path": "A/gone.jpg"},
                {"batch": "b1", "path": "../escape.jpg"},
                {"batch": "b1", "path": "/abs.jpg"},
            ]
        },
    )

    assert resp.status_code == 200, resp.text
    body = resp.json()
    assert [r["outcome"] for r in body["results"]] == ["restored", "restored", "missing", "failed", "failed"]
    assert (body["restored"], body["missing"], body["failed"]) == (2, 1, 2)
    assert (root / "A" / "thumb.jpg").read_bytes() == b"old"
    assert (root / "A" / "poster.jpg").read_bytes() == b"oldp"
    assert not batch_dir.exists()
    (displaced,) = (root / TRASH_DIRNAME).glob("*/A/thumb.jpg")
    assert displaced.read_bytes() == b"current"
    assert not (safe_path / "escape.jpg").exists()

    listing = (await client.get(f"libraries/{library_id}/image-trash")).json()
    assert [b["manifest"]["kind"] for b in listing["batches"]] == ["restore"]


@pytest.mark.asyncio(loop_scope="function")
@pytest.mark.parametrize("items", [[], [{"batch": "b"}]])
async def test_restore_image_trash_rejects_bad_body(
    client: AsyncClient, safe_path: Path, items: list[dict[str, str]]
) -> None:
    library_id = await _library(client, safe_path / "lib")

    resp = await client.post(f"libraries/{library_id}/image-trash/restore", json={"items": items})

    assert resp.status_code == 422


@pytest.mark.asyncio(loop_scope="function")
async def test_restore_image_trash_conflicts_with_running_task(
    client: AsyncClient, app: FastAPI, safe_path: Path
) -> None:
    """同库整理 / 删除任务持锁时返回 409, 磁盘不动."""
    root = safe_path / "lib"
    library_id = await _library(client, root)
    _batch(root, "b1", **{"a.jpg": b"old"})
    lock = await app.state.runtime.library_locks.get(library_id)

    async with lock:
        resp = await client.post(
            f"libraries/{library_id}/image-trash/restore", json={"items": [{"batch": "b1", "path": "a.jpg"}]}
        )

    assert resp.status_code == 409
    assert not (root / "a.jpg").exists()
    assert (root / TRASH_DIRNAME / "b1" / "a.jpg").exists()


@pytest.mark.asyncio(loop_scope="function")
async def test_restore_image_trash_duplicate_original_path(client: AsyncClient, safe_path: Path) -> None:
    root = safe_path / "lib"
    library_id = await _library(client, root)
    _batch(root, "b1", **{"a.jpg": b"v1"})
    _batch(root, "b2", **{"a.jpg": b"v2"})

    resp = await client.post(
        f"libraries/{library_id}/image-trash/restore",
        json={"items": [{"batch": "b2", "path": "a.jpg"}, {"batch": "b1", "path": "a.jpg"}]},
    )

    body = resp.json()
    assert [r["outcome"] for r in body["results"]] == ["restored", "failed"]
    assert (body["restored"], body["failed"]) == (1, 1)
    assert (root / "a.jpg").read_bytes() == b"v2"


@pytest.mark.asyncio(loop_scope="function")
async def test_purge_image_trash(client: AsyncClient, safe_path: Path) -> None:
    """按批次名永久清理 (写清理记录); 不是批次的名字逐条失败, 不动磁盘."""
    root = safe_path / "lib"
    library_id = await _library(client, root)
    _batch(root, "b1", **{"A/thumb.jpg": b"old"})
    _batch(root, "b2", **{"A/poster.jpg": b"oldp"})
    (root / TRASH_DIRNAME / "legacy").mkdir()

    resp = await client.post(f"libraries/{library_id}/image-trash/purge", json={"batches": ["b1", "legacy", "../lib"]})

    assert resp.status_code == 200, resp.text
    body = resp.json()
    assert body["batches"] == 1
    assert len(body["failed"]) == 2
    assert not (root / TRASH_DIRNAME / "b1").exists()
    assert (root / TRASH_DIRNAME / "b2" / "A" / "poster.jpg").exists()
    assert (root / TRASH_DIRNAME / "legacy").is_dir()
    log = (root / TRASH_DIRNAME / ".amane-purge.jsonl").read_text(encoding="utf-8")
    assert '"path":"b1"' in log


@pytest.mark.asyncio(loop_scope="function")
async def test_summary_lists_batches_and_only_those_are_purged(client: AsyncClient, safe_path: Path) -> None:
    """(fork) 设置页「清空回收站」: 先报批次名与占用; 只清传回来的批次, 之后新进来的不动并报个数."""
    root = safe_path / "lib"
    library_id = await _library(client, root)
    empty = await client.get(f"libraries/{library_id}/image-trash/summary")
    assert empty.json() == {"batches": 0, "bytes": 0, "names": [], "listed_bytes": 0, "root_missing": False}
    # 旧的「全部清空」写法不再认: 什么批次都没指定
    assert (await client.post(f"libraries/{library_id}/image-trash/purge", json={"all": True})).status_code == 422

    _batch(root, "b1", **{"A/thumb.jpg": b"old"})
    _batch(root, "b2", **{"A/poster.jpg": b"oldp"})
    (root / TRASH_DIRNAME / "legacy").mkdir()
    summary = (await client.get(f"libraries/{library_id}/image-trash/summary")).json()
    assert summary["names"] == ["b1", "b2"] and summary["batches"] == 2 and summary["bytes"] >= 7
    assert summary["listed_bytes"] == summary["bytes"]  # 两批都在一次清得掉的范围里
    _batch(root, "b3", **{"A/later.jpg": b"new"})  # 确认框打开之后才进来的

    resp = await client.post(f"libraries/{library_id}/image-trash/purge", json={"batches": summary["names"]})

    assert resp.status_code == 200, resp.text
    assert resp.json() == {"batches": 2, "bytes": summary["bytes"], "failed": [], "kept": 1}
    assert not (root / TRASH_DIRNAME / "b1").exists() and not (root / TRASH_DIRNAME / "b2").exists()
    assert (root / TRASH_DIRNAME / "b3" / "A" / "later.jpg").exists()
    assert (root / TRASH_DIRNAME / "legacy").is_dir()


@pytest.mark.asyncio(loop_scope="function")
async def test_purge_image_trash_expired_uses_settings(client: AsyncClient, safe_path: Path) -> None:
    """expired=true 按「回收站」设置 (默认保留 30 天) 清理到期的删除批次, 其余类型的批次不动."""
    root = safe_path / "lib"
    library_id = await _library(client, root)
    old = (datetime.now().astimezone() - timedelta(days=45)).isoformat()
    for name, kind in (("del-old", "delete"), ("org-old", "organize")):
        batch_dir = root / TRASH_DIRNAME / name
        batch_dir.mkdir(parents=True)
        (batch_dir / BATCH_MANIFEST_NAME).write_text(json.dumps({"kind": kind, "started_at": old}), encoding="utf-8")
        (batch_dir / "x.jpg").write_bytes(b"1")

    resp = await client.post(f"libraries/{library_id}/image-trash/purge", json={"expired": True})

    assert resp.status_code == 200, resp.text
    assert resp.json()["batches"] == 1
    assert not (root / TRASH_DIRNAME / "del-old").exists()
    assert (root / TRASH_DIRNAME / "org-old" / "x.jpg").exists()


@pytest.mark.asyncio(loop_scope="function")
async def test_purge_image_trash_rejects_empty_request_and_missing_library(
    client: AsyncClient, safe_path: Path
) -> None:
    root = safe_path / "lib"
    library_id = await _library(client, root)

    assert (await client.post(f"libraries/{library_id}/image-trash/purge", json={})).status_code == 422
    missing = await client.post(f"libraries/{library_id + 99}/image-trash/purge", json={"expired": True})
    assert missing.status_code == 404


@pytest.mark.asyncio(loop_scope="function")
async def test_purge_image_trash_conflicts_with_running_library_task(
    client: AsyncClient, app: FastAPI, safe_path: Path
) -> None:
    root = safe_path / "lib"
    library_id = await _library(client, root)
    _batch(root, "b1", **{"A/thumb.jpg": b"old"})
    lock = await app.state.runtime.library_locks.get(library_id)

    async with lock:
        resp = await client.post(f"libraries/{library_id}/image-trash/purge", json={"batches": ["b1"]})

    assert resp.status_code == 409
    assert (root / TRASH_DIRNAME / "b1" / "A" / "thumb.jpg").exists()


@pytest.mark.asyncio(loop_scope="function")
async def test_summary_sizes_only_the_batches_one_purge_takes(
    client: AsyncClient, safe_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    root = safe_path / "lib"
    library_id = await _library(client, root)
    _batch(root, "b1", **{"A/thumb.jpg": b"old"})
    _batch(root, "b2", **{"A/poster.jpg": b"oldp"})
    monkeypatch.setattr(trash_janitor, "IMAGE_TRASH_LIST_LIMIT", 1)

    summary = (await client.get(f"libraries/{library_id}/image-trash/summary")).json()

    assert summary["names"] == ["b1", "b2"] and 0 < summary["listed_bytes"] < summary["bytes"]


@pytest.mark.asyncio(loop_scope="function")
async def test_summary_reports_missing_library_root(client: AsyncClient, safe_path: Path) -> None:
    """(fork) 片库目录打不开时摘要仍是 200 (设置页对每个库都取); 库不存在才 404."""
    root = safe_path / "lib"
    library_id = await _library(client, root)
    root.rmdir()

    resp = await client.get(f"libraries/{library_id}/image-trash/summary")

    assert resp.status_code == 200, resp.text
    assert resp.json() == {"batches": 0, "bytes": 0, "names": [], "listed_bytes": 0, "root_missing": True}
    assert (await client.get(f"libraries/{library_id + 99}/image-trash/summary")).status_code == 404
    assert (await client.get(f"libraries/{library_id}/image-trash")).status_code == 404

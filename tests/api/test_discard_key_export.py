"""(fork) 钥匙的退役、导出与导入. 导出解密用本机真实的 rar (没有就跳过); 主密钥与密码是测试假值."""

from __future__ import annotations

import base64
import json
import shutil
import subprocess
import sys
from pathlib import Path
from typing import TYPE_CHECKING

import pytest

from amane.db.discard import DiscardedArchive, DiscardedMember, DiscardRecord

if TYPE_CHECKING:
    from httpx2 import AsyncClient

    from amane.db.repository import Repository

MASTER = "FAKE-master-key-0123456789abcdef"
REAL_RAR = shutil.which("rar") or (
    "C:/Program Files/WinRAR/Rar.exe" if Path("C:/Program Files/WinRAR/Rar.exe").is_file() else None
)
needs_rar = pytest.mark.skipif(REAL_RAR is None, reason="本机没有 rar")


async def _two_keys(client: AsyncClient, repo: Repository, **extra: str) -> tuple[str, str]:
    """旧钥匙被一部片的视频包用着, 新钥匙在用. 返回 (旧, 新)."""
    patch = {"password": "FAKE-OLD", **extra}
    assert (await client.patch("config", json={"discard": patch})).status_code == 200
    old = (await client.get("discard/keys")).json()["items"][0]["id"]
    assert (await client.patch("config", json={"discard": {"password": "FAKE-NEW"}})).status_code == 200
    new = next(i["id"] for i in (await client.get("discard/keys")).json()["items"] if i["id"] != old)
    meta = await repo.upsert_metadata(number="GONE-9")
    assert meta.id is not None
    video = DiscardedMember(path="v", size=1)
    archive = DiscardedArchive(library_id=1, archive_path="nine.rar", video=video, password_id="p", key_id=old)
    await repo.apply_metadata_discard(meta.id, DiscardRecord(archives=[archive]), [])
    return old, new


@pytest.mark.asyncio(loop_scope="function")
async def test_key_can_be_deleted_only_after_its_packs_are_retired(client: AsyncClient, repo: Repository) -> None:
    old, _ = await _two_keys(client, repo)
    [pack] = (await client.get(f"discard/keys/{old}/packs")).json()["items"]
    assert (pack["number"], pack["kind"], pack["path"], pack["retired_at"]) == ("GONE-9", "video", "nine.rar", None)
    assert (await client.delete(f"discard/keys/{old}")).status_code == 409
    for body in ({"all": True, "confirm": 2}, {"pack_ids": [pack["id"] + 99], "confirm": 1}, {"confirm": 0}):
        assert (await client.post(f"discard/keys/{old}/retire", json=body)).status_code == 409, body

    retired = await client.post(f"discard/keys/{old}/retire", json={"pack_ids": [pack["id"]], "confirm": 1})

    assert retired.status_code == 200 and retired.json() == {"retired": 1}
    await repo.sync_discard_packs()  # 启动对账不把退役撤掉
    assert (await client.get(f"discard/keys/{old}/packs")).json()["items"][0]["retired_at"] is not None
    assert (await client.delete(f"discard/keys/{old}")).status_code == 204


@pytest.mark.parametrize("key", ["too-short", "x" * 128, "FAKE-master-key-with\nnewline-inside"])
@pytest.mark.asyncio(loop_scope="function")
async def test_unusable_master_key_is_rejected_without_echo(client: AsyncClient, key: str) -> None:
    response = await client.post("discard/keys/export", json={"master_key": key})

    assert response.status_code == 422 and key not in response.text


@needs_rar
@pytest.mark.asyncio(loop_scope="function")
async def test_export_opens_with_the_master_key_only_and_imports_back(
    client: AsyncClient, repo: Repository, tmp_path: Path, caplog: pytest.LogCaptureFixture
) -> None:
    assert REAL_RAR is not None
    caplog.set_level("DEBUG")
    old, new = await _two_keys(client, repo, rar_path=REAL_RAR)

    exported = await client.post("discard/keys/export", json={"master_key": MASTER})

    assert exported.status_code == 200, exported.text
    assert "amane-discard-keys-" in exported.headers["content-disposition"]
    archive = tmp_path / "export.rar"
    archive.write_bytes(exported.content)
    assert b"FAKE-OLD" not in exported.content
    out = tmp_path / "out"
    out.mkdir()
    flags = 0x08000000 if sys.platform == "win32" else 0
    wrong = subprocess.run(
        [REAL_RAR, "t", "-idq", "-pFAKE-wrong-master-key-000000", str(archive)],
        capture_output=True,
        creationflags=flags,
    )
    assert wrong.returncode != 0
    subprocess.run([REAL_RAR, "x", "-idq", f"-p{MASTER}", str(archive), f"{out}/"], check=True, creationflags=flags)
    keys = {k["id"]: k for k in json.loads((out / "keys.json").read_text(encoding="utf-8"))["keys"]}
    assert keys[old]["password"] == "FAKE-OLD" and "video" in keys[new]["current_for"]
    packs = json.loads((out / "packs.json").read_text(encoding="utf-8"))["packs"]
    assert [(p["number"], p["key_id"]) for p in packs] == [("GONE-9", old)]
    assert old in (out / "README.txt").read_text(encoding="utf-8")

    body = {"master_key": MASTER, "file_base64": base64.b64encode(exported.content).decode()}
    bad = await client.post("discard/keys/import", json={**body, "master_key": "FAKE-wrong-master-key-000000"})
    assert bad.status_code == 422, bad.text
    again = await client.post("discard/keys/import", json=body)
    assert again.json() == {"keys_added": 0, "packs_added": 0}

    # 这边没有旧钥匙和登记 (换了机器): 导入补回来
    assert (await client.post(f"discard/keys/{old}/retire", json={"all": True, "confirm": 1})).status_code == 200
    assert (await client.delete(f"discard/keys/{old}")).status_code == 204
    restored = await client.post("discard/keys/import", json=body)
    assert restored.json() == {"keys_added": 1, "packs_added": 0}
    assert old in {i["id"] for i in (await client.get("discard/keys")).json()["items"]}
    assert MASTER not in caplog.text and "FAKE-OLD" not in caplog.text


@pytest.mark.asyncio(loop_scope="function")
async def test_import_refuses_the_same_id_with_another_password(
    client: AsyncClient, repo: Repository, monkeypatch: pytest.MonkeyPatch
) -> None:
    old, _ = await _two_keys(client, repo)
    rows = [{"number": "X-1", "variant": "", "kind": "video", "path": "x.rar", "key_id": old}]
    keys = [{"id": "aaaaaaaa", "password": "FAKE-A", "added_at": ""}, {"id": old, "password": "FAKE-X", "added_at": ""}]
    monkeypatch.setattr("amane.api.routes.discard_keys.read_export", lambda *_: (keys, rows))
    body = {"master_key": MASTER, "file_base64": ""}

    response = await client.post("discard/keys/import", json=body)

    assert response.status_code == 409 and "FAKE" not in response.text
    assert "aaaaaaaa" not in {i["id"] for i in (await client.get("discard/keys")).json()["items"]}
    assert len(await repo.list_discard_packs()) == 1

    keys.pop()
    merged = await client.post("discard/keys/import", json=body)

    assert merged.json() == {"keys_added": 1, "packs_added": 1}, merged.text

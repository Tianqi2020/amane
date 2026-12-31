"""(fork) 钥匙的退役、导出与导入. 导出解密用本机真实的 rar (没有就跳过); 主密钥与密码是测试假值."""

from __future__ import annotations

import base64
import json
import shutil
import subprocess
import sys
from datetime import UTC, datetime
from pathlib import Path
from typing import TYPE_CHECKING
from urllib.parse import quote

import pytest
from sqlmodel import delete, select

from amane.db.cloud115_models import DiscardKeyExport
from amane.db.discard import DiscardedArchive, DiscardedMember, DiscardRecord, PackFile
from amane.db.models import DiscardPack
from tests.api.conftest import as_script

if TYPE_CHECKING:
    from fastapi import FastAPI
    from httpx2 import AsyncClient

    from amane.db.repository import Repository

MASTER = "FAKE-master-key-0123456789abcdef"
REAL_RAR = shutil.which("rar") or (
    "C:/Program Files/WinRAR/Rar.exe" if Path("C:/Program Files/WinRAR/Rar.exe").is_file() else None
)
needs_rar = pytest.mark.skipif(
    REAL_RAR is None, reason="没有 rar: CI 不装 rar (收费软件); 在装了 WinRAR 7.12+ 的本机跑"
)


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
    files = {"nine.rar": PackFile(7, "AB12")}
    await repo.apply_metadata_discard(meta.id, DiscardRecord(archives=[archive]), [], packs=files)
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
    [row] = await repo.list_discard_packs()
    assert row.id is not None
    remote = {"remote_id": "115-id", "remote_path": "/Amane/x/nine.rar"}
    uploaded_at = datetime(2026, 12, 22, 1, 2, 3, tzinfo=UTC)
    assert await repo.record_discard_pack_upload(
        row.id, written_at=row.written_at, uploaded_at=uploaded_at, sha1="ab12", size=1, **remote
    )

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
    assert [(p["number"], p["key_id"], p["size"], p["sha1"]) for p in packs] == [("GONE-9", old, 7, "AB12")]
    assert packs[0]["remote_id"] == "115-id" and packs[0]["uploaded_at"].startswith("2026-12-22T01:02:03")
    readme = (out / "README.txt").read_text(encoding="utf-8")
    assert old in readme and "/Amane/x/nine.rar" in readme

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
    before = [p.model_dump(exclude={"id", "retired_at"}) for p in await repo.list_discard_packs()]
    async with repo._write_session() as session:  # pyright: ignore[reportPrivateUsage]  # 登记表清空了 (换了机器)
        await session.exec(delete(DiscardPack))
        await session.commit()
    assert (await client.post("discard/keys/import", json=body)).json() == {"keys_added": 0, "packs_added": 1}
    assert [p.model_dump(exclude={"id", "retired_at"}) for p in await repo.list_discard_packs()] == before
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


@pytest.mark.parametrize(
    ("path", "body"),
    [
        ("import", {"master_key": MASTER}),  # 漏了文件
        ("import", {"master_key": MASTER, "file_base64": 5}),
        ("import", {"master_key": [MASTER], "file_base64": ""}),
        ("export", {"master_key": [MASTER]}),
        ("export", {"master_key": {"value": MASTER}}),
        ("export", [MASTER]),
        ("export", MASTER),
    ],
)
@pytest.mark.asyncio(loop_scope="function")
async def test_invalid_body_never_echoes_the_master_key(client: AsyncClient, path: str, body: object) -> None:
    response = await client.post(f"discard/keys/{path}", json=body)

    assert response.status_code == 422
    assert MASTER not in response.text
    errors = response.json()["detail"]
    assert errors and all(e["type"] and e["loc"][0] == "body" and "input" not in e for e in errors)


@pytest.mark.parametrize("path", ["export", "import"])
@pytest.mark.asyncio(loop_scope="function")
async def test_unparsable_body_never_echoes_the_master_key(client: AsyncClient, path: str) -> None:
    for headers in ({"content-type": "application/json"}, {"content-type": "text/plain"}):
        response = await client.post(f"discard/keys/{path}", content=f'{{"master_key": "{MASTER}"', headers=headers)

        assert response.status_code == 422 and MASTER not in response.text


@pytest.mark.parametrize(
    ("keys", "packs"),
    [
        (
            [
                {"id": "aaaaaaaa", "password": "FAKE-A", "added_at": ""},
                {"id": "aaaaaaaa", "password": "FAKE-B", "added_at": ""},
            ],
            [],
        ),
        ([{"id": "aaaaaaaa", "password": "FAKE-A", "added_at": ""}], ["FAKE-not-an-object"]),
        ([{"id": "aaaaaaaa", "password": "FAKE-A", "added_at": ""}], [None]),
        (["FAKE-not-an-object"], []),
    ],
    ids=["same-id-twice", "pack-is-text", "pack-is-null", "key-is-text"],
)
@pytest.mark.asyncio(loop_scope="function")
async def test_import_rejects_inconsistent_files_whole(
    client: AsyncClient, repo: Repository, monkeypatch: pytest.MonkeyPatch, keys: list[object], packs: list[object]
) -> None:
    monkeypatch.setattr("amane.api.routes.discard_keys.read_export", lambda *_: (keys, packs))

    response = await client.post("discard/keys/import", json={"master_key": MASTER, "file_base64": ""})

    assert response.status_code == 422, response.text
    assert "FAKE" not in response.text
    assert (await client.get("discard/keys")).json()["items"] == []
    assert await repo.list_discard_packs() == []


@pytest.mark.asyncio(loop_scope="function")
async def test_import_merges_into_the_keys_present_at_write_time(
    client: AsyncClient, app: FastAPI, repo: Repository, monkeypatch: pytest.MonkeyPatch
) -> None:
    """解文件的时候用户又改了密码: 新钥匙不能被等待之前的旧快照盖掉."""

    def slow_read(*_a: object) -> tuple[list[object], list[object]]:
        app.state.runtime.config.update({"discard": {"password": "FAKE-DURING"}})
        return [{"id": "aaaaaaaa", "password": "FAKE-A", "added_at": ""}], []

    monkeypatch.setattr("amane.api.routes.discard_keys.read_export", slow_read)

    response = await client.post("discard/keys/import", json={"master_key": MASTER, "file_base64": ""})

    assert response.status_code == 200, response.text
    assert {key.password for key in app.state.runtime.config.hot.discard.keys} == {"FAKE-DURING", "FAKE-A"}


@pytest.mark.asyncio(loop_scope="function")
async def test_delete_keeps_keys_added_while_it_was_checking(
    client: AsyncClient, app: FastAPI, monkeypatch: pytest.MonkeyPatch
) -> None:
    config = app.state.runtime.config
    config.update({"discard": {"password": "FAKE-1"}})
    config.update({"discard": {"password": "FAKE-2"}})
    unused = config.hot.discard.key_id_for("FAKE-1")

    async def slow_usage(*_a: object) -> dict[str, object]:
        config.update({"discard": {"password": "FAKE-3"}})
        return {}

    monkeypatch.setattr("amane.api.routes.discard_keys.pack_key_usage", slow_usage)

    assert (await client.delete(f"discard/keys/{unused}")).status_code == 204
    assert {key.password for key in config.hot.discard.keys} == {"FAKE-2", "FAKE-3"}


@pytest.mark.asyncio(loop_scope="function")
async def test_delete_refuses_a_key_that_became_current_while_it_was_checking(
    client: AsyncClient, app: FastAPI, monkeypatch: pytest.MonkeyPatch
) -> None:
    config = app.state.runtime.config
    config.update({"discard": {"password": "FAKE-1"}})
    config.update({"discard": {"password": "FAKE-2"}})
    unused = config.hot.discard.key_id_for("FAKE-1")

    async def slow_usage(*_a: object) -> dict[str, object]:
        config.update({"discard": {"password": "FAKE-1"}})
        return {}

    monkeypatch.setattr("amane.api.routes.discard_keys.pack_key_usage", slow_usage)

    assert (await client.delete(f"discard/keys/{unused}")).status_code == 409
    assert config.hot.discard.key_id_for("FAKE-1") == unused


@needs_rar
@pytest.mark.asyncio(loop_scope="function")
async def test_only_a_confirmed_or_approved_export_counts_as_exported(client: AsyncClient, repo: Repository) -> None:
    """界面导出可能在「另存为」时取消: 确认存好才记; 带同意原话的脚本导出当场记."""
    assert REAL_RAR is not None
    old, new = await _two_keys(client, repo, rar_path=REAL_RAR)

    async def recorded() -> set[str]:
        async with repo._session() as session:
            return {row.key_id for row in (await session.exec(select(DiscardKeyExport))).all()}

    shown = await client.post("discard/keys/export", json={"master_key": MASTER})
    assert shown.status_code == 200, shown.text
    ids = shown.headers["x-amane-key-ids"].split(",")
    assert {old, new} <= set(ids) and await recorded() == set()

    saved = await client.post("discard/keys/export/saved", json={"key_ids": [old, "no-such-key"]})
    assert saved.status_code == 204 and await recorded() == {old}

    as_script(client)
    approved = {"X-Amane-Operator": "backup-script", "X-Amane-Approval": quote("同意导出钥匙备份")}
    scripted = await client.post("discard/keys/export", json={"master_key": MASTER}, headers=approved)
    assert scripted.status_code == 200 and await recorded() == set(ids)

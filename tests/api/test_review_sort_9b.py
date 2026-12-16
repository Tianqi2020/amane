"""(fork) 第 9b 批: 译名表、成果清单、受影响的片的服务端排序 (默认顺序不变, 升降序, 空值最后, 非法值 422, 翻页接得上)."""

from __future__ import annotations

from collections.abc import Iterator
from pathlib import Path
from typing import TYPE_CHECKING, Any

import pytest

from amane.build_info import code_version
from amane.enums import Language
from amane.library import fsops
from amane.library.outputs import OutputsStore, output_owner, set_outputs
from amane.observability.provenance import ProvenanceStage

from .test_provenance import _seed

if TYPE_CHECKING:
    from fastapi import FastAPI
    from httpx2 import AsyncClient

    from amane.db.repository import Repository

pytestmark = pytest.mark.asyncio(loop_scope="function")


async def _col(client: AsyncClient, url: str, key: str, **params: Any) -> list[Any]:
    resp = await client.get(url, params=params)
    assert resp.status_code == 200, resp.text
    return [i[key] for i in resp.json()["items"]]


async def test_tag_translations_sort(client: AsyncClient, repo: Repository) -> None:
    for source, translated in [("b-src", "丙"), ("a-src", "乙"), ("c-src", "甲")]:
        await repo.add_tag_translation(source, translated, Language.ZH_CN)
    row = (await client.get("tag-translations", params={"search": "c-src"})).json()["items"][0]
    assert (await client.patch(f"tag-translations/{row['id']}", json={"translated": "丁"})).status_code == 200

    assert await _col(client, "tag-translations", "source") == ["a-src", "b-src", "c-src"]  # 默认: 原文升序
    assert await _col(client, "tag-translations", "source", sort="source", order="desc") == ["c-src", "b-src", "a-src"]
    assert await _col(client, "tag-translations", "translated", sort="translated", order="asc") == sorted(
        ["丙", "乙", "丁"]
    )
    desc = await _col(client, "tag-translations", "translated", sort="translated", order="desc")
    assert desc == sorted(["丙", "乙", "丁"], reverse=True)
    # 手动的排最后 (升序) / 最前 (降序); 同键按原文破平
    assert await _col(client, "tag-translations", "source", sort="manual") == ["a-src", "b-src", "c-src"]
    assert await _col(client, "tag-translations", "source", sort="manual", order="desc") == ["c-src", "a-src", "b-src"]
    first = await _col(client, "tag-translations", "source", sort="translated", limit=1)
    rest = await _col(client, "tag-translations", "source", sort="translated", offset=1)
    assert first + rest == await _col(client, "tag-translations", "source", sort="translated")
    assert (await client.get("tag-translations", params={"sort": "bogus"})).status_code == 422
    assert (await client.get("tag-translations", params={"sort": "source", "order": "up"})).status_code == 422


@pytest.fixture
def store(tmp_path: Path) -> Iterator[OutputsStore]:
    created = OutputsStore(tmp_path / "_data" / "outputs.db")
    created.version_source = lambda: "test-version"
    previous = set_outputs(created)
    yield created
    set_outputs(previous)
    created.close()


async def test_outputs_sort(client: AsyncClient, store: OutputsStore, tmp_path: Path) -> None:
    root = tmp_path / "lib"
    root.mkdir()
    zed, mid, alpha = root / "z.nfo", root / "m.jpg", root / "a.nfo"
    with output_owner(metadata_id=1):
        fsops.create(zed, lambda: zed.write_text("x"), library_root=root)
        fsops.create(mid, lambda: mid.write_bytes(b"j"), library_root=root, kind="poster")
        fsops.create(alpha, lambda: alpha.write_text("y"), library_root=root)

    def names(paths: list[str]) -> list[str]:
        return [Path(p).name for p in paths]

    default = names(await _col(client, "outputs", "path"))
    assert default == ["a.nfo", "m.jpg", "z.nfo"]  # id 从新到旧
    assert names(await _col(client, "outputs", "path", sort="path", order="asc")) == ["a.nfo", "m.jpg", "z.nfo"]
    assert names(await _col(client, "outputs", "path", sort="path", order="desc")) == ["z.nfo", "m.jpg", "a.nfo"]
    kinds = await _col(client, "outputs", "kind", sort="kind")
    assert kinds == sorted(kinds)
    # 都没核对过: check_status 全空, 保持默认顺序; 同键按 id 从新到旧破平
    assert names(await _col(client, "outputs", "path", sort="check_status", order="desc")) == default
    assert names(await _col(client, "outputs", "path", sort="check_detail")) == default
    first = names(await _col(client, "outputs", "path", sort="kind", limit=1))
    rest = names(await _col(client, "outputs", "path", sort="kind", offset=1))
    assert first + rest == names(await _col(client, "outputs", "path", sort="kind"))
    assert (await client.get("outputs", params={"sort": "bogus"})).status_code == 422
    assert (await client.get("outputs", params={"sort": "path", "order": "up"})).status_code == 422


async def test_stale_provenance_sort(client: AsyncClient, app: FastAPI, repo: Repository) -> None:
    stages = [ProvenanceStage.TRANSLATE]
    for number in ("CCC-001", "AAA-001", "BBB-001"):
        await _seed(app, repo, number, stages, code=code_version())
    assert (await client.patch("config", json={"llm": {"model": "new-model"}})).status_code == 200
    params = {"stage": "translate"}

    default = await _col(client, "provenance/stale", "number", **params)
    assert default == ["CCC-001", "AAA-001", "BBB-001"]  # 影片 id 升序
    assert await _col(client, "provenance/stale", "number", sort="number", **params) == [
        "AAA-001",
        "BBB-001",
        "CCC-001",
    ]
    assert await _col(client, "provenance/stale", "number", sort="number", order="desc", **params) == [
        "CCC-001",
        "BBB-001",
        "AAA-001",
    ]
    assert await _col(client, "provenance/stale", "number", sort="recorded_at", **params) == default
    assert await _col(client, "provenance/stale", "number", sort="recorded_at", order="desc", **params) == default[::-1]
    first = await _col(client, "provenance/stale", "number", sort="number", limit=1, **params)
    rest = await _col(client, "provenance/stale", "number", sort="number", offset=1, **params)
    assert first + rest == ["AAA-001", "BBB-001", "CCC-001"]
    assert (await client.get("provenance/stale", params={**params, "sort": "bogus"})).status_code == 422

"""(fork) 预告片备用来源: 其它清晰度 → 网页存档 → javdb (假应答, 不连网)."""

from __future__ import annotations

import json
from pathlib import Path
from typing import Any, cast
from urllib.parse import parse_qs, urlsplit

import pytest

from amane.crawlers import archive
from amane.media import ResourceStore
from amane.media import trailer_fallback as tf
from amane.media.pipeline import _acquire_first
from amane.net.http import WebClient

CDX = json.loads(
    (Path(__file__).parent / "fixtures" / "archive_still" / "cdx_last200_rbk00012_jp1.json").read_text("utf-8")
)
BASE = "https://cc3001.dmm.co.jp/litevideo/freepv/a/abc/abc00001/abc00001"
MHB, DMB, DM, SM = (f"{BASE}_{tier}_w.mp4" for tier in ("mhb", "dmb", "dm", "sm"))
JAVDB = "https://c0.jdbstatic.com/trailers/abc.mp4"
_VIDEO = b"\x00\x00\x00\x18ftypmp42" + b"0" * 4096


class _Web:
    exit_router = None

    def __init__(
        self, *, live: frozenset[str] | set[str] = frozenset(), archived: frozenset[str] | set[str] = frozenset()
    ) -> None:
        self.live, self.archived = set(live), set(archived)
        self.downloads: list[str] = []
        self.queries: list[str] = []

    async def get_json(self, url: str, **_kwargs: object) -> Any:
        original = parse_qs(urlsplit(url).query)["url"][0]
        self.queries.append(original)
        return json.loads(json.dumps(CDX)) if original in self.archived else []

    async def head_info(self, url: str, **_kwargs: object) -> None:
        return None

    async def download(self, url: str, dest: Path, *, status_out: list[int] | None = None, **_kwargs: object) -> bool:
        self.downloads.append(url)
        original = url.split("id_/", 1)[1] if "web.archive.org" in url else url
        if original in (self.archived if "web.archive.org" in url else self.live):
            dest.parent.mkdir(parents=True, exist_ok=True)
            dest.write_bytes(_VIDEO)
            return True
        if status_out is not None:
            status_out.append(404)
        return False


@pytest.fixture(autouse=True)
def _no_waiting(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setattr(archive, "ARCHIVE_MIN_INTERVAL", 0.0)


async def _find(store: ResourceStore, web: _Web, urls: list[str]) -> str | None:
    client = cast(WebClient, web)

    async def first_hit(candidates: list[str]) -> str | None:
        winner, _ = await _acquire_first(candidates, store, client, max_bytes=10**7, kind="video")
        return winner

    return await tf.find_trailer(urls, store, client, first_hit, max_bytes=10**7)


@pytest.mark.asyncio
async def test_usable_dmm_trailer_leaves_everything_else_alone(resource_store: ResourceStore) -> None:
    web = _Web(live={DM})
    assert await _find(resource_store, web, [DM, JAVDB]) == DM
    assert web.downloads == [DM] and web.queries == []


@pytest.mark.asyncio
async def test_dead_address_tries_other_qualities_then_archive(resource_store: ResourceStore) -> None:
    web = _Web(live={DMB})
    assert await _find(resource_store, web, [MHB]) == DMB
    assert tf.trailer_base(DMB, [MHB]) == MHB
    # 换一部片: 各清晰度在线上都没有了, 只有低清的被存过
    mhb, dmb, dm, sm = (u.replace("abc00001", "abc00002") for u in (MHB, DMB, DM, SM))
    archived = _Web(archived={dm, sm})
    found = await _find(resource_store, archived, [mhb])
    assert found == f"https://web.archive.org/web/id_/{dm}"  # 高清的都没有才轮到低清里最高的
    assert archived.queries == [mhb, dmb, dm]
    assert found is not None and await resource_store.resolve(found) is not None
    # 副本下过以后不再发查询
    again = _Web(archived={dm})
    assert await _find(resource_store, again, [mhb]) == found
    assert again.queries == []


@pytest.mark.asyncio
async def test_javdb_is_last_and_switchable(resource_store: ResourceStore, monkeypatch: pytest.MonkeyPatch) -> None:
    web = _Web(live={JAVDB})
    monkeypatch.setattr(tf, "USE_JAVDB_WHEN_ONLY", False)
    assert await _find(resource_store, web, [MHB, JAVDB]) is None
    assert JAVDB not in web.downloads
    monkeypatch.setattr(tf, "USE_JAVDB_WHEN_ONLY", True)
    assert await _find(resource_store, web, [JAVDB, MHB]) == JAVDB
    assert web.downloads.index(MHB) < web.downloads.index(JAVDB)


@pytest.mark.asyncio
async def test_low_resolution_archive_switch(monkeypatch: pytest.MonkeyPatch) -> None:
    assert tf.archive_originals([MHB]) == [MHB, DMB, DM, SM]
    monkeypatch.setattr(tf, "USE_LOW_RES_ARCHIVE", False)
    assert tf.archive_originals([MHB]) == [MHB, DMB]


@pytest.mark.asyncio
async def test_javdb_preview_is_asked_only_as_last_resort(
    resource_store: ResourceStore, monkeypatch: pytest.MonkeyPatch
) -> None:
    asked: list[int] = []
    url = "https://v.example.test/preview.mp4"

    async def preview() -> str | None:
        asked.append(1)
        return url

    async def find(web: _Web) -> str | None:
        async def first_hit(candidates: list[str]) -> str | None:
            winner, _ = await _acquire_first(candidates, resource_store, cast(WebClient, web), kind="video")
            return winner

        return await tf.find_trailer(
            [DM], resource_store, cast(WebClient, web), first_hit, max_bytes=10**7, javdb_preview=preview
        )

    assert await find(_Web(live={DM})) == DM
    assert asked == []  # 有可用预告: 不去要
    monkeypatch.setattr(tf, "USE_JAVDB_WHEN_ONLY", False)
    other = _Web(live={url})
    assert (
        await tf.find_trailer([], resource_store, cast(WebClient, other), _none, max_bytes=1, javdb_preview=preview)
        is None
    )
    assert asked == [1] and url not in other.downloads  # 问了记下地址, 不下载


async def _none(candidates: list[str]) -> str | None:
    return None

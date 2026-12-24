"""(fork) 演员资料页用存着的原文重新解析 (``sources/reparse_actor.py``). 名字、番号全是编的."""

from __future__ import annotations

from typing import TYPE_CHECKING

import pytest

from amane.crawlers.actor.sites.sougouwiki import page_url
from amane.db.models import Actor
from amane.lineage.store import LineageStore
from amane.sources.reparse import StoredPage
from amane.sources.reparse_actor import reparse_actor, reparse_payload
from amane.sources.store import SourcesStore

if TYPE_CHECKING:
    from pathlib import Path

    from amane.db.repository import Repository

NAME = "試験花子"
URL = page_url("https://seesaawiki.jp", NAME) or ""


def _page(entries: str) -> StoredPage:
    html = (
        f'<html><body><div class="user-area"><h3>{NAME}</h3>'
        f'<div class="wiki-section-body-1">{entries}</div></div></body></html>'
    )
    return StoredPage("GET", URL, URL, 200, "text/html; charset=EUC-JP", html.encode("euc_jis_2004"))


def _old(**extra: object) -> dict:
    return {
        "name": NAME,
        "source_url": URL,
        "film_numbers": ["TSTA-123"],
        "fetched_at": "2026-01-01T00:00:00+00:00",
    } | extra


ENTRY = "2021/02/19 TSTA-123<br />テスト作品の標題<br />出演者：試験花子／山川三奈<br />"


@pytest.mark.asyncio
async def test_stored_page_gives_the_new_field_and_keeps_the_fetch_time() -> None:
    outcome = await reparse_payload("sougouwiki", _old(), [_page(ENTRY)])
    assert outcome.status == "updated", outcome.reason
    assert outcome.payload is not None
    assert outcome.payload["film_costars"] == {"TSTA-123": ["山川三奈"]}
    assert outcome.payload["fetched_at"] == "2026-01-01T00:00:00+00:00"


@pytest.mark.asyncio
async def test_fewer_films_or_no_page_keeps_the_old_snapshot() -> None:
    fewer = await reparse_payload("sougouwiki", _old(film_numbers=["TSTA-123", "TSTA-999"]), [_page(ENTRY)])
    assert fewer.status == "held" and fewer.payload is None and "TSTA-999" in fewer.reason
    assert (await reparse_payload("sougouwiki", _old(), [])).status == "no_page"


@pytest.mark.asyncio
async def test_only_snapshots_without_a_stored_page_are_asked_again_and_once(repo: Repository, tmp_path: Path) -> None:
    async with repo._write_session() as session:
        actor = Actor(name=NAME, raw={"sougouwiki": _old()})
        session.add(actor)
        await session.commit()
        actor_id = actor.id
    assert actor_id is not None
    sources, lineage = SourcesStore(tmp_path / "sources.db"), LineageStore(tmp_path / "lineage.db")
    try:
        assert await reparse_actor(repo, sources, lineage, actor_id, ["sougouwiki", "avbase"]) == ["sougouwiki"]
        assert await reparse_actor(repo, sources, lineage, actor_id, ["sougouwiki"]) == []
    finally:
        await sources.close()
        await lineage.close()

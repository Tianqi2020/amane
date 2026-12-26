"""被判为另一部片的站以前供的图片, 在「保持库里现值」的路径 (离线重算 / 采用) 上要撤下."""

from __future__ import annotations

from collections.abc import AsyncGenerator
from pathlib import Path
from typing import TYPE_CHECKING, Any

import pytest
import pytest_asyncio

from amane.aggregate.barred import barred_urls, conflict_barred, withdrawn_images
from amane.aggregate.stale import IDENTITY_MARK, STALE_MARK
from amane.db.models import Metadata
from amane.handlers import ScrapeHandler, ScrapePayload
from amane.lineage import runtime as lineage_runtime
from amane.lineage.recorder import build_values
from amane.lineage.store import LineageStore
from amane.observability.recorder import _recorder_ctx
from amane.parsing import ContentType
from amane.sources import runtime as sources_runtime
from amane.sources.store import SourcesStore
from tests.aggregate.moon_data import NUMBER, lunatics, with_extras, yonaka
from tests.handlers.sandbox_support import Factory, hot

if TYPE_CHECKING:
    from amane.db.repository import Repository
    from amane.media import ResourceStore

DMM, BUS = "dmm", "javbus"


@pytest_asyncio.fixture
async def lineage(tmp_path: Path) -> AsyncGenerator[LineageStore]:
    store = LineageStore(tmp_path / "lineage.db")
    sources = SourcesStore(tmp_path / "sources.db")
    lineage_runtime.set_store(store)
    sources_runtime.set_store(sources)
    token = _recorder_ctx.set(None)
    yield store
    _recorder_ctx.reset(token)
    lineage_runtime.set_store(None)
    sources_runtime.set_store(None)
    await store.close()
    await sources.close()


def _excluded(**kw: Any) -> dict[str, Any]:
    return {**kw, IDENTITY_MARK: {"state": "excluded", "reason": "source_conflict", **kw.pop("mark", {})}}


def test_only_identity_conflicts_bar_a_snapshot() -> None:
    assert conflict_barred(_excluded())
    assert conflict_barred({**_excluded(), STALE_MARK: {"reason": "not_fetched"}})
    assert not conflict_barred({IDENTITY_MARK: {"state": "excluded", "reason": "rescue_unsure"}})
    assert not conflict_barred({IDENTITY_MARK: {"state": "excluded", "basis": "file_witness"}})
    assert not conflict_barred({IDENTITY_MARK: {"state": "disputed", "reason": "source_conflict"}})
    # 别的站也给过的地址照留
    raw = {"javbus": _excluded(thumb_urls=["http://a", "http://both"]), "dmm": {"thumb_urls": ["http://both"]}}
    assert barred_urls(raw) == {"http://a"}


def test_withdrawn_images_refills_from_the_candidate_and_respects_locks() -> None:
    raw = {"javbus": _excluded(thumb_urls=["http://bus/t"], extrafanart=["http://bus/e"])}
    stored = Metadata(
        number="X-1",
        thumb_urls=["http://bus/t"],
        poster_urls=["/api/resources/abc"],
        extrafanart_urls={"javbus": ["http://bus/e"]},
    )
    candidate = Metadata(number="X-1", thumb_urls=["http://dmm/t"], extrafanart_urls={"dmm": ["http://dmm/e"]})
    assert withdrawn_images(stored, raw, candidate) == {
        "thumb_urls": ["http://dmm/t"],
        "poster_urls": [],  # 从被撤的封面裁出的本地海报
        "extrafanart_urls": {"dmm": ["http://dmm/e"]},
    }
    assert withdrawn_images(stored, raw, candidate, locked={"thumb_urls", "poster_urls", "extrafanart"}) == {}
    empty = Metadata(number="X-1")
    assert withdrawn_images(stored, raw, empty)["extrafanart_urls"] == {}
    # 只锁封面: 封面没撤, 由它裁出的海报也留着
    assert withdrawn_images(stored, raw, candidate, locked={"thumb_urls"}) == {
        "extrafanart_urls": {"dmm": ["http://dmm/e"]}
    }


@pytest.mark.parametrize("base_excluded", [False, True])
def test_duga_cover_stays_while_the_cover_it_replaced_is_kept(base_excluded: bool) -> None:
    """换上的 DUGA 大图网址只有被排除站的快照给过: 换下的原封面另有来源时大图和裁出的海报都留; 原封面也出自被排除站时一起撤."""
    big, base = "https://pic.duga.jp/unsecure/x/noauth/jacket.jpg", "http://dmm/t"
    excluded = [big, base] if base_excluded else [big]
    raw = {"javbus": _excluded(thumb_urls=excluded), "dmm": {"thumb_urls": [] if base_excluded else [base]}}
    stored = Metadata(number="X-1", thumb_urls=[big, base], poster_urls=["/api/resources/abc"])
    candidate = Metadata(number="X-1", thumb_urls=["http://other/t"])

    out = withdrawn_images(stored, raw, candidate)

    assert out == ({"thumb_urls": ["http://other/t"], "poster_urls": []} if base_excluded else {})


def _handler(repo: Repository, store: ResourceStore) -> ScrapeHandler:
    return ScrapeHandler(
        repo=repo,
        factory=Factory({DMM: with_extras(yonaka(), DMM), BUS: with_extras(lunatics(), BUS)}),
        resource_store=store,
        pipeline_config=hot([DMM, BUS]),
        translator=None,
        web_client=None,
    )


@pytest.mark.asyncio
@pytest.mark.parametrize("locked", [False, True])
async def test_offline_adopt_withdraws_images_of_the_excluded_site(
    repo: Repository, resource_store: ResourceStore, lineage: LineageStore, locked: bool
) -> None:
    online = ScrapePayload(number=NUMBER, content_type=ContentType.CENSORED, no_organize=True)
    assert (await _handler(repo, resource_store).handle(online)).success
    first = await repo.get_metadata_by_number(NUMBER, "")
    assert first is not None and conflict_barred(first.raw[BUS])
    # 以前 (这个站还没被排除时) 写进库的图片
    before: dict[str, Any] = {
        "thumb_urls": ["http://dmm/t.jpg", "http://javbus/t.jpg"],
        "poster_urls": ["http://dmm/p.jpg", "http://javbus/p.jpg"],
        "extrafanart_urls": {"dmm": ["http://dmm/e1.jpg"], "javbus": ["http://javbus/e1.jpg"]},
        "locked_fields": ["thumb_urls", "poster_urls", "extrafanart"] if locked else [],
    }
    await repo.upsert_metadata(number=NUMBER, **before)
    adopt = ScrapePayload(number=NUMBER, content_type=ContentType.CENSORED, offline=True, no_organize=True)
    result = await _handler(repo, resource_store).handle(adopt)
    assert result.success
    after = await repo.get_metadata_by_number(NUMBER, "")
    assert after is not None
    if locked:
        assert "http://javbus/t.jpg" in after.thumb_urls and "javbus" in after.extrafanart_urls
        return
    assert after.thumb_urls == ["http://dmm/t.jpg"]
    assert after.poster_urls == ["http://dmm/p.jpg"]
    assert after.extrafanart_urls == {"dmm": ["http://dmm/e1.jpg"]}
    assert [f for f in result.followups if f.key.startswith("image-redo:")]
    rows = await lineage.rows("field_values", {"number": NUMBER})
    assert not [r for r in rows if r["superseded_at"] is None and "javbus/" in str(r["value"])]


def test_rewritten_items_are_not_attributed_to_an_excluded_site() -> None:
    """标签翻译、演员改现名后按原样找不到: 不因为被排除站恰好写着同样的字样就记成取自它."""
    meta = Metadata(number="X-1", tags=["中出"], actors=["现名"])
    snapshots = {
        "dmm": {"tags": ["中出し"], "actors": [{"name": "旧名"}]},
        "javbus": _excluded(tags=["中出"], actors=[{"name": "现名"}]),
    }
    rows = build_values(meta, {"tags": "dmm", "actors": "dmm"}, snapshots, task_id=None)
    by_field = {r["field"]: r for r in rows if r["field"] in ("tags", "actors")}
    assert {r["source_key"] for r in by_field.values()} == {"dmm"}
    assert not [r for r in by_field.values() if "barred" in str(r.get("steps"))]

"""只填空来源按需 (``actor_scraping.fill_only_mode``): avwiki_perfect 与 sougouwiki 同主机串行限速, 档案已给全就不请求."""

from __future__ import annotations

from pathlib import Path
from typing import TYPE_CHECKING
from unittest.mock import AsyncMock

import pytest

from amane.config import ActorScrapingConfig, HotSettings
from amane.crawlers.actor import ActorMetadata
from amane.enums import SiteName
from amane.handlers.actor_fill_gate import (
    REASON_ASKED,
    REASON_DISPUTE,
    REASON_GAP,
    fill_reason,
    held_fill_sites,
)
from amane.handlers.actor_scrape import ActorScrapeHandler
from amane.handlers.models import ActorScrapePayload

from .test_actor_defer import _actor, _Factory, _Fake, _run

if TYPE_CHECKING:
    from amane.db.repository import Repository

FULL = {"birthday": "1990-01-01", "height": 160, "bust": 85, "waist": 58, "hip": 86, "cup": "D"}
AV = SiteName.AVWIKI_PERFECT


def _meta(**kw: object) -> ActorMetadata:
    return ActorMetadata(name="Alice", **{**FULL, **kw})  # type: ignore[arg-type]


@pytest.mark.parametrize(
    ("hits", "stored", "ask", "no_defer", "expected"),
    [
        ([_meta()], {}, False, False, None),  # 其它站给全了: 不问
        ([_meta(cup=None)], {}, False, False, REASON_GAP),  # 罩杯还空
        ([_meta(cup=None)], {"cup": "D"}, False, False, None),  # 库里已有
        ([], {}, False, False, REASON_GAP),  # 其它站一个都没命中
        ([_meta(), _meta(height=166)], {}, False, False, REASON_DISPUTE),  # 身高差 6, 超过容差 2
        ([_meta(), _meta(height=161)], {}, False, False, None),  # 容差内
        ([_meta(), _meta(birthday="1991-01-01")], {}, False, False, REASON_DISPUTE),
        ([_meta()], {}, True, False, REASON_ASKED),
        ([_meta()], {}, False, True, REASON_ASKED),
    ],
)
def test_fill_reason(
    hits: list[ActorMetadata], stored: dict[str, object], ask: bool, no_defer: bool, expected: str | None
) -> None:
    results: dict[SiteName, ActorMetadata | None] = dict(zip((SiteName.MINNANO, SiteName.AVBASE), hits, strict=False))
    results[AV] = _meta(cup="Z")  # 只填空来源自己的结果不算别人给的
    assert fill_reason(results, stored, ask=ask, no_defer=no_defer) == expected


def test_held_sites_only_in_on_demand_batch_runs() -> None:
    sites = [SiteName.MINNANO, AV]
    assert held_fill_sites("on_demand", ask=False, no_defer=False, sites=sites) == [AV]
    assert held_fill_sites("always", ask=False, no_defer=False, sites=sites) == []
    assert held_fill_sites("on_demand", ask=True, no_defer=False, sites=sites) == []
    assert held_fill_sites("on_demand", ask=False, no_defer=True, sites=sites) == []


def _hot(mode: str) -> HotSettings:
    return HotSettings(
        actor_scraping=ActorScrapingConfig(
            profile_sites=[SiteName.MINNANO, AV],
            image_sites=[SiteName.GFRIENDS],
            download_images=False,
            javdb_mode="always",
            fill_only_mode=mode,  # type: ignore[arg-type]
        )
    )


def _handler(repo: Repository, minnano: ActorMetadata, hot: HotSettings) -> tuple[ActorScrapeHandler, _Fake]:
    wiki = _Fake(_meta(cup="E"))
    crawlers = {
        "minnano": _Fake(minnano),
        "gfriends": _Fake(ActorMetadata(name="Alice", image_urls=["https://img.example/a.jpg"])),
        "avwiki_perfect": wiki,
    }
    crawlers["avwiki_perfect"].fill_only = True  # type: ignore[attr-defined]
    return ActorScrapeHandler(repo, _Factory(crawlers), AsyncMock(), hot), wiki


@pytest.mark.asyncio(loop_scope="function")
async def test_wiki_is_skipped_when_profile_is_complete_and_asked_by_hand(repo: Repository, tmp_path: Path) -> None:
    actor_id = await _actor(repo, "Alice")
    hot = _hot("on_demand")
    handler, wiki = _handler(repo, _meta(), hot)
    batch = await _run(handler, ActorScrapePayload(actor_id=actor_id), hot, tmp_path)
    assert batch.success and wiki.calls == 0
    manual = await _run(handler, ActorScrapePayload(actor_id=actor_id, ask_javdb=True), hot, tmp_path)
    assert manual.success and wiki.calls == 1


@pytest.mark.asyncio(loop_scope="function")
async def test_wiki_is_asked_when_a_field_is_still_empty_or_mode_is_always(repo: Repository, tmp_path: Path) -> None:
    actor_id = await _actor(repo, "Alice")
    hot = _hot("on_demand")
    handler, wiki = _handler(repo, _meta(cup=None), hot)
    assert (await _run(handler, ActorScrapePayload(actor_id=actor_id), hot, tmp_path)).success
    assert wiki.calls == 1
    actor = await repo.get_actor(actor_id)
    assert actor is not None and actor.cup == "E"  # 空位由它补上

    other = await _actor(repo, "Bob")
    always = _hot("always")
    handler2, wiki2 = _handler(repo, _meta(), always)
    assert (await _run(handler2, ActorScrapePayload(actor_id=other), always, tmp_path)).success
    assert wiki2.calls == 1

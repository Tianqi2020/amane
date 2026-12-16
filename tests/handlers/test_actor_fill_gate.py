"""只填空来源按需 (``actor_scraping.fill_only_mode``): avwiki_perfect 与 sougouwiki 同主机串行限速, 档案已给全就不请求."""

from __future__ import annotations

from pathlib import Path
from typing import TYPE_CHECKING
from unittest.mock import AsyncMock

import pytest

from amane.config import ActorScrapingConfig, HotSettings
from amane.crawlers.actor import ActorMetadata
from amane.enums import ActorGender, SiteName
from amane.handlers.actor_fill_gate import (
    REASON_ASKED,
    REASON_DISPUTE,
    REASON_GAP,
    REASON_SINGLE,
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
        ([_meta(), _meta()], {}, False, False, None),  # 两个独立来源给全了: 不问
        ([_meta()], {}, False, False, REASON_SINGLE),  # 只有一个独立来源给值: 交叉核对
        ([_meta(cup=None), _meta()], {}, False, False, REASON_SINGLE),  # 罩杯只有一个来源
        ([_meta(cup=None), _meta(cup=None)], {"cup": "D"}, False, False, None),  # 罩杯库里有、其它站都没给: 不算单源
        ([_meta(cup=None)], {}, False, False, REASON_GAP),  # 罩杯还空
        ([_meta(cup=None)], {"cup": "D"}, False, False, REASON_SINGLE),  # 库里已有罩杯, 但别的字段只有一个来源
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


def _hot(mode: str, sites: tuple[SiteName, ...] = (SiteName.MINNANO, SiteName.AVBASE, AV)) -> HotSettings:
    return HotSettings(
        actor_scraping=ActorScrapingConfig(
            profile_sites=list(sites),
            image_sites=[SiteName.GFRIENDS],
            download_images=False,
            javdb_mode="always",
            fill_only_mode=mode,  # type: ignore[arg-type]
        )
    )


def _handler(
    repo: Repository, minnano: ActorMetadata, hot: HotSettings, avbase: ActorMetadata | None = None
) -> tuple[ActorScrapeHandler, _Fake]:
    wiki = _Fake(_meta(cup="E"))
    wiki.fill_only = True  # type: ignore[attr-defined]
    crawlers = {
        "minnano": _Fake(minnano),
        "avbase": _Fake(avbase),
        "gfriends": _Fake(ActorMetadata(name="Alice", image_urls=["https://img.example/a.jpg"])),
        "avwiki_perfect": wiki,
    }
    return ActorScrapeHandler(repo, _Factory(crawlers), AsyncMock(), hot), wiki


@pytest.mark.asyncio(loop_scope="function")
async def test_wiki_is_skipped_when_two_sources_agree_and_asked_by_hand(repo: Repository, tmp_path: Path) -> None:
    actor_id = await _actor(repo, "Alice")
    hot = _hot("on_demand")
    handler, wiki = _handler(repo, _meta(), hot, avbase=_meta())
    batch = await _run(handler, ActorScrapePayload(actor_id=actor_id), hot, tmp_path)
    assert batch.success and wiki.calls == 0
    manual = await _run(handler, ActorScrapePayload(actor_id=actor_id, ask_javdb=True), hot, tmp_path)
    assert manual.success and wiki.calls == 1


@pytest.mark.asyncio(loop_scope="function")
async def test_wiki_cross_checks_a_field_given_by_a_single_source(repo: Repository, tmp_path: Path) -> None:
    actor_id = await _actor(repo, "Alice")
    hot = _hot("on_demand")
    handler, wiki = _handler(repo, _meta(), hot, avbase=None)  # 只有 minnano 给值
    assert (await _run(handler, ActorScrapePayload(actor_id=actor_id), hot, tmp_path)).success
    assert wiki.calls == 1


@pytest.mark.asyncio(loop_scope="function")
async def test_wiki_is_asked_when_a_field_is_still_empty_or_mode_is_always(repo: Repository, tmp_path: Path) -> None:
    actor_id = await _actor(repo, "Alice")
    hot = _hot("on_demand")
    handler, wiki = _handler(repo, _meta(cup=None), hot, avbase=_meta(cup=None))
    assert (await _run(handler, ActorScrapePayload(actor_id=actor_id), hot, tmp_path)).success
    assert wiki.calls == 1
    actor = await repo.get_actor(actor_id)
    assert actor is not None and actor.cup == "E"  # 空位由它补上

    other = await _actor(repo, "Bob")
    always = _hot("always")
    handler2, wiki2 = _handler(repo, _meta(), always, avbase=_meta())
    assert (await _run(handler2, ActorScrapePayload(actor_id=other), always, tmp_path)).success
    assert wiki2.calls == 1


@pytest.mark.asyncio(loop_scope="function")
async def test_unknown_gender_wiki_page_is_released_blind_like_always(repo: Repository, tmp_path: Path) -> None:
    """性别未知、avbase 没给档案、avwiki 返回同名页 (没有作品可核对): 按需与每次的结果一样, 生日 / 身高不写入."""
    saved = []
    for mode, name in (("on_demand", "Alice"), ("always", "Bob")):
        actor_id = await _actor(repo, name)
        actor = await repo.get_actor(actor_id)
        assert actor is not None
        actor.gender = ActorGender.UNKNOWN
        await repo.save_actor(actor)
        hot = _hot(mode, (SiteName.AVBASE, AV))
        handler, wiki = _handler(repo, ActorMetadata(name=name), hot, avbase=ActorMetadata(name=name))
        wiki._meta = ActorMetadata(name=name, **FULL)  # type: ignore[attr-defined]
        assert (await _run(handler, ActorScrapePayload(actor_id=actor_id), hot, tmp_path)).success
        assert wiki.calls == 1
        saved.append(await repo.get_actor(actor_id))
    for actor in saved:
        assert actor is not None and actor.birthday is None and actor.height is None

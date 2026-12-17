"""(fork) 演员刮削时清洗库里已有的别名行: 只清来源抓来的、记进 actor_corrections、可还原 (``handlers/actor_alias_clean.py``)."""

from __future__ import annotations

from typing import TYPE_CHECKING
from unittest.mock import AsyncMock

import pytest
from sqlmodel import col, select

from amane.config import ActorScrapingConfig, HotSettings
from amane.crawlers.actor import ActorMetadata
from amane.db.models import ActorCorrection, FacetKind
from amane.enums import ActorField, ActorGender, SiteName
from amane.handlers import actor_scrape
from amane.handlers.actor_alias_clean import (
    APPLIED_BY,
    RULE_MINNANO_WORK_TITLE,
    plan_alias_cleaning,
    scraped_alias_sites,
)
from amane.handlers.actor_scrape import ActorScrapeHandler
from amane.handlers.models import ActorScrapePayload, CacheKind
from amane.parsing.alias_clean import RULE_FOOTNOTE, RULE_TITLE_MARKS, explain_actor_alias

if TYPE_CHECKING:
    from collections.abc import Iterable

    from amane.crawlers.actor import ActorFetcher
    from amane.db.repository import Repository


def test_explain_names_the_rule() -> None:
    assert explain_actor_alias("田中華恋*1") == ("田中華恋", RULE_FOOTNOTE)
    assert explain_actor_alias("あや美人魔女85") == (None, RULE_TITLE_MARKS)
    assert explain_actor_alias("高瀬りな2020") == ("高瀬りな2020", None)
    assert explain_actor_alias(" 三上悠亜 ") == ("三上悠亜", None)  # 只差首尾空白不算清洗


def test_scraped_alias_sites_reads_raw_dicts_without_validation() -> None:
    raw = {
        "minnano": {"name": "戸川なみ", "aliases": ["あや美人魔女85", "中野まこ"]},
        "sougouwiki": {"name": "戸川なみ", "aliases": ["田中華恋*1"]},
        "_meta": {"aliases": ["内部键不算"]},
        "broken": "不是 dict",
    }
    origin = scraped_alias_sites(raw)
    assert origin["あや美人魔女85"] == {"minnano"}  # 校验会丢掉它, 原始 dict 里还在: 能认出来源
    assert origin["戸川なみ"] == {"minnano", "sougouwiki"}
    assert "内部键不算" not in origin


def test_plan_only_cleans_scraped_aliases() -> None:
    raw = {"minnano": {"name": "X", "aliases": ["田中華恋*1", "あや美人魔女85", "設楽りさ東京恋人"]}}
    existing = ["田中華恋*1", "あや美人魔女85", "設楽りさ東京恋人", "手動で足した県立3組", "高瀬りな2020", "中野まこ"]
    plan = plan_alias_cleaning(existing, raw=raw, work_titles={"minnano": {"設楽りさ東京恋人"}})
    # 没有站列过的 (手动加的、合并带来的、年份同名) 原样保留, 哪怕格式校验会丢掉它
    assert plan.kept == ["田中華恋", "手動で足した県立3組", "高瀬りな2020", "中野まこ"]
    drops = {d.alias: d for d in plan.drops}
    assert drops["田中華恋*1"].cleaned == "田中華恋" and drops["田中華恋*1"].rule == RULE_FOOTNOTE
    assert drops["あや美人魔女85"].cleaned is None and drops["あや美人魔女85"].sites == ("minnano",)
    assert drops["設楽りさ東京恋人"].rule == RULE_MINNANO_WORK_TITLE


def test_plan_keeps_what_the_user_reverted() -> None:
    raw = {"minnano": {"name": "X", "aliases": ["あや美人魔女85"]}}
    plan = plan_alias_cleaning(["あや美人魔女85"], raw=raw, reverted={"あや美人魔女85"})
    assert plan.kept == ["あや美人魔女85"] and not plan.drops


def test_work_titles_only_count_for_the_site_that_listed_them() -> None:
    raw = {"sougouwiki": {"name": "X", "aliases": ["設楽りさ東京恋人"]}}
    plan = plan_alias_cleaning(["設楽りさ東京恋人"], raw=raw, work_titles={"minnano": {"設楽りさ東京恋人"}})
    assert plan.kept == ["設楽りさ東京恋人"]


class _NoFetch:
    def __init__(self) -> None:
        self.calls: list[str] = []

    async def fetch(self, name: str) -> ActorMetadata | None:
        self.calls.append(name)
        return None


class _Factory:
    def __init__(self, crawlers: dict[str, ActorFetcher]) -> None:
        self._crawlers = crawlers

    async def get_actor_crawlers(self, names: Iterable[str]) -> dict[str, ActorFetcher]:
        return {n: self._crawlers[n] for n in names if n in self._crawlers}


async def _corrections(repo: Repository, actor_id: int) -> list[ActorCorrection]:
    async with repo._session() as session:
        rows = await session.exec(
            select(ActorCorrection).where(
                col(ActorCorrection.actor_id) == actor_id, col(ActorCorrection.applied_by) == APPLIED_BY
            )
        )
        return list(rows.all())


@pytest.mark.asyncio(loop_scope="function")
async def test_cached_rescrape_moves_dirty_aliases_into_corrections(
    repo: Repository, monkeypatch: pytest.MonkeyPatch
) -> None:
    hot = HotSettings(
        actor_scraping=ActorScrapingConfig(
            profile_sites=[SiteName.MINNANO], image_sites=[], download_images=False, cache_max_age_days=0
        )
    )
    await repo.upsert_metadata(number="AC-1", actors=["戸川なみ"])
    actors, _ = await repo.list_facets(FacetKind.ACTOR)
    actor_id = next(a.id for a in actors if a.name == "戸川なみ")
    assert actor_id is not None
    actor = await repo.get_actor(actor_id)
    assert actor is not None
    actor.gender = ActorGender.FEMALE
    actor.raw = {
        "minnano": {
            "name": "戸川なみ",
            "aliases": ["中野まこ", "田中華恋*1", "あや美人魔女85", "設楽りさ東京恋人"],
            "source_url": "https://www.minnano-av.com/actress1.html",
        }
    }
    existing = ["中野まこ", "田中華恋*1", "あや美人魔女85", "設楽りさ東京恋人", "手動で足した県立3組"]
    await repo.save_actor(actor, aliases=existing)
    # 留存原页认出的作品名 (第一层来源库在这里不起, 直接给结果)
    monkeypatch.setattr(
        actor_scrape, "stored_minnano_work_titles", AsyncMock(return_value=frozenset({"設楽りさ東京恋人"}))
    )
    minnano = _NoFetch()
    handler = ActorScrapeHandler(repo, _Factory({"minnano": minnano}), AsyncMock(), hot, web_client=None)

    result = await handler.handle(ActorScrapePayload(actor_id=actor_id, use_cache={CacheKind.metadata}))
    assert result.success
    assert minnano.calls == []  # 走缓存, 不联网
    aliases = await repo.get_actor_aliases(actor_id)
    assert "設楽りさ東京恋人" not in aliases and "あや美人魔女85" not in aliases and "田中華恋*1" not in aliases
    assert {"中野まこ", "田中華恋", "手動で足した県立3組"} <= set(aliases)
    rows = await _corrections(repo, actor_id)
    assert {r.target: r.evidence["rule"] for r in rows} == {
        "田中華恋*1": RULE_FOOTNOTE,
        "あや美人魔女85": RULE_TITLE_MARKS,
        "設楽りさ東京恋人": RULE_MINNANO_WORK_TITLE,
    }
    assert all(r.evidence["sites"] == ["minnano"] for r in rows)

    # 用户按批次还原: 别名回来; 再跑一次不再删它们
    batch = rows[0].batch_id
    reverted = await repo.revert_actor_corrections(batch)
    assert reverted.done == 3
    again = await handler.handle(ActorScrapePayload(actor_id=actor_id, use_cache={CacheKind.metadata}))
    assert again.success
    assert {"田中華恋*1", "あや美人魔女85", "設楽りさ東京恋人"} <= set(await repo.get_actor_aliases(actor_id))
    assert len(await _corrections(repo, actor_id)) == 3


@pytest.mark.asyncio(loop_scope="function")
async def test_locked_aliases_are_not_cleaned(repo: Repository, monkeypatch: pytest.MonkeyPatch) -> None:
    hot = HotSettings(
        actor_scraping=ActorScrapingConfig(
            profile_sites=[SiteName.MINNANO], image_sites=[], download_images=False, cache_max_age_days=0
        )
    )
    await repo.upsert_metadata(number="AC-2", actors=["鍵子"])
    actors, _ = await repo.list_facets(FacetKind.ACTOR)
    actor_id = next(a.id for a in actors if a.name == "鍵子")
    assert actor_id is not None
    actor = await repo.get_actor(actor_id)
    assert actor is not None
    actor.gender = ActorGender.FEMALE
    actor.raw = {"minnano": {"name": "鍵子", "aliases": ["あや美人魔女85"]}}
    await repo.save_actor(actor, aliases=["あや美人魔女85"])
    await repo.set_actor_locks(actor_id, [ActorField.ALIASES])
    monkeypatch.setattr(actor_scrape, "stored_minnano_work_titles", AsyncMock(return_value=None))
    handler = ActorScrapeHandler(repo, _Factory({"minnano": _NoFetch()}), AsyncMock(), hot, web_client=None)

    result = await handler.handle(ActorScrapePayload(actor_id=actor_id, use_cache={CacheKind.metadata}))
    assert result.success
    assert await repo.get_actor_aliases(actor_id) == ["あや美人魔女85"]
    assert await _corrections(repo, actor_id) == []


class _Hit:
    def __init__(self, meta: ActorMetadata) -> None:
        self._meta = meta

    async def fetch(self, name: str) -> ActorMetadata | None:
        return self._meta


@pytest.mark.asyncio(loop_scope="function")
async def test_fresh_minnano_fetch_reads_the_page_it_just_stored(
    repo: Repository, monkeypatch: pytest.MonkeyPatch
) -> None:
    """此前的 minnano 快照没留原页: 这次真取到演员页、写进第一层之后再认作品名, 当次就清."""
    hot = HotSettings(
        actor_scraping=ActorScrapingConfig(profile_sites=[SiteName.MINNANO], image_sites=[], download_images=False)
    )
    await repo.upsert_metadata(number="AC-3", actors=["聖羅"])
    actors, _ = await repo.list_facets(FacetKind.ACTOR)
    actor_id = next(a.id for a in actors if a.name == "聖羅")
    assert actor_id is not None
    actor = await repo.get_actor(actor_id)
    assert actor is not None
    actor.gender = ActorGender.FEMALE
    actor.raw = {"minnano": {"name": "聖羅", "aliases": ["聖羅巨乳女子プロレスラー"]}}
    await repo.save_actor(actor, aliases=["聖羅巨乳女子プロレスラー"])
    titles = AsyncMock(side_effect=[None, frozenset({"聖羅巨乳女子プロレスラー"})])
    monkeypatch.setattr(actor_scrape, "stored_minnano_work_titles", titles)
    handler = ActorScrapeHandler(
        repo, _Factory({"minnano": _Hit(ActorMetadata(name="聖羅"))}), AsyncMock(), hot, web_client=None
    )

    result = await handler.handle(ActorScrapePayload(actor_id=actor_id, use_cache=set()))
    assert result.success
    assert titles.await_count == 2
    assert "聖羅巨乳女子プロレスラー" not in await repo.get_actor_aliases(actor_id)
    assert [r.evidence["rule"] for r in await _corrections(repo, actor_id)] == [RULE_MINNANO_WORK_TITLE]

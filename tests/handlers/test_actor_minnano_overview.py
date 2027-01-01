"""(fork) minnano 的区块当简介: 旧快照按留存的演员页补, 维基词条优先; 页面不再给得出简介时撤回."""

from __future__ import annotations

from typing import TYPE_CHECKING, Any
from unittest.mock import AsyncMock

import pytest
from sqlmodel import select

from amane.config import ActorScrapingConfig, HotSettings
from amane.crawlers.actor import ActorMetadata
from amane.db.actor_overview import overview_source
from amane.db.models import ActorCorrection, FacetKind
from amane.enums import ActorField, ActorGender, SiteName
from amane.handlers import actor_minnano_overview
from amane.handlers.actor_scrape import ActorScrapeHandler
from amane.handlers.models import ActorScrapePayload, CacheKind

if TYPE_CHECKING:
    from collections.abc import Iterable

    from amane.crawlers.actor import ActorFetcher
    from amane.db.repository import Repository

_NAME = "山田花子"
_URL = "https://www.minnano-av.com/actress435091.html"
_STORY = "2015年3月1日、「山田花子」でAVデビュー。"
_PAGE = (
    f'<div class="act-profile"><table><tr><td><h2>{_NAME}</h2></td></tr></table></div>'
    f'<div id="profile-data"><h4>来歴・略歴\n<span>編集</span></h4>\n<p class="wiki">{_STORY}</p></div>'
)
_COMMENT = "とても綺麗です"
_MINNANO: dict[str, Any] = {"name": _NAME, "birthday": "1990-01-02", "source_url": _URL}
_WIKI: dict[str, Any] = {
    "name": _NAME,
    "birthday": "1990-01-02",
    "overview": "日本のAV女優。",
    "source_url": "https://ja.wikipedia.org/wiki/x",
}


class _NoFetch:
    async def fetch(self, name: str) -> ActorMetadata | None:
        raise AssertionError("缓存命中时不该发请求")


class _Factory:
    async def get_actor_crawlers(self, names: Iterable[str]) -> dict[str, ActorFetcher]:
        return {name: _NoFetch() for name in names}


@pytest.mark.asyncio(loop_scope="function")
@pytest.mark.parametrize(
    ("raw", "page", "expected"),
    [
        ({"minnano": _MINNANO}, _PAGE, (_STORY, "minnano", _URL)),
        ({"minnano": _MINNANO}, None, None),
        ({"minnano": _MINNANO}, "<html>搜索结果</html>", None),
        ({"minnano": _MINNANO, "wikipedia": _WIKI}, _PAGE, ("日本のAV女優。", "wikipedia", _WIKI["source_url"])),
    ],
    ids=["从留存页补", "没有留存页", "留存页里没有简介", "维基有词条时用维基的"],
)
async def test_overview_of_a_cached_actor(
    repo: Repository,
    monkeypatch: pytest.MonkeyPatch,
    raw: dict[str, Any],
    page: str | None,
    expected: tuple[str, str, str] | None,
) -> None:
    await repo.upsert_metadata(number="MO-1", actors=[_NAME])
    actors, _ = await repo.list_facets(FacetKind.ACTOR)
    actor_id = next(a.id for a in actors if a.name == _NAME)
    assert actor_id is not None
    actor = await repo.get_actor(actor_id)
    assert actor is not None
    actor.gender = ActorGender.FEMALE
    actor.raw = raw
    await repo.save_actor(actor, aliases=[])
    monkeypatch.setattr(actor_minnano_overview, "stored_minnano_page", AsyncMock(return_value=page))
    hot = HotSettings(
        actor_scraping=ActorScrapingConfig(
            profile_sites=[SiteName.MINNANO, SiteName.WIKIPEDIA],
            image_sites=[],
            download_images=False,
            cache_max_age_days=0,
        )
    )
    handler = ActorScrapeHandler(repo, _Factory(), AsyncMock(), hot, web_client=None)

    result = await handler.handle(ActorScrapePayload(actor_id=actor_id, use_cache={CacheKind.metadata}))

    assert result.success
    saved = await repo.get_actor(actor_id)
    assert saved is not None
    source = overview_source(saved)
    assert (None if source is None else (source.text, source.site, source.url)) == expected


@pytest.mark.asyncio(loop_scope="function")
@pytest.mark.parametrize(
    ("site", "locked", "page", "cleared"),
    [
        ("minnano", [], _PAGE.replace(_STORY, _COMMENT), True),
        ("minnano", [ActorField.OVERVIEW], _PAGE.replace(_STORY, _COMMENT), False),
        ("wikipedia", [], _PAGE.replace(_STORY, _COMMENT), False),
        ("minnano", [], None, True),  # (fork, Q527) 快照里的也不成介绍、不含经历事实, 一样撤下
    ],
    ids=["页面只剩评论", "锁定的不动", "取自别的站的不动", "没有留存页时按快照"],
)
async def test_stored_overview_the_page_no_longer_gives(
    repo: Repository,
    monkeypatch: pytest.MonkeyPatch,
    site: str,
    locked: list[ActorField],
    page: str | None,
    cleared: bool,
) -> None:
    """库里的简介取自 minnano, 同一页现在只剩评论: 离线重算后清空, 原值留在纠正记录里可还原."""
    await repo.upsert_metadata(number="MO-2", actors=[_NAME])
    [actor] = await repo.get_actors_by_names([_NAME])
    assert actor.id is not None
    actor.gender = ActorGender.FEMALE
    actor.raw = {"minnano": {**_MINNANO, "overview": _COMMENT}}
    actor.overview = _COMMENT
    actor.field_sources = {"overview": site}
    await repo.save_actor(actor, aliases=[])
    await repo.set_actor_locks(actor.id, locked)
    monkeypatch.setattr(actor_minnano_overview, "stored_minnano_page", AsyncMock(return_value=page))
    hot = HotSettings(
        actor_scraping=ActorScrapingConfig(profile_sites=[SiteName.MINNANO], image_sites=[], download_images=False)
    )
    handler = ActorScrapeHandler(repo, _Factory(), AsyncMock(), hot, web_client=None)

    result = await handler.handle(ActorScrapePayload(actor_id=actor.id, offline=True))

    assert result.success
    saved = await repo.get_actor(actor.id)
    assert saved is not None
    assert (saved.overview is None) is cleared
    assert ("overview" in (saved.field_sources or {})) is not cleared
    async with repo._session() as session:
        rows = (await session.exec(select(ActorCorrection))).all()
    old = {"value": _COMMENT, "source": "minnano"}
    assert [(row.target, row.old_value) for row in rows] == ([("overview", old)] if cleared else [])


@pytest.mark.asyncio(loop_scope="function")
@pytest.mark.parametrize(
    ("page", "cleared"),
    [
        ("Profile: Born: n/a Biography: No biography is available yet for Hanako Yamada", True),
        ("Hanako Yamada is an actress from Tokyo.", False),
        ("三围：B:86 / W:54 / H:84\n\n罩杯：E\n\n身高：163厘米\n\n出道：2022年9月8日", True),  # (fork, Q527②)
    ],
    ids=["空白模板", "有正文", "只有资料"],
)
async def test_blank_tmdb_template_is_not_an_overview(repo: Repository, page: str, cleared: bool) -> None:
    """tmdb 的空白模板以前当简介存过 (库里是译文): 重算后清空."""
    await repo.upsert_metadata(number="MO-3", actors=[_NAME])
    [actor] = await repo.get_actors_by_names([_NAME])
    assert actor.id is not None
    snapshot = {"name": _NAME, "overview": page, "source_url": "https://www.themoviedb.org/person/1"}
    actor.overview, actor.field_sources = "译文", {"overview": "tmdb"}
    await repo.save_actor(actor, aliases=[])
    pages = {"minnano": ActorMetadata(**_MINNANO), "tmdb": ActorMetadata.model_validate(snapshot)}
    assert await actor_minnano_overview.withdraw_emptied_overview(repo, actor, pages) is cleared
    saved = await repo.get_actor(actor.id)
    assert saved is not None and (saved.overview is None) is cleared


@pytest.mark.asyncio(loop_scope="function")
@pytest.mark.parametrize(
    ("text", "cleared"), [("2016.10.31\u3000引退", True), (_STORY, False)], ids=["只有日期与引退", "有经历"]
)
async def test_q527_stored_minnano_page_that_gives_only_figures_is_not_an_overview(
    repo: Repository, monkeypatch: pytest.MonkeyPatch, text: str, cleared: bool
) -> None:
    """(fork, Q527 复审必修 3) 按留存页补简介不走模型校验: 解析出来只有日期和「引退」的, 照入库口径当没有简介, 库里取自它的旧文撤下."""
    await repo.upsert_metadata(number="MO-4", actors=[_NAME])
    [actor] = await repo.get_actors_by_names([_NAME])
    assert actor.id is not None
    actor.gender = ActorGender.FEMALE
    actor.raw = {"minnano": dict(_MINNANO)}
    actor.overview, actor.field_sources = text, {"overview": "minnano"}
    await repo.save_actor(actor, aliases=[])
    monkeypatch.setattr(
        actor_minnano_overview, "stored_minnano_page", AsyncMock(return_value=_PAGE.replace(_STORY, text))
    )
    hot = HotSettings(
        actor_scraping=ActorScrapingConfig(profile_sites=[SiteName.MINNANO], image_sites=[], download_images=False)
    )
    handler = ActorScrapeHandler(repo, _Factory(), AsyncMock(), hot, web_client=None)
    assert (await handler.handle(ActorScrapePayload(actor_id=actor.id, offline=True))).success
    saved = await repo.get_actor(actor.id)
    assert saved is not None and (saved.overview is None) is cleared

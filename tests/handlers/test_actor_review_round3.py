"""(fork, 审查第 3 轮) 演员重算的安全边界: 不凭零重合的页面合并, 不凭通用名 / 库里别名判冲突, 不删手填编号与还原过的别名."""

from __future__ import annotations

from datetime import UTC, datetime
from typing import TYPE_CHECKING

import pytest
from sqlmodel import select

from amane.aggregate.models import SiteObservation
from amane.crawlers.actor import ActorMetadata
from amane.db.models import ActorCorrection, FacetKind
from amane.db.repo_types import WriteMode
from amane.enums import ActorGender, SiteName
from amane.handlers.actor_withdraw import APPLIED_BY
from amane.handlers.models import ActorScrapePayload
from amane.sources import RawPageStore, SourcesStore
from amane.sources import runtime as sources_runtime
from tests.handlers.test_actor_identity_recheck import _actor, _Crawler, _Factory, _hot, _run

if TYPE_CHECKING:
    from pathlib import Path

    from amane.db.repository import Repository

pytestmark = pytest.mark.asyncio(loop_scope="function")


@pytest.mark.parametrize("current", [None, "乙野みく"], ids=["title-alias", "current-name"])
@pytest.mark.parametrize("listed", [["ZZ-1", "ZZ-2"], ["ZZ-1", "RT-101", "RT-102"]], ids=["nobody", "her-films"])
async def test_namesake_page_without_common_films_never_merges(
    repo: Repository, current: str | None, listed: list[str]
) -> None:
    """同名另一人的 sougouwiki 页 (主名就是她的全名, 列了作品却零重合) 带出的另一位只提待审, 不自动合并."""
    me = await _actor(repo, "甲野はなこ", "RT-001", gender=ActorGender.FEMALE)
    other = await _actor(repo, "乙野みく", "RT-101", gender=ActorGender.FEMALE)
    await repo.upsert_metadata(number="RT-102", actors=["乙野みく"], release="2020-01-01")
    page = ActorMetadata(
        name="甲野はなこ",
        aliases=["乙野みく"],
        current_name=current,
        film_numbers=listed,
        birthday="1990-05-05",
        image_urls=["https://img.example/a.jpg"],
    )
    hot = _hot(SiteName.SOUGOUWIKI)
    await _run(repo, _Factory({"sougouwiki": _Crawler(page)}), hot, ActorScrapePayload(actor_id=me))
    mine, hers = await repo.get_actor(me), await repo.get_actor(other)
    assert mine is not None and mine.name == "甲野はなこ"
    assert hers is not None and hers.name == "乙野みく"
    assert await repo.find_pending_facet_dedup(FacetKind.ACTOR, ["甲野はなこ", "乙野みく"]) is not None


async def test_manual_provider_id_survives_while_a_leftover_site_id_is_cleared(
    repo: Repository, tmp_path: Path
) -> None:
    """手填的外部编号没有快照支持也不动; 归档的旧快照给过的才是站点残留, 清掉."""
    me = await _actor(repo, "甲野はなこ", "RT-001", gender=ActorGender.FEMALE)
    await repo.update_actor(me, mode=WriteMode.MANUAL, provider_ids={"imdb": "nm7777777", "tmdb": "123"})
    pages = {
        "minnano": ActorMetadata(name="甲野はなこ", film_numbers=["RT-001"]),
        "wikipedia": ActorMetadata(name="別人", film_numbers=["ZZ-1"]),
    }
    hot = _hot(SiteName.MINNANO, SiteName.WIKIPEDIA)
    raw_pages = RawPageStore(tmp_path / "raw-pages.db")
    store = SourcesStore(tmp_path / "sources.db", raw_pages)
    sources_runtime.set_store(store)
    try:
        await store.record_observations(
            subject_kind="actor",
            subject_key=str(me),
            actor_id=me,
            observations=[
                SiteObservation(
                    key="wikipedia",
                    payload={"name": "別人", "provider_ids": {"tmdb": "123"}},
                    detail_url=None,
                    fetched_at=datetime(2026, 1, 1, tzinfo=UTC),
                )
            ],
        )
        assert await store.actor_snapshot_ids(me) == [("wikipedia", {"tmdb": "123"})]
        await _run(repo, _Factory({s: _Crawler(m) for s, m in pages.items()}), hot, ActorScrapePayload(actor_id=me))
    finally:
        sources_runtime.set_store(None)
        await store.close()
        await raw_pages.close()
    actor = await repo.get_actor(me)
    assert actor is not None
    assert actor.provider_ids == {"imdb": "nm7777777"}


async def _alias_of_another(repo: Repository, *, confirmed: bool) -> int:
    """一位的站点页面把另一位的展示名列成别名, 库里也已有这个别名."""
    me = await _actor(repo, "甲野はなこ", "RT-001", gender=ActorGender.FEMALE)
    await _actor(repo, "乙野みく", "RT-101", gender=ActorGender.FEMALE)
    page = ActorMetadata(name="甲野はなこ", aliases=["乙野みく"], film_numbers=["RT-001"] if confirmed else [])
    actor = await repo.get_actor(me)
    assert actor is not None
    actor.raw = {"minnano": page.model_dump(mode="json")}
    await repo.save_actor(actor, aliases=["乙野みく"])
    return me


async def test_restored_alias_is_not_withdrawn_again(repo: Repository) -> None:
    me = await _alias_of_another(repo, confirmed=False)
    hot, again = _hot(SiteName.MINNANO), ActorScrapePayload(actor_id=me, offline=True)
    await _run(repo, _Factory({}), hot, again)
    assert await repo.get_actor_aliases(me) == []
    async with repo._session() as session:
        [batch] = (await session.exec(select(ActorCorrection.batch_id))).all()
    assert (await repo.revert_actor_corrections(batch)).done == 1
    assert await repo.reverted_alias_corrections(me, applied_by=APPLIED_BY) == {"乙野みく"}
    await _run(repo, _Factory({}), hot, again)
    assert await repo.get_actor_aliases(me) == ["乙野みく"]


async def test_alias_on_a_user_trusted_site_is_not_withdrawn(repo: Repository) -> None:
    me = await _alias_of_another(repo, confirmed=False)
    await repo.trust_actor_site(me, "minnano")
    await _run(repo, _Factory({}), _hot(SiteName.MINNANO), ActorScrapePayload(actor_id=me, offline=True))
    assert await repo.get_actor_aliases(me) == ["乙野みく"]


async def test_alias_on_a_confirmed_page_goes_to_review_instead(repo: Repository) -> None:
    """页面作品核对通过又列着另一位的展示名: 可能是同一人, 别名留着, 提待审; 第二遍不变."""
    me = await _alias_of_another(repo, confirmed=True)
    for _ in range(2):
        await _run(repo, _Factory({}), _hot(SiteName.MINNANO), ActorScrapePayload(actor_id=me, offline=True))
        assert await repo.get_actor_aliases(me) == ["乙野みく"]
        assert await repo.find_pending_facet_dedup(FacetKind.ACTOR, ["甲野はなこ", "乙野みく"]) is not None

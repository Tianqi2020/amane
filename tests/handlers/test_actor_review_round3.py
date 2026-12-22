"""(fork, 审查第 3 轮) 演员重算的安全边界: 不凭零重合的页面合并, 不凭通用名 / 库里别名判冲突, 不删手填编号与还原过的别名."""

from __future__ import annotations

from typing import TYPE_CHECKING

import pytest

from amane.crawlers.actor import ActorMetadata
from amane.db.models import FacetKind
from amane.enums import ActorGender, SiteName
from amane.handlers.models import ActorScrapePayload
from tests.handlers.test_actor_identity_recheck import _actor, _Crawler, _Factory, _hot, _run

if TYPE_CHECKING:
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

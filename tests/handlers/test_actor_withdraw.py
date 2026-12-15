"""(fork) 站点被判不可信后, 回撤它此前写进演员档案的别名与字段 (台账 Q181 / PR 206 后续)."""

from __future__ import annotations

from typing import TYPE_CHECKING
from unittest.mock import AsyncMock

import pytest

from amane.aggregate.actor_identity import PriorVerdict, Resolution, SiteStatus
from amane.aggregate.actor_withdraw import plan_withdrawal
from amane.config import ActorScrapingConfig, HotSettings
from amane.crawlers.actor import ActorMetadata
from amane.db.models import FacetKind
from amane.enums import ActorField, ActorGender, SiteName
from amane.handlers.actor_scrape import ActorScrapeHandler
from amane.handlers.actor_withdraw import APPLIED_BY, untrusted_sites_of
from amane.handlers.models import ActorScrapePayload

from .test_actor_scrape import _FakeActorCrawler, _FakeFactory

if TYPE_CHECKING:
    from amane.db.repository import Repository

_WRONG = ActorMetadata(name="桃谷りり", aliases=["アンナ"], birthday="1999-01-01", height=150, overview="別人の紹介")


def _plan(**kw: object):
    base = {
        "display_name": "アンナ",
        "aliases": ["桃谷りり", "手動"],
        "field_sources": {"birthday": "minnano", "height": "gfriends"},
        "values": {"birthday": "1999-01-01", "height": 150},
        "untrusted_sites": {"minnano"},
        "snapshots": {"minnano": _WRONG, "gfriends": ActorMetadata(name="アンナ")},
        "order": ["minnano", "gfriends"],
        "locked": (),
    }
    return plan_withdrawal(**{**base, **kw})  # type: ignore[arg-type]


@pytest.mark.parametrize(
    ("kw", "aliases", "fields"),
    [
        pytest.param({}, ["桃谷りり"], ["birthday"], id="只撤不可信站出的别名与字段, 手工别名与别站字段不动"),
        pytest.param({"untrusted_sites": set()}, [], [], id="没有不可信的站"),
        pytest.param({"locked": {ActorField.ALIASES, ActorField.BIRTHDAY}}, [], [], id="锁定的别名与字段不动"),
        pytest.param(
            {"snapshots": {"minnano": _WRONG, "avbase": ActorMetadata(name="アンナ", aliases=["桃谷りり"])}},
            [],
            ["birthday"],
            id="还有可信的站列着这个别名就不撤别名",
        ),
        pytest.param({"aliases": ["アンナ"]}, [], ["birthday"], id="展示名本身不当别名撤"),
    ],
)
def test_plan_withdrawal(kw: dict[str, object], aliases: list[str], fields: list[str]) -> None:
    plan = _plan(**kw)
    assert [a.name for a in plan.aliases] == aliases
    assert [f.field for f in plan.fields] == fields


def test_plan_falls_back_to_trusted_site_or_clears() -> None:
    kept = {"gfriends": ActorMetadata(name="アンナ", birthday="2001-02-03")}
    plan = _plan(kept=kept)
    (item,) = plan.fields
    assert (item.new_value, item.new_site) == ("2001-02-03", "gfriends")
    (item,) = _plan().fields
    assert (item.new_value, item.new_site) == (None, None)
    gender = _plan(field_sources={"gender": "minnano"}, values={"gender": ActorGender.FEMALE})
    assert [(f.field, f.new_value) for f in gender.fields] == [("gender", "female")]


def test_untrusted_sites_of_uses_prior_verdict_for_absent_sites() -> None:
    resolution = Resolution(status={"minnano": SiteStatus.HELD, "javdb": SiteStatus.ACCEPTED})
    prior = {
        "javdb": PriorVerdict("held", "none", None),  # 本次在场: 以本次为准
        "wikipedia": PriorVerdict("held", "none", None),
        "avbase": PriorVerdict("accepted", "confirmed", None),
    }
    assert untrusted_sites_of(resolution, prior) == {"minnano", "wikipedia"}


async def _seed(repo: Repository) -> int:
    await repo.upsert_metadata(number="AN-1", actors=["アンナ"])
    actors, _ = await repo.list_facets(FacetKind.ACTOR)
    actor_id = next(a.id for a in actors if a.name == "アンナ")
    actor = await repo.get_actor(actor_id)
    assert actor is not None
    actor.gender = ActorGender.FEMALE
    actor.birthday = "1999-01-01"
    actor.overview = "別人の紹介"
    actor.field_sources = {"birthday": "minnano", "overview": "minnano", "gender": "gfriends"}
    actor.raw = {"minnano": _WRONG.model_dump()}
    await repo.save_actor(actor, aliases=["桃谷りり", "手動"])
    return actor_id


def _hot(*, withdraw: bool) -> HotSettings:
    return HotSettings(
        actor_scraping=ActorScrapingConfig(
            profile_sites=[SiteName.MINNANO],
            image_sites=[SiteName.GFRIENDS],
            download_images=False,
            withdraw_untrusted=withdraw,
        )
    )


@pytest.mark.asyncio(loop_scope="function")
@pytest.mark.parametrize("withdraw", [True, False])
async def test_scrape_withdraws_held_site_data_and_can_revert(repo: Repository, withdraw: bool) -> None:
    """アンナ: minnano 页面是别人 (没有作品证据, 主名不是展示名) → 未采用; 它此前写的别名 / 生日 / 简介撤回, 手工别名不动; 可按批次还原."""
    actor_id = await _seed(repo)
    factory = _FakeFactory(
        {
            "minnano": _FakeActorCrawler({"アンナ": _WRONG}),
            "gfriends": _FakeActorCrawler({"アンナ": ActorMetadata(name="アンナ")}),
        }
    )
    handler = ActorScrapeHandler(repo, factory, AsyncMock(), _hot(withdraw=withdraw), web_client=None)
    result = await handler.handle(ActorScrapePayload(actor_id=actor_id, use_cache=set()))
    assert result.success
    saved = await repo.get_actor(actor_id)
    assert saved is not None
    aliases = await repo.get_actor_aliases(actor_id)
    if not withdraw:
        assert "桃谷りり" in aliases
        assert saved.birthday == "1999-01-01"
        return
    assert aliases == ["手動"]
    assert saved.birthday is None
    assert saved.overview is None
    assert "minnano" not in saved.field_sources.values()
    assert saved.field_sources.get("gender") == "gfriends"  # 可信站的来源不动
    async with repo._session() as session:
        from sqlmodel import select

        from amane.db.models import ActorCorrection

        rows = (await session.exec(select(ActorCorrection))).all()
    assert {(r.kind, r.target) for r in rows} == {("alias", "桃谷りり"), ("field", "birthday"), ("field", "overview")}
    assert {r.applied_by for r in rows} == {APPLIED_BY}
    for batch in {r.batch_id for r in rows}:
        reverted = await repo.revert_actor_corrections(batch)
        assert reverted.skipped == []
    saved = await repo.get_actor(actor_id)
    assert saved is not None
    assert saved.birthday == "1999-01-01"
    assert saved.field_sources["birthday"] == "minnano"
    assert "桃谷りり" in await repo.get_actor_aliases(actor_id)

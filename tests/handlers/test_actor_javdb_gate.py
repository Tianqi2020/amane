"""javdb 按需 (``actor_scraping.javdb_mode``) 与演员资料多源表决的补充规则 (``aggregate/actor_vote.py``)."""

from __future__ import annotations

from pathlib import Path
from typing import TYPE_CHECKING
from unittest.mock import AsyncMock

import pytest

from amane.aggregate.actor_identity import LibraryValue, resolve_site_results
from amane.aggregate.actor_vote import minority_conflicts
from amane.config import ActorScrapingConfig, HotSettings
from amane.crawlers.actor import ActorMetadata
from amane.db.models import TaskType
from amane.enums import ActorGender, SiteName
from amane.handlers.actor_javdb_gate import (
    REASON_NO_AVATAR,
    REASON_NO_HIT,
    cancel_unneeded_followups,
    holds_javdb,
    javdb_reason,
)
from amane.handlers.actor_scrape import ActorScrapeHandler
from amane.handlers.models import ActorScrapePayload

from .test_actor_defer import _actor, _crawlers, _Factory, _Fake, _hot, _run

if TYPE_CHECKING:
    from amane.db.repository import Repository


def _meta(**kw: object) -> ActorMetadata:
    return ActorMetadata(name="Alice", **kw)  # type: ignore[arg-type]


def test_reason_needs_javdb_only_without_hit_or_avatar() -> None:
    avatar = _meta(image_urls=["https://img/a.jpg"])
    assert javdb_reason({SiteName.MINNANO: None}, ask=False, no_defer=False) == REASON_NO_HIT
    assert javdb_reason({SiteName.MINNANO: _meta()}, ask=False, no_defer=False) == REASON_NO_AVATAR
    assert javdb_reason({SiteName.MINNANO: _meta(), SiteName.WIKIPEDIA: avatar}, ask=False, no_defer=False) == (
        REASON_NO_AVATAR  # 头像只认 gfriends / minnano / avbase
    )
    assert javdb_reason({SiteName.GFRIENDS: avatar}, ask=False, no_defer=False) is None
    assert javdb_reason({SiteName.GFRIENDS: avatar}, ask=True, no_defer=False) is not None  # 手动重刮
    assert javdb_reason({SiteName.GFRIENDS: avatar}, ask=False, no_defer=True) is not None  # 补抓任务


def test_holds_javdb_only_in_on_demand_batch_runs() -> None:
    sites = [SiteName.MINNANO, SiteName.JAVDB]
    assert holds_javdb("on_demand", ask=False, no_defer=False, sites=sites)
    assert not holds_javdb("always", ask=False, no_defer=False, sites=sites)
    assert not holds_javdb("on_demand", ask=True, no_defer=False, sites=sites)
    assert not holds_javdb("on_demand", ask=False, no_defer=True, sites=sites)
    assert not holds_javdb("on_demand", ask=False, no_defer=False, sites=[SiteName.MINNANO])


def _resolve(results: dict[str, ActorMetadata], order: list[str], library: dict[str, LibraryValue] | None = None):
    return resolve_site_results(results, {}, display_name="Alice", order=order, library=library)


def test_body_and_birthday_ties_go_to_earlier_site() -> None:
    results = {
        "minnano": _meta(birthday="2000-01-01", hip=93),
        "av_league": _meta(birthday="2000-01-02", hip=88),
    }
    res = _resolve(results, ["minnano", "av_league"])
    assert res.votes["hip"].winner == 93 and res.votes["hip"].tiebreak == "priority"
    assert (
        res.votes["birthday"].winner == "2000-01-01" and res.votes["birthday"].tiebreak == "priority"
    )  # Q207: 生日平票也按来源顺序
    assert res.conflicts == []
    assert minority_conflicts(res) == []  # 平票后按顺序定的不再另记「少数来源差距过大」


@pytest.mark.parametrize(
    ("field", "sides", "stored", "expected"),
    [
        ("bust", (88, 83), 83, 83),  # 梨杏なつ 型: 库内值是同票的一方 -> 保留
        ("hip", (93, 88), 88, 88),  # 吉沢明歩 型: 同上, 且库内不是优先站的值
        ("waist", (56, 61), 65, None),  # 库内值不是任何一方 -> 转冲突待审, 不改值
    ],
)
def test_body_tie_respects_stored_value(field: str, sides: tuple[int, int], stored: int, expected: int | None) -> None:
    """库内值 (来源手填) 作为「库内」一票: 与同票一方同值时多数胜 (保留库内值与来源), 不是任何一方时卷进平票转冲突."""
    results = {"minnano": _meta(**{field: sides[0]}), "av_league": _meta(**{field: sides[1]})}
    res = _resolve(results, ["minnano", "av_league"], {field: LibraryValue(stored, "manual")})
    vote = res.votes[field]
    if expected is None:
        assert vote.conflict and vote.winner is None and "库内" in str(vote.candidates)
    else:
        assert vote.winner == expected and not vote.conflict
        assert vote.winner_site == "库内"  # 保留库内值: 调用方不写, 来源沿用库内原有的
    legacy = _resolve(results, ["minnano", "av_league"], {})  # 库内值来源是旧 NFO / 不明 (不进 library): 照来源顺序
    assert legacy.votes[field].tiebreak == "priority"


def test_more_sources_win_over_order() -> None:
    results = {
        "minnano": _meta(height=150),
        "av_league": _meta(height=160),
        "avbase": _meta(height=160),
    }
    res = _resolve(results, ["minnano", "av_league", "avbase"])
    assert res.votes["height"].winner == 160


def test_minority_far_from_winner_is_flagged() -> None:
    results = {
        "minnano": _meta(height=160, birthday="2000-01-01"),
        "av_league": _meta(height=161, birthday="2000-01-01"),
        "avbase": _meta(height=170, birthday="2003-05-05"),
    }
    res = _resolve(results, ["minnano", "av_league", "avbase"])
    assert {v.field for v in minority_conflicts(res)} == {"height", "birthday"}
    near = _resolve(
        {"minnano": _meta(height=160), "av_league": _meta(height=163), "x": _meta(height=160)},
        ["minnano", "av_league", "x"],
    )
    assert minority_conflicts(near) == []


def test_single_source_birthday_far_from_stored_becomes_conflict() -> None:
    one = {"minnano": _meta(birthday="1995-03-03")}
    near = _resolve(one, ["minnano"], {"birthday": LibraryValue("1995-09-09", "manual")})
    assert not near.votes["birthday"].conflict  # 差不到一年: 照常采用
    far = _resolve(one, ["minnano"], {"birthday": LibraryValue("1999-01-01", "manual")})
    assert far.votes["birthday"].conflict
    assert not _resolve(one, ["minnano"]).votes["birthday"].conflict  # 库内值不算票 (旧 NFO / 来源不明) 或库里没有


@pytest.mark.asyncio(loop_scope="function")
async def test_on_demand_skips_javdb_unless_needed_or_asked(repo: Repository, tmp_path: Path) -> None:
    actor_id = await _actor(repo, "Alice")
    javdb = _Fake(_meta(aliases=["中文别名"], gender=ActorGender.FEMALE))
    crawlers, _ = _crawlers(javdb)
    hot = _hot(javdb_mode="on_demand")
    handler = ActorScrapeHandler(repo, _Factory(crawlers), AsyncMock(), hot)

    batch = await _run(handler, ActorScrapePayload(actor_id=actor_id), hot, tmp_path)  # gfriends 给了头像
    assert batch.success
    assert javdb.calls == 0

    manual = await _run(handler, ActorScrapePayload(actor_id=actor_id, ask_javdb=True), hot, tmp_path)
    assert manual.success
    assert javdb.calls == 1
    assert "中文别名" in await repo.get_actor_aliases(actor_id)

    # javdb 已有旧快照: 批量再刮也不请求, 旧快照照常参与
    again = await _run(handler, ActorScrapePayload(actor_id=actor_id, use_cache=set()), hot, tmp_path)
    assert again.success
    assert javdb.calls == 1
    assert "中文别名" in await repo.get_actor_aliases(actor_id)


@pytest.mark.asyncio(loop_scope="function")
async def test_on_demand_asks_javdb_when_no_avatar(repo: Repository, tmp_path: Path) -> None:
    actor_id = await _actor(repo, "Bob")
    javdb = _Fake(_meta(aliases=["別名"]))
    crawlers, _ = _crawlers(javdb)
    crawlers["gfriends"] = _Fake(None)
    hot = _hot(javdb_mode="on_demand")
    handler = ActorScrapeHandler(repo, _Factory(crawlers), AsyncMock(), hot)
    result = await _run(handler, ActorScrapePayload(actor_id=actor_id), hot, tmp_path)
    assert result.success
    assert javdb.calls == 1  # minnano 命中但没头像, gfriends 没命中


@pytest.mark.asyncio(loop_scope="function")
async def test_startup_cleanup_cancels_followups_that_no_longer_qualify(repo: Repository) -> None:
    hot = HotSettings(actor_scraping=ActorScrapingConfig(javdb_mode="on_demand"))
    ok = await _actor(repo, "Carol")
    bad = await _actor(repo, "Dave")
    for actor_id, avatar in ((ok, False), (bad, True)):
        actor = await repo.get_actor(actor_id)
        assert actor is not None
        actor.raw = {"minnano": {"name": "x", "image_urls": ["u"] if avatar else []}}
        await repo.save_actor(actor)
        await repo.create_task(
            task_type=TaskType.ACTOR_SCRAPE, payload=ActorScrapePayload(actor_id=actor_id, no_defer=True)
        )
    done = await cancel_unneeded_followups(repo, hot)
    assert (done.kept, done.cancelled) == (1, 1)
    left = await repo.list_queued_deferred_actor_scrapes()
    assert [a for _, a in left] == [ok]
    off = await cancel_unneeded_followups(repo, HotSettings(actor_scraping=ActorScrapingConfig(javdb_mode="always")))
    assert off.cancelled == 0


@pytest.mark.parametrize(
    ("field", "sides"),
    [("height", (150, 165))],
)
def test_body_tie_with_a_big_gap_is_a_conflict(field: str, sides: tuple[int, int]) -> None:
    """身高同票差得太多不按顺序取, 记待审 (即使库内为空)."""
    res = _resolve(
        {"minnano": _meta(**{field: sides[0]}), "av_league": _meta(**{field: sides[1]})}, ["minnano", "av_league"]
    )
    assert [v.field for v in res.conflicts] == [field] and not res.tiebreaks


@pytest.mark.parametrize(("field", "sides"), [("hip", (92, 86)), ("waist", (92, 58)), ("hip", (108, 85))])
def test_measurement_tie_with_a_big_gap_is_settled_by_order(field: str, sides: tuple[int, int]) -> None:
    """(审计第三轮) 三围各站本来就写得不一样: 同票差得再多也按来源顺序定, 不请人看 (定法记在 ``settled``)."""
    res = _resolve(
        {"minnano": _meta(**{field: sides[0]}), "av_league": _meta(**{field: sides[1]})}, ["minnano", "av_league"]
    )
    assert not res.conflicts and res.votes[field].winner == sides[0] and res.votes[field].settled


def test_body_tie_within_the_gap_still_goes_by_order() -> None:
    res = _resolve({"minnano": _meta(hip=90), "av_league": _meta(hip=85)}, ["minnano", "av_league"])
    assert res.votes["hip"].winner == 90 and res.votes["hip"].tiebreak == "priority"


def test_stored_value_must_be_one_of_the_tied_values() -> None:
    """水野朝陽 hip 型: 88 是 1 票, 96 与 100 各 2 票并列第一; 库内 88 不是并列一方, 不能当作同票一方自动结案, 转冲突待审."""
    order = ["minnano", "javdb", "av_league", "gfriends", "avbase"]
    res = _resolve(
        {
            "minnano": _meta(hip=88),
            "javdb": _meta(hip=96),
            "av_league": _meta(hip=100),
            "gfriends": _meta(hip=96),
            "avbase": _meta(hip=100),
        },
        order,
    )
    vote = res.votes["hip"]
    assert vote.tiebreak == "priority" and set(vote.tied) == {"96", "100"}
    withlib = _resolve(
        {
            "minnano": _meta(hip=88),
            "javdb": _meta(hip=96),
            "av_league": _meta(hip=100),
            "gfriends": _meta(hip=96),
            "avbase": _meta(hip=100),
        },
        order,
        {"hip": LibraryValue(88, "manual")},
    )
    # 库内 88 与 minnano 同值: 88 得 2 票, 与 96 / 100 三方并列, 库内值卷在平票里 -> 冲突待审, 不改值
    assert withlib.votes["hip"].conflict and withlib.votes["hip"].winner is None
    # 库内是并列的一方: 保留库内值
    again = _resolve(
        {
            "minnano": _meta(hip=88),
            "javdb": _meta(hip=96),
            "av_league": _meta(hip=100),
            "gfriends": _meta(hip=96),
            "avbase": _meta(hip=100),
        },
        order,
        {"hip": LibraryValue(100, "manual")},
    )
    assert again.votes["hip"].winner == 100 and again.votes["hip"].winner_site == "库内"


@pytest.mark.asyncio(loop_scope="function")
async def test_only_sites_alone_narrows_requests_and_bypasses_javdb_on_demand(repo: Repository, tmp_path: Path) -> None:
    """B3: 站点失败重试 (只带 only_sites, 不带 no_defer) 也只请求点名的站; javdb 按需模式下被点名的 javdb 照样请求, 没点名的站只用快照."""
    actor_id = await _actor(repo, "Alice")
    javdb = _Fake(_meta(aliases=["中文别名"], gender=ActorGender.FEMALE))
    crawlers, minnano = _crawlers(javdb)
    gfriends = crawlers["gfriends"]
    hot = _hot(javdb_mode="on_demand")
    handler = ActorScrapeHandler(repo, _Factory(crawlers), AsyncMock(), hot)

    retry = await _run(handler, ActorScrapePayload(actor_id=actor_id, only_sites=["javdb"]), hot, tmp_path)
    assert retry.success
    assert (javdb.calls, minnano.calls, gfriends.calls) == (1, 0, 0)  # 只请求了点名的 javdb
    assert "中文别名" in await repo.get_actor_aliases(actor_id)

    # 点名别的站时, 按需模式下的 javdb 不被顺带请求
    other = await _run(handler, ActorScrapePayload(actor_id=actor_id, only_sites=["minnano"]), hot, tmp_path)
    assert other.success
    assert (javdb.calls, minnano.calls, gfriends.calls) == (1, 1, 0)

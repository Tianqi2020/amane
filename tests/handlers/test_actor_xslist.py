"""(fork) 演员刮削里的 xslist: 放到最后请求、编号来自 stash-box 链接; 演员规则只给挑中的人联网取, 没取成不算做完. 名字全是编的."""

from __future__ import annotations

from collections.abc import Iterable
from datetime import UTC, datetime
from typing import TYPE_CHECKING, Any
from unittest.mock import AsyncMock

import pytest

from amane.config import ActorScrapingConfig, HotSettings
from amane.crawlers.actor import ActorFetcher, ActorMetadata
from amane.crawlers.actor.base import known_site_ids
from amane.db.models import TaskType
from amane.enums import ActorGender, SiteName
from amane.handlers.actor_scrape import ActorScrapeHandler, rule_fetch_unfinished, xslist_id_of
from amane.handlers.facet_rule_rerun import FacetRuleRerun
from amane.handlers.models import ActorScrapePayload
from amane.lineage.rule_changes import RULE_CHANGES, RuleChange
from amane.net.errors import FailureReason, SourceError

from .test_facet_rule_rerun import _actor, _run_actors, lineage

if TYPE_CHECKING:
    from amane.db.repository import Repository
    from amane.lineage.store import LineageStore

__all__ = ["lineage"]

_SITES = [SiteName.JAVSTASH, SiteName.STASHDB, SiteName.XSLIST]
_FETCH = [str(s) for s in _SITES]


class _Crawler:
    def __init__(self, meta: ActorMetadata | None = None, *, fail: bool = False, missing: str | None = None) -> None:
        self.meta = meta
        self.fail = fail
        self.missing = missing
        self.ids: list[str | None] = []

    def not_configured_reason(self) -> str | None:
        return self.missing

    async def fetch(self, name: str) -> ActorMetadata | None:
        self.ids.append((known_site_ids.get() or {}).get("xslist"))
        if self.fail:
            raise SourceError(FailureReason.NETWORK, detail="scripted")
        return self.meta


class _Xslist(_Crawler):
    fill_only = True


class _Factory:
    def __init__(self, crawlers: dict[str, ActorFetcher]) -> None:
        self._crawlers = crawlers

    async def get_actor_crawlers(self, names: Iterable[str]) -> dict[str, ActorFetcher]:
        return {n: self._crawlers[n] for n in names if n in self._crawlers}


def _linked(number: str | None, **fields: Any) -> ActorMetadata:
    ids = {"xslist": f"https://xslist.org/en/model/{number}.html"} if number else {}
    return ActorMetadata(name="虚构演员", gender=ActorGender.FEMALE, provider_ids=ids, **fields)


def _handler(repo: Repository, crawlers: dict[str, Any]) -> ActorScrapeHandler:
    hot = HotSettings(
        actor_scraping=ActorScrapingConfig(
            profile_sites=_SITES, image_sites=[], download_images=False, cache_max_age_days=0
        )
    )
    return ActorScrapeHandler(repo, _Factory(crawlers), AsyncMock(), hot, web_client=None)


async def _female(repo: Repository, name: str = "虚构演员", raw: dict[str, Any] | None = None) -> int:
    actor_id = await _actor(repo, name, at=datetime(2020, 1, 1, tzinfo=UTC))
    await repo.update_actor(actor_id, gender=ActorGender.FEMALE, raw=raw if raw is not None else {})
    return actor_id


def _rule_payload(actor_id: int) -> ActorScrapePayload:
    return ActorScrapePayload(
        actor_id=actor_id,
        only_sites=_FETCH,
        refresh_sites=_FETCH,
        rule_fetch=_FETCH,
        no_organize=True,
    )


@pytest.mark.parametrize(
    ("known", "javstash", "stashdb", "manual", "expected"),
    [
        (None, "1", None, None, "1"),
        ("2", "1", None, None, "2"),
        (None, "1", "1", None, "1"),
        ("1", "1", "3", None, None),
        ("1", "1", "3", "7", "7"),
        (None, None, None, None, None),
    ],
)
def test_which_page_number_is_used(
    known: str | None, javstash: str | None, stashdb: str | None, manual: str | None, expected: str | None
) -> None:
    results = {SiteName.JAVSTASH: _linked(javstash), SiteName.STASHDB: _linked(stashdb)}
    assert xslist_id_of(known, results, manual) == expected


@pytest.mark.asyncio
async def test_the_link_found_in_this_run_is_used_in_this_run(repo: Repository) -> None:
    actor_id = await _female(repo)
    xslist = _Xslist(ActorMetadata(name="虚构演员", birthday="1990-02-03", height=160))
    handler = _handler(repo, {"javstash": _Crawler(_linked("42")), "stashdb": _Crawler(), "xslist": xslist})
    assert (await handler.handle(ActorScrapePayload(actor_id=actor_id))).success
    assert xslist.ids == ["42"]
    saved = await repo.get_actor(actor_id)
    assert saved is not None and (saved.birthday, saved.height) == ("1990-02-03", 160)


@pytest.mark.asyncio
async def test_without_a_page_number_the_site_is_not_asked(repo: Repository) -> None:
    actor_id = await _female(repo)
    xslist = _Xslist(ActorMetadata(name="虚构演员"))
    handler = _handler(repo, {"javstash": _Crawler(_linked(None)), "stashdb": _Crawler(), "xslist": xslist})
    assert (await handler.handle(_rule_payload(actor_id))).success  # 没有链接也算按规则处理过
    assert xslist.ids == []


@pytest.mark.asyncio
async def test_stored_snapshots_of_other_sites_still_count_and_stored_xslist_only_fills(repo: Repository) -> None:
    """规则任务只请求三个站, 别的站的库内快照照样合并; 只读快照的 xslist 仍然只填空."""
    actor_id = await _female(
        repo, raw={"minnano": {"name": "虚构演员", "waist": 61}, "xslist": {"name": "虚构演员", "height": 150}}
    )
    await repo.update_actor(actor_id, height=170)
    handler = _handler(repo, {"javstash": _Crawler(_linked(None, hip=90)), "stashdb": _Crawler()})
    payload = ActorScrapePayload(actor_id=actor_id, only_sites=["javstash"])
    assert (await handler.handle(payload)).success
    saved = await repo.get_actor(actor_id)
    assert saved is not None and (saved.waist, saved.hip, saved.height) == (61, 90, 170)
    assert set(saved.raw) >= {"minnano", "xslist", "javstash"}


@pytest.mark.parametrize(
    "crawlers",
    [
        {"javstash": _Crawler(_linked("42")), "stashdb": _Crawler(), "xslist": _Xslist(fail=True)},
        {"javstash": _Crawler(fail=True), "stashdb": _Crawler(), "xslist": _Xslist()},
        {"javstash": _Crawler(missing="没填密钥"), "stashdb": _Crawler(), "xslist": _Xslist()},
    ],
    ids=["存档取不到", "stash 超时", "stash 缺密钥"],
)
@pytest.mark.asyncio
async def test_a_site_that_could_not_be_read_leaves_the_actor_unprocessed(
    repo: Repository, crawlers: dict[str, Any]
) -> None:
    actor_id = await _female(repo)
    before = await repo.get_actor(actor_id)
    result = await _handler(repo, crawlers).handle(_rule_payload(actor_id))
    after = await repo.get_actor(actor_id)
    assert not result.success and result.error and result.keep_followups
    assert before is not None and after is not None and after.last_scraped_at == before.last_scraped_at
    if result.retry is not None:  # 补做时带上 xslist: 首次可能因为没拿到编号没请求它
        assert result.retry.payload is not None and "xslist" in result.retry.payload["only_sites"]
        assert result.retry.payload["rule_fetch"] == _FETCH


def test_only_request_failures_keep_a_rule_task_unfinished() -> None:
    assert rule_fetch_unfinished([], [SiteName.JAVSTASH], []) is None
    assert rule_fetch_unfinished(_FETCH, [SiteName.STASHDB], []) is None


def _rule(rule_id: str, *, fetch: tuple[str, ...] = ()) -> RuleChange:
    return RuleChange(
        id=rule_id,
        title="t",
        effective_at=datetime(2026, 12, 26, tzinfo=UTC),
        commit="",
        subject="actor",
        rerun_task=TaskType.ACTOR_SCRAPE,
        affected_only=True,
        fetch=fetch,
    )


def test_fetch_defaults_to_nothing_and_needs_a_narrowed_actor_registration() -> None:
    assert [c.id for c in RULE_CHANGES if c.fetch] == ["PRNNN-xslist-archive"]
    for bad in ({"affected_only": False}, {"subject": "movie"}):
        with pytest.raises(ValueError, match="fetch"):
            RuleChange(
                **{
                    "id": "x",
                    "title": "t",
                    "effective_at": datetime(2026, 12, 26, tzinfo=UTC),
                    "commit": "",
                    "subject": "actor",
                    "rerun_task": TaskType.ACTOR_SCRAPE,
                    "affected_only": True,
                    "fetch": ("xslist",),
                    **bad,
                }
            )


@pytest.mark.asyncio
async def test_only_actresses_with_missing_fields_are_fetched_online_and_only_once(
    repo: Repository, lineage: LineageStore
) -> None:
    raw = {"minnano": {"name": "甲"}}
    missing = await _female(repo, "虚构甲", raw)
    full = await _female(repo, "虚构乙", raw)
    await repo.update_actor(full, birthday="1990-01-01", height=160, bust=80, waist=60, hip=85, cup="C")
    male = await _actor(repo, "虚构丙", at=datetime(2020, 1, 1, tzinfo=UTC))
    await repo.update_actor(male, gender=ActorGender.MALE)
    changes = (_rule("PRNNN-xslist-archive", fetch=tuple(_FETCH)),)

    group = await FacetRuleRerun(repo, lambda: lineage, changes).queue()
    assert group is not None
    [task] = await repo.find_tasks(group_id=group)
    assert task.payload["actor_id"] == missing and not task.payload.get("offline")
    assert task.payload["only_sites"] == task.payload["refresh_sites"] == task.payload["rule_fetch"] == _FETCH
    await _run_actors(repo, group, set())
    assert await FacetRuleRerun(repo, lambda: lineage, changes).queue() is None  # 下次启动不再排


@pytest.mark.asyncio
async def test_a_registration_without_fetch_stays_offline(repo: Repository, lineage: LineageStore) -> None:
    actor_id = await _female(repo, "虚构甲", {"minnano": {"name": "甲"}})
    rerun = FacetRuleRerun(repo, lambda: lineage, (_rule("A9"),))
    step = await rerun._queue_actors(["A9"], [actor_id])
    [task] = await repo.find_tasks(group_id=step.group_id)
    assert task.payload["offline"] is True and not task.payload.get("rule_fetch")
    assert not task.payload.get("only_sites") and not task.payload.get("refresh_sites")

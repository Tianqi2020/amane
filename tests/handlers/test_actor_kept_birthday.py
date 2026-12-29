"""(fork) 库里留着的占位生日: 表决没有改动它时降精度; 有站当确切日期给出、锁定或人工定过的不动."""

from __future__ import annotations

from typing import TYPE_CHECKING

import pytest

from amane.aggregate.actor_basis import KIND_MANUAL, KIND_MULTI, basis_key, encode_basis
from amane.aggregate.actor_identity import LibraryValue
from amane.aggregate.birthday_precision import KIND_MONTH_DAY, PlaceholderEntry, PlaceholderTable, table_from_entries
from amane.crawlers.actor import ActorMetadata
from amane.db.models import Actor
from amane.enums import ActorField, ActorGender, SiteName
from amane.handlers.actor_kept_birthday import kept_birthday_of, with_kept_birthday
from amane.handlers.models import ActorScrapePayload
from tests.handlers.test_actor_identity_recheck import _actor, _Crawler, _Factory, _hot, _run

if TYPE_CHECKING:
    from amane.db.repository import Repository

_DAY = "1994-11-30"
_BASIS = basis_key("birthday")
_FLAGGED = ("minnano", "javdatabase", "javstash", "avbase")
_TABLE = PlaceholderTable(
    month_days={site: frozenset({"11-30"}) for site in _FLAGGED}, days={"sougouwiki": frozenset({"30"})}
)


@pytest.mark.parametrize(
    ("birthday", "sources", "given", "locked", "expected"),
    [
        (_DAY, {"birthday": "javstash"}, {"javstash": _DAY, "avbase": "2002-12-10"}, [], "1994-00-00"),
        (_DAY, {"birthday": "sougouwiki"}, {"sougouwiki": _DAY}, [], "1994-11-00"),
        (_DAY, {"birthday": "sougouwiki"}, {"sougouwiki": _DAY, "minnano": _DAY}, [], "1994-00-00"),
        (_DAY, {"birthday": "avbase"}, {"minnano": None}, [], "1994-00-00"),
        (_DAY, {"birthday": "javstash"}, {"javstash": _DAY, "local_nfo": _DAY}, [], "1994-00-00"),
        (
            _DAY,
            {"birthday": "javstash", _BASIS: encode_basis(KIND_MULTI, "javstash", _DAY, 3)},
            {"javstash": _DAY},
            [],
            "1994-00-00",
        ),
        (_DAY, {"birthday": "javstash"}, {"javstash": _DAY, "stashdb": _DAY}, [], _DAY),
        (_DAY, {"birthday": "stashdb"}, {}, [], _DAY),
        (_DAY, {}, {}, [], _DAY),
        (_DAY, {"birthday": "javstash"}, {"javstash": _DAY}, ["birthday"], _DAY),
        (_DAY, {"birthday": "manual"}, {"javstash": _DAY}, [], _DAY),
        (
            _DAY,
            {"birthday": "javstash", _BASIS: encode_basis(KIND_MANUAL, "javstash", _DAY)},
            {"javstash": _DAY},
            [],
            _DAY,
        ),
        ("1994-05-06", {"birthday": "javstash"}, {"javstash": "1994-05-06"}, [], "1994-05-06"),
        ("1994-00-00", {"birthday": "javstash"}, {"javstash": _DAY}, [], "1994-00-00"),
        ("不是日期", {"birthday": "javstash"}, {"javstash": "不是日期"}, [], "不是日期"),
        (None, {}, {"javstash": _DAY}, [], None),
        ("1995-01-01", {"birthday": "tmdb"}, {"tmdb": "1995-01-01"}, [], "1995-00-00"),
        ("1995-01-01", {"birthday": "tmdb"}, {"tmdb": "1995-01-01", "av_league": "1995-01-01"}, [], "1995-01-01"),
        ("1995-01-01", {"birthday": "manual"}, {"tmdb": "1995-01-01"}, [], "1995-01-01"),
        (
            "1970-12-31",
            {"birthday": "javdatabase"},
            {"javdatabase": "1970-12-31", "minnano": "1971-01-01"},
            [],
            "1971-00-00",
        ),
    ],
    ids=[
        "只有占位站给出",
        "只有日是占位",
        "两种占位取低的精度",
        "没有站再给出按当初来源",
        "旧 NFO 不算有站给出",
        "多源一致但都是占位",
        "有站当确切日期给出",
        "来源没有占位写法",
        "来源不明",
        "锁定",
        "手填",
        "待审里确认保留",
        "不是占位日期",
        "已经只有年份",
        "读不出的写法",
        "没有生日",
        "单一来源的 1 月 1 日",
        "两个来源的 1 月 1 日",
        "手填的 1 月 1 日",
        "早一天的 1 月 1 日",
    ],
)
def test_kept_birthday(
    birthday: str | None, sources: dict[str, str], given: dict[str, str | None], locked: list[str], expected: str | None
) -> None:
    actor = Actor(name="山田花子", birthday=birthday, field_sources=sources, locked_fields=locked)
    pages: dict[str, ActorMetadata | None] = {site: ActorMetadata(birthday=value) for site, value in given.items()}
    assert kept_birthday_of(actor, {**pages, "wikidata": None}, _TABLE) == expected


def test_no_placeholder_table_keeps_the_value() -> None:
    actor = Actor(name="山田花子", birthday=_DAY, field_sources={"birthday": "javstash"})
    assert kept_birthday_of(actor, {"javstash": ActorMetadata(birthday=_DAY)}, table_from_entries([])) == _DAY


def test_vote_values_only_replace_an_existing_birthday() -> None:
    height = LibraryValue(160, "minnano")
    assert with_kept_birthday({"height": height}, "1994-00-00") == {"height": height}
    values = with_kept_birthday({"birthday": LibraryValue(_DAY, "javstash"), "height": height}, "1994-00-00")
    assert values == {"birthday": LibraryValue("1994-00-00", "javstash"), "height": height}


@pytest.mark.asyncio(loop_scope="function")
@pytest.mark.parametrize("other", ["2002-12-10", None], ids=["单一来源差一年以上留待审", "没有能计票的生日"])
async def test_offline_pass_demotes_the_stored_placeholder(repo: Repository, other: str | None) -> None:
    """表决不改动库内值 (给占位生日的站没有作品佐证, 不计票) 时, 库里的 11-30 只留年份; 再算一遍不变."""
    actor_id = await _actor(repo, "山田花子", "KB-001", gender=ActorGender.FEMALE)
    sites = (SiteName.MINNANO, SiteName.AVBASE)
    pages = {
        "minnano": ActorMetadata(name="山田花子", birthday=_DAY),
        "avbase": ActorMetadata(name="山田花子", birthday=other, film_numbers=["KB-001"]),
    }
    hot = _hot(*sites)
    await _run(repo, _Factory({s: _Crawler(m) for s, m in pages.items()}), hot, ActorScrapePayload(actor_id=actor_id))
    async with repo._write_session() as session:  # 旧规则留下的样子: 占位日期当成确切日期
        actor = await session.get(Actor, actor_id)
        assert actor is not None
        actor.birthday = _DAY
        actor.field_sources = {**(actor.field_sources or {}), "birthday": "minnano"}
        session.add(actor)
        await session.commit()
    await repo.replace_birthday_placeholders([PlaceholderEntry("minnano", KIND_MONTH_DAY, "11-30", 40, 400, 1.0)])
    for _ in range(2):
        await _run(repo, _Factory({}), hot, ActorScrapePayload(actor_id=actor_id, offline=True))
        saved = await repo.get_actor(actor_id)
        assert saved is not None and saved.birthday == "1994-00-00"
        assert ActorField.BIRTHDAY not in (saved.locked_fields or [])

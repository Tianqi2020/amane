"""演员刮削的身份核对 (台账 Q108): 同名异人被挡住、改名作品连续不被拆开、独立来源冲突转待审."""

from __future__ import annotations

from collections.abc import Iterable, Mapping
from pathlib import Path
from typing import TYPE_CHECKING
from unittest.mock import AsyncMock

import pytest
from sqlmodel import col, select

from amane.aggregate.actor_basis import parse_basis
from amane.aggregate.actor_identity import LibraryValue, library_values
from amane.config import ActorScrapingConfig, HotSettings
from amane.crawlers.actor import ActorFetcher, ActorMetadata
from amane.db.models import (
    ActorCorrection,
    ActorFieldReviewKind,
    ActorFieldReviewStatus,
    FacetDedupSource,
    FacetDedupStatus,
    FacetKind,
)
from amane.db.repo_types import FacetGroupDraft
from amane.db.repos import ActorFieldReviewDraft
from amane.enums import ActorGender, SiteName
from amane.handlers.actor_scrape import ActorScrapeHandler
from amane.handlers.models import ActorScrapePayload

if TYPE_CHECKING:
    from amane.db.repository import Repository

pytestmark = pytest.mark.asyncio(loop_scope="function")


class _Crawler:
    def __init__(self, meta: ActorMetadata | None):
        self._meta = meta

    async def fetch(self, name: str) -> ActorMetadata | None:
        return self._meta


class _Factory:
    def __init__(self, crawlers: dict[str, ActorFetcher]):
        self._crawlers = crawlers

    async def get_actor_crawlers(self, names: Iterable[str]) -> dict[str, ActorFetcher]:
        return {n: self._crawlers[n] for n in names if n in self._crawlers}


def _hot(*sites: SiteName) -> HotSettings:
    return HotSettings(
        actor_scraping=ActorScrapingConfig(
            profile_sites=list(sites),
            image_sites=[],
            download_images=False,
            javdb_mode="always",
        )
    )


async def _actor_with_films(repo: Repository, name: str, numbers: list[str], library_source: str | None = None) -> int:
    for number in numbers:
        await repo.upsert_metadata(number=number, actors=[name], release="2020-03-01")
    actors, _ = await repo.list_facets(FacetKind.ACTOR)
    actor = await repo.get_actor(next(a.id for a in actors if a.name == name and a.id is not None))
    assert actor is not None and actor.id is not None
    actor.gender = ActorGender.FEMALE
    actor.birthday = "1987-12-25"
    if library_source is not None:
        actor.field_sources = {"birthday": library_source}
    await repo.save_actor(actor)
    return actor.id


async def _scrape(repo: Repository, actor_id: int, sites: Mapping[SiteName, ActorMetadata | None]) -> None:
    factory = _Factory({str(site): _Crawler(meta) for site, meta in sites.items()})
    handler = ActorScrapeHandler(repo, factory, AsyncMock(), _hot(*sites), web_client=None)
    result = await handler.handle(ActorScrapePayload(actor_id=actor_id, use_cache=set()))
    assert result.success, result.error


async def test_same_name_other_person_is_blocked(repo: Repository) -> None:
    """minnano 查到的是别人 (作品零重合): 资料与别名都不进库, 库内的生日保留."""
    actor_id = await _actor_with_films(repo, "つぼみ", ["AAA-001", "AAA-002", "AAA-003"])
    for number in (
        "ZZZ-001",
        "ZZZ-002",
    ):  # (用户 12-21) 页面作品在库里, 官方名单 (2 人收录, 完整) 署的是另一位演员: 冲突片
        await repo.upsert_metadata(
            number=number,
            actors=["他人甲", "他人乙"],
            release="2020-03-01",
            raw={
                "dmm": {
                    "title": "対決 2人収録",
                    "actors": [{"name": n, "gender": "female"} for n in ("他人甲", "他人乙")],
                }
            },
        )
    foreign = ActorMetadata(
        name="真希瀬るな",
        aliases=["吉瀬晴美", "小林涼子"],
        birthday="1993-11-11",
        height=150,
        film_numbers=["ZZZ-001", "ZZZ-002"],
        films_complete=True,
        films_oldest="2019-01-01",
    )
    await _scrape(repo, actor_id, {SiteName.MINNANO: foreign})

    actor = await repo.get_actor(actor_id)
    assert actor is not None
    assert actor.birthday == "1987-12-25" and actor.height is None
    assert await repo.get_actor_aliases(actor_id) == []
    assert actor.raw["minnano"]["birthday"] == "1993-11-11"  # 原始结果原样保留
    records = {r.site: r for r in await repo.list_actor_identity_records(actor_id)}
    assert records["minnano"].status == "foreign" and records["minnano"].evidence == "foreign"
    assert records["minnano"].listed_films == 2 and records["minnano"].common_films == 0
    assert (
        records["minnano"].detail["films_in_window"] == 3 and records["minnano"].detail["films_oldest"] == "2019-01-01"
    )


@pytest.mark.parametrize(
    ("old", "new"),
    [
        ("宇野みれい", "東雲みれい"),
        ("山岸あや花", "逢花"),
        ("百田光希", "稀"),
        ("大槻ゆりか", "神乃るな"),
        ("澤北杏南", "沢北あんな"),
        ("日菜々はのん", "白雪ひなの"),
        ("日向なつ", "ひなたなつ"),
    ],
)
async def test_rename_with_continuous_works_is_adopted(repo: Repository, old: str, new: str) -> None:
    actor_id = await _actor_with_films(repo, old, ["AAA-001", "AAA-002", "AAA-003"])
    renamed = ActorMetadata(name=new, aliases=[old], birthday="1999-05-05", film_numbers=["AAA-002", "QQQ-9"])
    wiki = ActorMetadata(name=old, birthday="1999-04-04")
    await _scrape(repo, actor_id, {SiteName.MINNANO: renamed, SiteName.WIKIPEDIA: wiki})

    actor = await repo.get_actor(actor_id)
    assert actor is not None
    assert new in await repo.get_actor_aliases(actor_id)
    assert actor.birthday == "1999-05-05"
    assert await repo.list_actor_field_reviews(actor_id=actor_id) == []
    actors, _ = await repo.list_facets(FacetKind.ACTOR)
    assert [a.name for a in actors] == [old]


async def test_two_independent_groups_in_conflict_keep_stored_value_and_leave_a_review(repo: Repository) -> None:
    # 库内生日来源是手填 (算「库内」一票): 与两个站各差很多, 库内值卷进平票, 不让来源覆盖, 转待审
    actor_id = await _actor_with_films(repo, "Alice", ["AAA-001"], library_source="manual")
    a = ActorMetadata(name="Alice", birthday="1993-11-11", aliases=["a-only"])
    b = ActorMetadata(name="Alice", birthday="1990-02-02")
    await _scrape(repo, actor_id, {SiteName.MINNANO: a, SiteName.AV_LEAGUE: b})

    actor = await repo.get_actor(actor_id)
    assert actor is not None and actor.birthday == "1987-12-25"
    (review,) = await repo.list_actor_field_reviews(actor_id=actor_id)
    assert review.field == "birthday" and review.kind is ActorFieldReviewKind.CONFLICT
    assert review.status is ActorFieldReviewStatus.PENDING and review.kept_value == "1987-12-25"
    assert review.candidates == {"1993-11-11": ["minnano"], "1990-02-02": ["av_league"], "1987-12-25": ["库内"]}

    # (用户定过的值任何时候都不自动改) 下一次两个来源一致了: 库里值仍不动, 待审行留着并写明新证据.
    await _scrape(
        repo, actor_id, {SiteName.MINNANO: a, SiteName.AV_LEAGUE: ActorMetadata(name="Alice", birthday="1993-11-11")}
    )
    (review,) = await repo.list_actor_field_reviews(actor_id=actor_id)
    assert review.status is ActorFieldReviewStatus.PENDING and review.kept_value == "1987-12-25"
    assert "用户定的" in review.reason and review.candidates["1993-11-11"] == ["minnano", "av_league"]
    saved = await repo.get_actor(actor_id)
    assert saved is not None and saved.birthday == "1987-12-25"


async def test_copying_sites_do_not_outvote_an_independent_source(repo: Repository) -> None:
    """avbase 与 wikipedia 一致只算一票 (且都是低可信档), minnano 是高可信档: 采用 minnano; 低档落败的值记成已结案 (有依据、能撤销), 不进待审 (用户 12-19)."""
    actor_id = await _actor_with_films(repo, "Alice", ["AAA-001"])
    await _scrape(
        repo,
        actor_id,
        {
            SiteName.MINNANO: ActorMetadata(name="Alice", birthday="1993-11-11"),
            SiteName.AVBASE: ActorMetadata(name="Alice", birthday="1990-02-02"),
            SiteName.WIKIPEDIA: ActorMetadata(name="Alice", birthday="1990-02-02"),
        },
    )
    actor = await repo.get_actor(actor_id)
    assert actor is not None and actor.birthday == "1993-11-11"
    (review,) = await repo.list_actor_field_reviews(actor_id=actor_id)
    assert (review.field, review.status, review.resolution) == (
        "birthday",
        ActorFieldReviewStatus.RESOLVED,
        "auto_majority",
    )
    assert review.kept_value == "1993-11-11" and "1990-02-02" in review.candidates


async def test_outvoted_height_ten_cm_away_goes_to_review(repo: Repository) -> None:
    """(fork, Q587) 值照多数取, 但落败的身高差 10 厘米以上: 进待审 (清单 B-18), 不记成已结案."""
    actor_id = await _actor_with_films(repo, "Alice", ["AAA-001"])
    pages = {
        SiteName.MINNANO: ActorMetadata(name="Alice", height=158),
        SiteName.AV_LEAGUE: ActorMetadata(name="Alice", height=158),
        SiteName.JAVDB: ActorMetadata(name="Alice", height=170),
    }
    await _scrape(repo, actor_id, pages)
    actor = await repo.get_actor(actor_id)
    assert actor is not None and actor.height == 158
    (review,) = await repo.list_actor_field_reviews(actor_id=actor_id)
    assert (review.field, review.status, review.resolution) == ("height", ActorFieldReviewStatus.PENDING, None)
    assert set(review.candidates) == {"158", "170"}


async def test_body_data_tie_is_adopted_by_source_order_and_recorded_resolved(repo: Repository) -> None:
    """身体数据票数相同: 不进待审, 按资料来源顺序采用优先站的值, 记一行已结案 (auto_priority) 保留各方候选; 生日平票同样按来源顺序 (Q207)."""
    actor_id = await _actor_with_films(repo, "Alice", ["AAA-001"])
    await _scrape(
        repo,
        actor_id,
        {
            SiteName.MINNANO: ActorMetadata(name="Alice", hip=92, birthday="1993-11-11"),
            SiteName.JAVDB: ActorMetadata(name="Alice", hip=88, birthday="1990-02-02"),
        },
    )
    actor = await repo.get_actor(actor_id)
    assert actor is not None and actor.hip == 92 and actor.field_sources["hip"] == "minnano"
    assert actor.birthday == "1993-11-11"  # 生日平票 (库内值来源不明, 不算票): 按来源顺序取 minnano
    reviews = {r.field: r for r in await repo.list_actor_field_reviews(actor_id=actor_id)}
    assert reviews["birthday"].status is ActorFieldReviewStatus.RESOLVED
    hip = reviews["hip"]
    assert (hip.status, hip.resolution) == (ActorFieldReviewStatus.RESOLVED, "auto_priority")
    assert hip.candidates == {"92": ["minnano"], "88": ["javdb"]} and hip.kept_value == 92
    # 再刮一次候选没变: 已结案的行不重开
    await _scrape(
        repo,
        actor_id,
        {
            SiteName.MINNANO: ActorMetadata(name="Alice", hip=92, birthday="1993-11-11"),
            SiteName.JAVDB: ActorMetadata(name="Alice", hip=88, birthday="1990-02-02"),
        },
    )
    again = {r.field: r for r in await repo.list_actor_field_reviews(actor_id=actor_id)}
    assert again["hip"].status is ActorFieldReviewStatus.RESOLVED


async def test_user_kept_body_tie_is_not_overwritten_by_source_order(repo: Repository) -> None:
    """用户对平票字段点过「保留」(kept) 且候选没变: 再刮不拿平票胜者覆盖库里现值, 行也不重开."""
    actor_id = await _actor_with_films(repo, "Alice", ["AAA-001"])
    sites = {
        SiteName.MINNANO: ActorMetadata(name="Alice", hip=92),
        SiteName.JAVDB: ActorMetadata(name="Alice", hip=88),
    }
    await _scrape(repo, actor_id, sites)
    row = next(r for r in await repo.list_actor_field_reviews(actor_id=actor_id) if r.field == "hip")
    async with repo._write_session() as session:  # 模拟用户结案为「保留」, 库里现值是人工定的 77
        db_row = await session.get(type(row), row.id)
        assert db_row is not None
        db_row.resolution = "kept"
        session.add(db_row)
        await session.commit()
    actor = await repo.get_actor(actor_id)
    assert actor is not None
    actor.hip = 77
    await repo.save_actor(actor)
    await _scrape(repo, actor_id, sites)
    after = await repo.get_actor(actor_id)
    assert after is not None and after.hip == 77
    again = next(r for r in await repo.list_actor_field_reviews(actor_id=actor_id) if r.field == "hip")
    assert (again.status, again.resolution) == (ActorFieldReviewStatus.RESOLVED, "kept")


async def test_suspect_source_is_recorded(repo: Repository) -> None:
    actor_id = await _actor_with_films(repo, "つぼみ", ["AAA-001"])
    await _scrape(
        repo,
        actor_id,
        {
            SiteName.MINNANO: ActorMetadata(name="真希瀬るな", aliases=["吉瀬晴美"], birthday="1993-11-11"),
            SiteName.AVBASE: ActorMetadata(name="つぼみ", birthday="1987-12-25"),
            SiteName.WIKIPEDIA: ActorMetadata(name="つぼみ", birthday="1987-12-25", aliases=["蕾"]),
        },
    )
    assert await repo.get_actor_aliases(actor_id) == ["蕾"]
    (review,) = await repo.list_actor_field_reviews(actor_id=actor_id)
    assert review.field == "source:minnano" and review.kind is ActorFieldReviewKind.SUSPECT  # 判疑似错人的第一轮不分档


async def test_unvouched_source_is_recorded_and_not_used(repo: Repository) -> None:
    """Q181: 页面主名没有佐证、又没有作品证据的站: 写一行 unverified 待审, 原因来自判定, 资料与别名都不进库."""
    actor_id = await _actor_with_films(repo, "アンナ", ["AAA-001"])
    await _scrape(
        repo,
        actor_id,
        {
            SiteName.MINNANO: ActorMetadata(name="桃谷りり", aliases=["ももたにりり"], birthplace="大阪府"),
            SiteName.AVBASE: ActorMetadata(name="アンナ"),
        },
    )
    actor = await repo.get_actor(actor_id)
    assert actor is not None and actor.birthplace is None
    assert await repo.get_actor_aliases(actor_id) == []
    (review,) = await repo.list_actor_field_reviews(actor_id=actor_id)
    assert review.field == "source:minnano" and review.kind is ActorFieldReviewKind.UNVERIFIED
    assert "页面主名不是这个演员, 页面名字里没有展示名" in review.reason
    assert (
        review.status is ActorFieldReviewStatus.RESOLVED and review.resolution == "auto_no_evidence"
    )  # (fork) 没证据不请人看
    assert actor.raw is not None and actor.raw["minnano"]["name"] == "桃谷りり"


async def test_recorders_with_stale_snapshots_still_count(repo: Repository) -> None:
    """Q181 复审: 三个错配站上次一起记录了别名 桃谷りり, 快照之后带了 _stale (那次没取到): 它们仍算记录者, 别名不能替它们作证."""
    actor_id = await _actor_with_films(repo, "アンナ", ["AAA-001"])
    await repo.add_actor_alias(actor_id, "桃谷りり")
    actor = await repo.get_actor(actor_id)
    assert actor is not None
    stale = {"at": "2026-12-10T00:00:00+00:00", "tried_at": "2026-12-10T00:00:00+00:00", "reason": "timeout"}
    actor.raw = {
        site: {"name": "桃谷りり", "fetched_at": "2026-12-01T00:00:00+00:00", "_stale": stale}
        for site in ("minnano", "javdb", "sougouwiki")
    }
    await repo.save_actor(actor)
    wrong = ActorMetadata(name="桃谷りり", birthplace="大阪府", birthday="1995-07-29")
    await _scrape(
        repo,
        actor_id,
        {
            SiteName.MINNANO: wrong,
            SiteName.JAVDB: wrong,
            SiteName.SOUGOUWIKI: wrong,
            SiteName.AVBASE: ActorMetadata(name="アンナ"),
        },
    )
    saved = await repo.get_actor(actor_id)
    assert saved is not None
    assert (saved.birthplace, saved.birthday) == (None, "1987-12-25")
    reviews = await repo.list_actor_field_reviews(actor_id=actor_id)
    assert sorted(r.field for r in reviews if r.kind is ActorFieldReviewKind.UNVERIFIED) == [
        "source:javdb",
        "source:minnano",
        "source:sougouwiki",
    ]


async def test_absent_recorder_keeps_vouching_across_absences(repo: Repository) -> None:
    """记录了别名的锚 (wikipedia, 叫展示名) 之后两次都不在场: 靠留着的上次判定继续作证, minnano 的同名页照常采用."""
    actor_id = await _actor_with_films(repo, "杏野アンナ", ["AAA-001"])
    renamed = ActorMetadata(name="桃谷りり", birthplace="大阪府")
    await _scrape(
        repo,
        actor_id,
        {SiteName.MINNANO: renamed, SiteName.WIKIPEDIA: ActorMetadata(name="杏野アンナ", aliases=["桃谷りり"])},
    )
    assert "桃谷りり" in await repo.get_actor_aliases(actor_id)
    for _ in range(2):
        await _scrape(repo, actor_id, {SiteName.MINNANO: renamed})
        saved = await repo.get_actor(actor_id)
        assert saved is not None and saved.birthplace == "大阪府"
        assert await repo.list_actor_field_reviews(actor_id=actor_id) == []
        records = {r.site: r.status for r in await repo.list_actor_identity_records(actor_id)}
        assert records == {"minnano": "accepted", "wikipedia": "accepted"}


@pytest.mark.parametrize(
    ("field", "minnano", "javdb", "library"),
    [("birthday", "1993-11-11", "1990-02-02", "1975-05-05"), ("hip", 93, 88, 70)],
)
async def test_old_kept_row_is_not_reopened_by_the_library_candidate(
    repo: Repository, field: str, minnano: object, javdb: object, library: object
) -> None:
    """本改动前用户结案 (kept) 的待审行 (候选只有各站的取值): 之后库内值 (手填来源) 与候选都不同, 候选里多出「库内」一项,
    指纹不变, 行不重开, 库内值不被覆盖."""
    actor_id = await _actor_with_films(repo, "Alice", ["AAA-001"])
    sites = {
        SiteName.MINNANO: ActorMetadata.model_validate({"name": "Alice", field: minnano}),
        SiteName.JAVDB: ActorMetadata.model_validate({"name": "Alice", field: javdb}),
    }
    await _scrape(repo, actor_id, sites)  # 库内值来源不明不算票: 平票按来源顺序, 记已结案行 (候选只有两站)
    row = next(r for r in await repo.list_actor_field_reviews(actor_id=actor_id) if r.field == field)
    async with repo._write_session() as session:  # 模拟用户结案为「保留」
        db_row = await session.get(type(row), row.id)
        assert db_row is not None
        db_row.resolution = "kept"
        session.add(db_row)
        await session.commit()
    actor = await repo.get_actor(actor_id)
    assert actor is not None
    setattr(actor, field, library)
    actor.field_sources = {**(actor.field_sources or {}), field: "manual"}
    await repo.save_actor(actor)
    await _scrape(repo, actor_id, sites)
    after = await repo.get_actor(actor_id)
    assert after is not None and getattr(after, field) == library
    again = next(r for r in await repo.list_actor_field_reviews(actor_id=actor_id) if r.field == field)
    assert (again.status, again.resolution) == (ActorFieldReviewStatus.RESOLVED, "kept")
    assert again.fingerprint == row.fingerprint


async def _set_actor(
    repo: Repository, actor_id: int, source: str | None = "manual", **values: int | str | None
) -> None:
    """设置库内值; ``source`` 是它在 ``field_sources`` 里的来源 (Q207: 手填 / 真实站点才算「库内」一票, 旧 NFO 与没有来源的不算)."""
    actor = await repo.get_actor(actor_id)
    assert actor is not None
    for key, value in values.items():
        setattr(actor, key, value)
        if source is not None:
            actor.field_sources = {**(actor.field_sources or {}), key: source}
    await repo.save_actor(actor)


async def test_single_source_birthday_far_from_stored_is_kept_and_names_the_stored_value(repo: Repository) -> None:
    """只有一个独立来源给了生日、与库内差一年以上 (库内值手填, 算一票): 库内值保留, 待审行候选里带「库内」 (不跟任何开关)."""
    actor_id = await _actor_with_films(repo, "Alice", ["AAA-001"], library_source="manual")
    await _scrape(repo, actor_id, {SiteName.MINNANO: ActorMetadata(name="Alice", birthday="1993-11-11")})
    actor = await repo.get_actor(actor_id)
    assert actor is not None and actor.birthday == "1987-12-25"
    (review,) = await repo.list_actor_field_reviews(actor_id=actor_id)
    assert review.field == "birthday" and review.status is ActorFieldReviewStatus.PENDING
    assert review.candidates["1987-12-25"] == ["库内"] and review.candidates["1993-11-11"] == ["minnano"]


@pytest.mark.parametrize("source", ["local_nfo", None])
async def test_single_source_birthday_overrides_stored_value_from_legacy_nfo_or_unknown(
    repo: Repository, source: str | None
) -> None:
    """Q207 用户更正: 库内生日来源是旧 NFO 或查不出来源时不算一票, 不触发「单一来源不覆盖」的保护, 照常按表决结果写."""
    actor_id = await _actor_with_films(repo, "Alice", ["AAA-001"], library_source=source)
    await _scrape(repo, actor_id, {SiteName.MINNANO: ActorMetadata(name="Alice", birthday="1993-11-11")})
    actor = await repo.get_actor(actor_id)
    assert actor is not None and actor.birthday == "1993-11-11"
    assert await repo.list_actor_field_reviews(actor_id=actor_id) == []


async def test_body_tie_keeps_stored_value_when_it_is_one_side(repo: Repository) -> None:
    """库内值 (手填) 与 javdb 同值: 库内一票加 javdb 一票胜过 minnano, 不改值也不改来源."""
    actor_id = await _actor_with_films(repo, "Alice", ["AAA-001"])
    await _set_actor(repo, actor_id, hip=88)
    sites: dict[SiteName, ActorMetadata | None] = {
        SiteName.MINNANO: ActorMetadata(name="Alice", hip=93),
        SiteName.JAVDB: ActorMetadata(name="Alice", hip=88),
    }
    await _scrape(repo, actor_id, sites)
    actor = await repo.get_actor(actor_id)
    assert actor is not None and actor.hip == 88 and actor.field_sources["hip"] == "manual"
    assert [r.field for r in await repo.list_actor_field_reviews(actor_id=actor_id)] == []


async def test_body_tie_with_stored_value_on_neither_side_stays_pending(repo: Repository) -> None:
    actor_id = await _actor_with_films(repo, "Alice", ["AAA-001"])
    await _set_actor(repo, actor_id, waist=65)
    sites: dict[SiteName, ActorMetadata | None] = {
        SiteName.MINNANO: ActorMetadata(name="Alice", waist=56),
        SiteName.JAVDB: ActorMetadata(name="Alice", waist=61),
    }
    await _scrape(repo, actor_id, sites)
    actor = await repo.get_actor(actor_id)
    assert actor is not None and actor.waist == 65  # (fork) 库内是手填值: 按来源顺序定的结论也不改它
    (review,) = await repo.list_actor_field_reviews(actor_id=actor_id)
    assert review.field == "waist" and review.status is ActorFieldReviewStatus.PENDING


async def test_body_tie_does_not_override_a_user_resolved_row(repo: Repository) -> None:
    """用户已结案 (保留库内现值) 且候选没变: 平票不按来源顺序取值."""
    actor_id = await _actor_with_films(repo, "Alice", ["AAA-001"])
    sites: dict[SiteName, ActorMetadata | None] = {
        SiteName.MINNANO: ActorMetadata(name="Alice", bust=88),
        SiteName.JAVDB: ActorMetadata(name="Alice", bust=83),
    }
    # 库内没有 bust: 第一次刮削按来源顺序取 93 (自动行); 改成「用户已处理」的待审行再刮一次
    await repo.replace_actor_field_reviews(
        actor_id,
        [
            ActorFieldReviewDraft(
                field="bust",
                kind=ActorFieldReviewKind.CONFLICT,
                candidates={"88": ["minnano"], "83": ["javdb"]},
                kept_value=None,
                reason="x",
            )
        ],
    )
    (row,) = await repo.list_actor_field_reviews(actor_id=actor_id)
    assert row.id is not None
    await repo.resolve_actor_field_review(row.id)
    await _scrape(repo, actor_id, sites)
    actor = await repo.get_actor(actor_id)
    assert actor is not None and actor.bust is None
    (after,) = await repo.list_actor_field_reviews(actor_id=actor_id)
    assert after.status is ActorFieldReviewStatus.RESOLVED and after.resolution == "kept"


# --- Q207 (用户 12-18): 库里已有的值经过核对才算一票; 新值只有一个来源又差一年以上转人工审 ---


async def test_agreeing_sources_record_a_basis_and_the_value_then_counts_as_a_vote(repo: Repository) -> None:
    actor_id = await _actor_with_films(repo, "Alice", ["AAA-001"])
    agree = {
        SiteName.MINNANO: ActorMetadata(name="Alice", birthday="1990-02-02"),
        SiteName.AV_LEAGUE: ActorMetadata(name="Alice", birthday="1990-02-02"),
    }
    await _scrape(repo, actor_id, agree)
    actor = await repo.get_actor(actor_id)
    assert actor is not None and actor.birthday == "1990-02-02"
    assert "birthday#basis" in actor.field_sources  # 多源核对采用
    # 之后只有 javdb 一个来源给了差很多的生日: 库内值 (核对过, 算一票) 与它 1 : 1 平票, 不让来源覆盖, 转待审
    await _scrape(repo, actor_id, {SiteName.JAVDB: ActorMetadata(name="Alice", birthday="1995-05-05")})
    after = await repo.get_actor(actor_id)
    assert after is not None and after.birthday == "1990-02-02"
    (review,) = await repo.list_actor_field_reviews(actor_id=actor_id)
    assert review.field == "birthday" and review.status is ActorFieldReviewStatus.PENDING


async def test_single_source_value_far_from_the_library_one_goes_to_review(repo: Repository) -> None:
    """(fork) 库内生日只有单一来源 (javdb, 低可信) 支持, 可信度更高的站单独给出差一年以上的值: 不自动换, 转人工 (用户 12-16 单源差一年转审)."""
    actor_id = await _actor_with_films(repo, "Alice", ["AAA-001"], library_source="javdb")
    await _scrape(repo, actor_id, {SiteName.MINNANO: ActorMetadata(name="Alice", birthday="1993-11-11")})
    actor = await repo.get_actor(actor_id)
    assert actor is not None and actor.birthday == "1987-12-25"
    (review,) = await repo.list_actor_field_reviews(actor_id=actor_id)
    assert review.field == "birthday" and review.status is ActorFieldReviewStatus.PENDING


async def test_single_source_value_is_replaced_by_a_near_new_value_or_by_two_agreeing_sources(
    repo: Repository,
) -> None:
    actor_id = await _actor_with_films(repo, "Alice", ["AAA-001"], library_source="javdb")
    await _scrape(repo, actor_id, {SiteName.MINNANO: ActorMetadata(name="Alice", birthday="1988-03-03")})
    actor = await repo.get_actor(actor_id)
    assert actor is not None and actor.birthday == "1988-03-03"  # 差不到一年: 小修正
    assert await repo.list_actor_field_reviews(actor_id=actor_id) == []
    both = {
        SiteName.MINNANO: ActorMetadata(name="Alice", birthday="1993-11-11"),
        SiteName.AV_LEAGUE: ActorMetadata(name="Alice", birthday="1993-11-11"),
    }
    await _scrape(repo, actor_id, both)
    actor = await repo.get_actor(actor_id)
    assert actor is not None and actor.birthday == "1993-11-11" and "birthday#basis" in actor.field_sources
    assert await repo.list_actor_field_reviews(actor_id=actor_id) == []


async def test_user_keeping_the_library_value_makes_it_count_as_a_vote(repo: Repository) -> None:
    """待审里点「保留库里现值」= 人工审定: 记依据, 之后这个值算一票 (单一新来源与它平票, 差得多就不覆盖).

    两边取同一档的来源: 档次不同时直接按档次自动定, 不再进待审."""
    actor_id = await _actor_with_films(repo, "Alice", ["AAA-001"], library_source="av_league")
    await _scrape(repo, actor_id, {SiteName.MINNANO: ActorMetadata(name="Alice", birthday="1993-11-11")})
    (review,) = await repo.list_actor_field_reviews(actor_id=actor_id)
    assert review.id is not None
    await repo.resolve_actor_field_review(review.id)
    actor = await repo.get_actor(actor_id)
    assert actor is not None
    assert parse_basis(actor.field_sources["birthday#basis"]) == ("manual", "av_league", "1987-12-25")
    assert library_values({"birthday": actor.birthday}, actor.field_sources) == {
        "birthday": LibraryValue("1987-12-25", "av_league")
    }


async def test_tie_and_year_only_make_one_birthday_review_and_nothing_is_lost(repo: Repository) -> None:
    """minnano 1990-05-05 与 av_league 1991-05-05 (同档平票, 又只差年份): 同一字段只出一条待审草稿, 不撞唯一约束,
    生日 / 第二层的身份记录 / 审核行都写进库, 另一个年份记在理由里."""
    actor_id = await _actor_with_films(repo, "Alice", ["AAA-001"])
    await _scrape(
        repo,
        actor_id,
        {
            SiteName.MINNANO: ActorMetadata(name="Alice", birthday="1990-05-05"),
            SiteName.AV_LEAGUE: ActorMetadata(name="Alice", birthday="1991-05-05"),
        },
    )
    actor = await repo.get_actor(actor_id)
    assert actor is not None and actor.birthday == "1990-05-05"
    (review,) = await repo.list_actor_field_reviews(actor_id=actor_id)
    assert review.field == "birthday" and "1991-05-05" in review.reason
    assert {r.site for r in await repo.list_actor_identity_records(actor_id)} == {"minnano", "av_league"}


async def test_replace_field_reviews_tolerates_two_drafts_for_one_field(repo: Repository) -> None:
    """仓库层兜底: 同一字段的两条草稿后一条改同一行, 不撞唯一约束."""
    actor_id = await _actor_with_films(repo, "Bob", ["AAA-001"])
    first = ActorFieldReviewDraft("birthday", ActorFieldReviewKind.CONFLICT, {"1990-01-01": ["minnano"]}, None, "甲")
    second = ActorFieldReviewDraft("birthday", ActorFieldReviewKind.CONFLICT, {"1991-01-01": ["javdb"]}, None, "乙")
    await repo.replace_actor_field_reviews(actor_id, [first, second])
    (row,) = await repo.list_actor_field_reviews(actor_id=actor_id)
    assert row.reason == "乙"


@pytest.mark.parametrize(
    ("site", "gender"),
    [
        ("sougouwiki_film", ActorGender.FEMALE),
        ("avbase", ActorGender.UNKNOWN),  # 男女都收的站列了她, 不算性别依据
    ],
)
async def test_female_only_wiki_cast_settles_an_unknown_gender(
    repo: Repository, site: str, gender: ActorGender
) -> None:
    """没有 DMM 编号、官方出演者栏也空: 只收女演员的站在她的影片出演栏列了她, 判女并记影片侧依据; 别人的页面 (主名不同) 给的性别不用."""
    cast: dict[str, object] = {"actors": [{"name": "甲野花", "gender": "unknown"}]}
    await repo.upsert_metadata(number="GD-1", actors=["甲野花"], release="2015-12-10", raw={site: cast})
    actors, _ = await repo.list_facets(FacetKind.ACTOR)
    actor_id = next(a.id for a in actors if a.name == "甲野花" and a.id is not None)
    await _scrape(
        repo,
        actor_id,
        {
            SiteName.AVBASE: ActorMetadata(name="甲野花", film_numbers=["GD-1"], films_complete=True),
            SiteName.WIKIPEDIA: ActorMetadata(
                name="乙野花", aliases=["甲野花"], gender=ActorGender.FEMALE, birthday="2001-08-12"
            ),
            SiteName.MINNANO: ActorMetadata(name="甲野花", height=158),
        },
    )
    actor = await repo.get_actor(actor_id)
    assert actor is not None
    assert actor.gender is gender and actor.birthday is None and actor.height == 158
    assert actor.field_sources.get("gender") == ("film_side:female_only_cast" if gender is ActorGender.FEMALE else None)


@pytest.mark.parametrize(
    ("landed", "expected"),
    [
        (True, ["https://img.example/a.jpg", "https://img.example/b.jpg"]),
        (
            False,
            [
                "https://img.example/a.jpg",
                "https://javstash.org/images/1",
                "https://cdn.stashdb.org/images/2",
                "https://img.example/b.jpg",
            ],
        ),
    ],
    ids=["已有图: 不下 stash-box 的图", "前面的图都没下到: 照常下"],
)
async def test_stashbox_images_are_fetched_only_without_another_avatar(
    repo: Repository, landed: bool, expected: list[str]
) -> None:
    """stash-box 的图与查询共用每分钟 60 次的额度: 有头像的演员不为它们多发请求, 网址仍留在候选里."""
    actor_id = await _actor_with_films(repo, "甲野花", ["GD-1"])
    urls = [
        "https://img.example/a.jpg",
        "https://javstash.org/images/1",
        "https://cdn.stashdb.org/images/2",
        "https://img.example/b.jpg",
    ]
    meta = ActorMetadata(name="甲野花", film_numbers=["GD-1"], films_complete=True, image_urls=urls)
    store = AsyncMock()
    store.acquire.return_value = Path("a.jpg") if landed else None
    hot = _hot(SiteName.AVBASE)
    hot = hot.model_copy(update={"actor_scraping": hot.actor_scraping.model_copy(update={"download_images": True})})
    handler = ActorScrapeHandler(
        repo, _Factory({str(SiteName.AVBASE): _Crawler(meta)}), store, hot, web_client=AsyncMock()
    )
    result = await handler.handle(ActorScrapePayload(actor_id=actor_id, use_cache=set()))
    assert result.success, result.error
    assert [call.args[0] for call in store.acquire.await_args_list] == expected
    actor = await repo.get_actor(actor_id)
    assert actor is not None and actor.image_urls == urls


async def test_name_only_pages_keep_backing_the_stored_id(repo: Repository) -> None:
    """(fork) javstash / stashdb 只凭名字采用 (编号不写), 现值由它们给出: 核对过作品的页给了别的账号也不换."""
    numbers = ["AAA-001", "AAA-002", "AAA-003"]
    actor_id = await _actor_with_films(repo, "白坂有以", numbers)
    actor = await repo.get_actor(actor_id)
    assert actor is not None
    actor.provider_ids = {"twitter": "stored_one"}
    await repo.save_actor(actor)
    confirmed = ActorMetadata(
        name="白坂有以",
        film_numbers=numbers,
        films_complete=True,
        films_oldest="2019-01-01",
        provider_ids={"twitter": "new_one"},
    )
    name_only = ActorMetadata(name="白坂有以", provider_ids={"twitter": "https://x.com/stored_one"})
    await _scrape(
        repo, actor_id, {SiteName.MINNANO: confirmed, SiteName.JAVSTASH: name_only, SiteName.STASHDB: name_only}
    )
    after = await repo.get_actor(actor_id)
    assert after is not None and after.provider_ids["twitter"] == "stored_one"


@pytest.mark.parametrize("merged", [True, False])
async def test_id_brought_by_a_merge_survives_the_other_page_link(repo: Repository, merged: bool) -> None:
    """(fork, Q319) 并进来的实体经作品核对的资料页带来的编号算本人的: 库里链着的是另一页 (只凭名字采用) 也不撤;
    没有合并来历的同样情形照撤 (AAA 芹奈りく / 芹那りく)."""
    numbers = ["AAA-001", "AAA-002", "AAA-003"]
    other = ["BBB-001", "BBB-002", "BBB-003"]
    actor_id = await _actor_with_films(repo, "甲野花", numbers)

    def confirmed(name: str, films: list[str]) -> ActorMetadata:
        return ActorMetadata(name=name, film_numbers=films, films_complete=True, films_oldest="2019-01-01")

    name_only = ActorMetadata(
        name="甲野花",
        provider_ids={"av_league": "33729"},
        source_url="https://www.av-league.com/actress/33729.html",
    )
    if merged:
        source_id = await _actor_with_films(repo, "甲埜花", other)
        page = confirmed("甲埜花", other).model_copy(
            update={
                "provider_ids": {"av_league": "35393"},
                "source_url": "https://www.av-league.com/actress/35393.html",
            }
        )
        await _scrape(repo, source_id, {SiteName.AV_LEAGUE: page})
    actor = await repo.get_actor(actor_id)
    assert actor is not None
    actor.source_urls = {"av_league": "https://www.av-league.com/actress/33729.html"}
    actor.provider_ids = {} if merged else {"av_league": "35393"}
    await repo.save_actor(actor)
    if merged:
        draft = FacetGroupDraft(
            kind=FacetKind.ACTOR,
            names=["甲野花", "甲埜花"],
            suggested_canonical="甲野花",
            confidence=None,
            reason="",
            source=FacetDedupSource.SITE_ID,
        )
        assert await repo.merge_facet_group(
            FacetKind.ACTOR, ["甲野花", "甲埜花"], "甲野花", review=(draft, FacetDedupStatus.AUTO_MERGED)
        )
        after_merge = await repo.get_actor(actor_id)
        assert after_merge is not None and after_merge.provider_ids["av_league"] == "35393"

    await _scrape(repo, actor_id, {SiteName.MINNANO: confirmed("甲野花", numbers), SiteName.AV_LEAGUE: name_only})

    after = await repo.get_actor(actor_id)
    assert after is not None
    assert after.provider_ids.get("av_league") == ("35393" if merged else None)
    async with repo._session() as session:
        removals = (
            await session.exec(
                select(ActorCorrection).where(
                    col(ActorCorrection.kind) == "provider_id", col(ActorCorrection.target) == "av_league"
                )
            )
        ).all()
    assert len(removals) == (0 if merged else 1)

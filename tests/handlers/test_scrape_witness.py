"""用户文件的证据经 ScrapeHandler: MOON-003 (总集编 vs 单体片) 的三种情形、held 的库值处理、被排除快照的保留."""

from __future__ import annotations

from typing import TYPE_CHECKING, Any

import pytest

from amane.aggregate.reconcile import DifferenceReason
from amane.aggregate.stale import current_sources
from amane.config import HotSettings, NfoImportConfig
from amane.db.models import IdentityReviewStatus
from amane.db.repo_types import WriteMode
from amane.handlers import ScrapeHandler, ScrapePayload
from amane.handlers.identity import identity_gate
from amane.parsing import ContentType
from tests.aggregate.moon_data import NUMBER, lunatics, with_extras, yonaka
from tests.handlers.test_source_identity import Crawler, Factory

if TYPE_CHECKING:
    from pathlib import Path

    from amane.db.repository import Repository
    from amane.media import ResourceStore

SITES = ["dmm", "r18dev", "javlibrary", "javbus", "javdb"]
NFO = f"""<?xml version="1.0" encoding="UTF-8"?>
<movie><num>{NUMBER}</num><title>{yonaka().title}</title><runtime>147</runtime><premiered>2021-12-10</premiered>
<actor><name>松本いちか</name></actor></movie>
"""


def _hot(*, auto_nfo: bool = False) -> HotSettings:
    hot = HotSettings(nfo_import=NfoImportConfig(auto_on_scrape=auto_nfo, order_fields=[]))
    hot.scraping.content_routes[ContentType.CENSORED] = list(SITES)
    return hot


def _handler(repo: Repository, store: ResourceStore, data: dict[str, Any], hot: HotSettings | None = None):
    return ScrapeHandler(
        repo=repo,
        factory=Factory({site: Crawler(meta) for site, meta in data.items()}),
        resource_store=store,
        pipeline_config=hot or _hot(),
        adjudicator=None,
    )


def _all_sites() -> dict[str, Any]:
    fat = lunatics(series="LUNATICSシリーズ", release_physical="2023-07-14")
    return {
        "dmm": with_extras(fat, "dmm"),
        "r18dev": with_extras(fat, "r18dev"),
        "javlibrary": with_extras(yonaka(), "javlibrary"),
        "javbus": with_extras(yonaka(), "javbus"),
        "javdb": with_extras(yonaka(), "javdb"),
    }


async def _bound_file(repo: Repository, tmp_path: Path, *, minutes: float = 147, nfo: str | None = NFO) -> int:
    """绑定到条目的文件 + 文件旁的旧 NFO; 条目里已有一份被总集编污染的旧值 (release 取自 dmm, 没锁)."""
    video = tmp_path / NUMBER / f"{NUMBER}.mp4"
    video.parent.mkdir()
    video.write_bytes(b"")
    if nfo is not None:
        (video.parent / f"{NUMBER}.nfo").write_text(nfo, encoding="utf-8")
    meta = await repo.upsert_metadata(
        number=NUMBER,
        content_type=ContentType.CENSORED,
        release="2023-07-14",
        release_digital="2023-07-14",
        scores={"dmm": 9.34},
        external_ids={"dmm": "moon00003"},
        source_urls={"dmm": "http://dmm/moon00003"},
        field_sources={"release": "dmm"},
        raw={"dmm": lunatics().model_dump(), "r18dev": lunatics().model_dump()},
    )
    media = await repo.create_media_file(library_id=1, path=str(video), duration=minutes * 60, metadata_id=meta.id)
    assert media.id is not None
    return media.id


def _by_number() -> ScrapePayload:
    return ScrapePayload(number=NUMBER, content_type=ContentType.CENSORED, use_cache=set())


@pytest.mark.asyncio
async def test_moon003_rescrape_by_number_uses_file_evidence_and_keeps_snapshots(
    repo: Repository, resource_store: ResourceStore, tmp_path: Path
) -> None:
    """情形 1: 三个聚合站站在旧 NFO 一边, 文件 147 分 vs 总集编 2317 分: dmm / r18dev 排除, release 不再取到 2023-07-14."""
    media_id = await _bound_file(repo, tmp_path)

    result = await _handler(repo, resource_store, _all_sites()).handle(_by_number())

    assert result.success and result.result is not None
    assert {e.site for e in result.result.excluded_sources} == {"dmm", "r18dev"}
    assert result.result.witness is not None and result.result.witness.decision == "file"
    meta = await repo.get_metadata_by_number(NUMBER)
    assert meta is not None
    assert meta.release == "2021-12-10" and meta.release_digital is None
    assert meta.series is None
    assert set(meta.scores) == {"javlibrary", "javbus", "javdb"}
    assert set(meta.external_ids) == {"javlibrary", "javbus", "javdb"}
    assert not any("dmm" in url or "r18dev" in url for url in [*meta.poster_urls, *meta.thumb_urls])
    # 快照保留并打标, 证据读取跳过它们.
    assert meta.raw["dmm"]["_identity"]["state"] == "excluded"
    assert set(current_sources(meta.raw)) == {"javlibrary", "javbus", "javdb"}
    # 文件时长印证: 没有待审, 不挡整理.
    review = await repo.get_identity_review_by_media(media_id)
    assert review is None


@pytest.mark.asyncio
async def test_moon003_only_cache_falls_back_to_old_nfo_values(
    repo: Repository, resource_store: ResourceStore, tmp_path: Path
) -> None:
    """情形 2: 只剩 dmm / r18dev (缓存); 文件 147 分足以排除, 没有站可取的字段回退到旧 NFO 值, 来源记 local_nfo."""
    await _bound_file(repo, tmp_path)
    data = {k: v for k, v in _all_sites().items() if k in ("dmm", "r18dev")}

    result = await _handler(repo, resource_store, data).handle(_by_number())

    assert result.success and result.result is not None
    assert {e.site for e in result.result.excluded_sources} == {"dmm", "r18dev"}
    meta = await repo.get_metadata_by_number(NUMBER)
    assert meta is not None
    assert meta.release == "2021-12-10" and meta.title == yonaka().title and meta.runtime == 147
    assert meta.actors == ["松本いちか"]
    assert meta.field_sources["release"] == "local_nfo" and meta.field_sources["title"] == "local_nfo"
    assert result.result.witness is not None and result.result.witness.filled["release"] == "local_nfo"
    assert meta.scores == {} and meta.external_ids == {}


@pytest.mark.asyncio
async def test_moon003_only_old_nfo_is_undecided_held_and_blocks_organize(
    repo: Repository, resource_store: ResourceStore, tmp_path: Path
) -> None:
    """情形 3: 没有文件时长 (读不到)、没有确认, 只有旧 NFO: 定不下 -> 不排除, held 的站不供值, 出 witness_conflict 待审并挡住整理."""
    media_id = await _bound_file(repo, tmp_path)
    await repo.update_media_file(media_id, duration=None)
    data = {k: v for k, v in _all_sites().items() if k in ("dmm", "r18dev")}

    result = await _handler(repo, resource_store, data).handle(_by_number())

    assert result.success and result.result is not None
    assert result.result.excluded_sources == []
    assert {e.site for e in result.result.held_sources} == {"dmm", "r18dev"}
    assert result.result.witness is not None and result.result.witness.decision == "held"
    meta = await repo.get_metadata_by_number(NUMBER)
    assert meta is not None
    # 库里原值来自对立站 (release 取自 dmm) -> 改用旧 NFO 的值; 对立站给的评分 / 外部 ID / 链接不再留.
    assert meta.release == "2021-12-10" and meta.field_sources["release"] == "local_nfo"
    assert meta.scores == {} and meta.external_ids == {} and meta.source_urls == {}
    # 快照留着 (held 标记), 不当证据.
    assert meta.raw["dmm"]["_identity"]["state"] == "held"
    assert current_sources(meta.raw) == {}
    review = await repo.get_identity_review_by_media(media_id)
    assert review is not None and review.status is IdentityReviewStatus.PENDING
    assert review.difference_reasons == [str(DifferenceReason.WITNESS_CONFLICT)]
    assert {row["site"] for row in review.differences} == {"dmm", "r18dev"}
    media = await repo.get_media_file(media_id=media_id)
    assert media is not None and await identity_gate(repo, media) is not None


@pytest.mark.asyncio
async def test_held_keeps_prior_values_that_did_not_come_from_the_opposing_sites(
    repo: Repository, resource_store: ResourceStore, tmp_path: Path
) -> None:
    media_id = await _bound_file(repo, tmp_path)
    await repo.update_media_file(media_id, duration=None)
    await repo.upsert_metadata(
        NUMBER,
        plot="用户补的简介",
        series="某系列",
        field_sources={"release": "dmm", "plot": "javdb", "series": "javdb"},
    )
    data = {k: v for k, v in _all_sites().items() if k in ("dmm", "r18dev")}

    await _handler(repo, resource_store, data).handle(_by_number())

    meta = await repo.get_metadata_by_number(NUMBER)
    assert meta is not None
    assert meta.plot == "用户补的简介" and meta.series == "某系列"  # 不来自对立站: 保留, 不清空
    assert meta.release == "2021-12-10"  # 来自对立站 dmm: 改用旧 NFO


@pytest.mark.asyncio
async def test_votes_without_file_duration_override_but_keep_a_witness_override_review(
    repo: Repository, resource_store: ResourceStore, tmp_path: Path
) -> None:
    media_id = await _bound_file(repo, tmp_path)
    await repo.update_media_file(media_id, duration=None)

    result = await _handler(repo, resource_store, _all_sites()).handle(_by_number())

    assert result.result is not None and result.result.witness is not None
    assert result.result.witness.decision == "vote"
    assert {e.site for e in result.result.excluded_sources} == {"dmm", "r18dev"}
    review = await repo.get_identity_review_by_media(media_id)
    assert review is not None and review.status is IdentityReviewStatus.PENDING
    assert review.difference_reasons == [str(DifferenceReason.WITNESS_OVERRIDE)]


@pytest.mark.asyncio
async def test_plain_rescrape_without_conflict_clears_the_witness_review(
    repo: Repository, resource_store: ResourceStore, tmp_path: Path
) -> None:
    media_id = await _bound_file(repo, tmp_path)
    await repo.update_media_file(media_id, duration=None)
    data = {k: v for k, v in _all_sites().items() if k in ("dmm", "r18dev")}
    await _handler(repo, resource_store, data).handle(_by_number())
    assert (await repo.get_identity_review_by_media(media_id)) is not None

    # 这次站点给对了 (dmm 拿到实体版): 没有对立站, 待审自动清掉.
    right = {site: with_extras(yonaka(), site) for site in ("dmm", "r18dev")}
    await _handler(repo, resource_store, right).handle(_by_number())

    review = await repo.get_identity_review_by_media(media_id)
    assert review is not None and review.status is IdentityReviewStatus.RESOLVED
    meta = await repo.get_metadata_by_number(NUMBER)
    assert meta is not None and "_identity" not in meta.raw["dmm"] and meta.release == "2021-12-10"


@pytest.mark.asyncio
async def test_choosing_the_old_nfo_counts_as_user_strength(
    repo: Repository, resource_store: ResourceStore, tmp_path: Path
) -> None:
    """MOON-003 的实际情形: 判为 NO、用户在待审上选了「是旧 NFO 那部」-> 用户强度, 不需要文件时长."""
    from amane.db.models import IdentityResolution, IdentityVerdict

    media_id = await _bound_file(repo, tmp_path)
    await repo.update_media_file(media_id, duration=None)
    meta = await repo.get_metadata_by_number(NUMBER)
    assert meta is not None and meta.id is not None
    await repo.upsert_metadata(NUMBER, field_sources={"title": "local_nfo", "actors": "local_nfo", "release": "dmm"})
    review = await repo.hold_identity(
        media_id,
        meta.id,
        verdict=IdentityVerdict.NO,
        confidence=0.9,
        reason="不是同一部",
        file_duration=None,
        difference_reasons=["multiple_fields"],
        differences=[],
    )
    assert review.id is not None
    await repo.resolve_identity(review.id, IdentityResolution.NFO)
    data = {k: v for k, v in _all_sites().items() if k in ("dmm", "r18dev")}

    result = await _handler(repo, resource_store, data).handle(_by_number())

    assert result.result is not None and result.result.witness is not None
    assert result.result.witness.decision == "user" and result.result.witness.strength == "user"
    assert {e.site for e in result.result.excluded_sources} == {"dmm", "r18dev"}
    assert result.result.held_sources == []


@pytest.mark.asyncio
async def test_manual_lock_counts_as_user_strength_and_locked_values_are_the_evidence_without_nfo(
    repo: Repository, resource_store: ResourceStore, tmp_path: Path
) -> None:
    """用户手改并锁定了标题 / 演员 / 片长 (没有旧 NFO): 锁定值当证据, 强度 USER, 对立站排除; 锁定字段本身不被覆盖."""
    await _bound_file(repo, tmp_path, nfo=None)
    meta = await repo.get_metadata_by_number(NUMBER)
    assert meta is not None and meta.id is not None
    await repo.update_metadata(meta.id, mode=WriteMode.MANUAL, title=yonaka().title, actors=["松本いちか"], runtime=147)
    data = {k: v for k, v in _all_sites().items() if k in ("dmm", "r18dev")}

    result = await _handler(repo, resource_store, data).handle(_by_number())

    assert result.result is not None and result.result.witness is not None
    assert result.result.witness.decision == "user"
    assert {e.site for e in result.result.excluded_sources} == {"dmm", "r18dev"}
    after = await repo.get_metadata_by_number(NUMBER)
    assert after is not None and after.title == yonaka().title and after.runtime == 147


@pytest.mark.asyncio
async def test_without_any_witness_nothing_changes(
    repo: Repository, resource_store: ResourceStore, tmp_path: Path
) -> None:
    """没有文件 / 旧 NFO / 锁: 证据不参与, 站与站之间的核对照旧 (dmm + r18dev 单锚, 聚合站只记存疑)."""
    await repo.upsert_metadata(number=NUMBER, content_type=ContentType.CENSORED)

    result = await _handler(repo, resource_store, _all_sites()).handle(_by_number())

    assert result.result is not None
    assert result.result.witness is None and result.result.held_sources == []
    assert result.result.excluded_sources == []
    assert {e.site for e in result.result.disputed_sources} == {"javlibrary", "javbus", "javdb"}


@pytest.mark.asyncio
async def test_manual_correction_overrides_the_old_nfo_in_the_witness(
    repo: Repository, resource_store: ResourceStore, tmp_path: Path
) -> None:
    """旧 NFO 是 A (YONAKA), 用户手改并锁定成了 B (LUNATICS): 比对视图以手改值为准, 不能拿旧 NFO 的 A 去排除 B 的站."""
    await _bound_file(repo, tmp_path, minutes=2317)  # 文件旁的旧 NFO 是 YONAKA (已过时), 文件时长是总集编的
    meta = await repo.get_metadata_by_number(NUMBER)
    assert meta is not None and meta.id is not None
    await repo.update_metadata(
        meta.id,
        mode=WriteMode.MANUAL,
        title=lunatics().title,
        actors=[a if isinstance(a, str) else a.name for a in lunatics().actors],
        runtime=lunatics().runtime,
    )

    result = await _handler(repo, resource_store, _all_sites()).handle(_by_number())

    assert result.result is not None
    # 文件 2317 分与 dmm 组吻合: 时长吻合的权威站是已确认锚 (A4), 扎堆的 javlibrary / javbus / javdb (差很远) 照排, 不论证据怎么说.
    assert {e.site for e in result.result.excluded_sources} == {"javlibrary", "javbus", "javdb"}
    assert result.result.duration_relations["dmm"] == "match" and result.result.duration_relations["javdb"] == "far"
    after = await repo.get_metadata_by_number(NUMBER)
    assert after is not None and after.title == lunatics().title and after.runtime == 2317


@pytest.mark.asyncio
@pytest.mark.parametrize("field", ["title", "release"])
@pytest.mark.parametrize("only_dmm", [False, True])
async def test_partial_manual_correction_does_not_lend_user_strength_to_the_old_nfo(
    repo: Repository, resource_store: ResourceStore, tmp_path: Path, field: str, only_dmm: bool
) -> None:
    """旧 NFO 是 A (YONAKA), 站点全是 B (LUNATICS); 用户只把标题 (或只把发行日) 手改成了 B 的值, 其余字段没碰.

    强度 USER 只给手改的那一个字段, 旧 NFO 里没被碰过的演员 / 片长 / 发行日不能借手改锁去排除 B 的站;
    手改值与对立站一致 = 用户本人纠正过旧 NFO: 旧 NFO 失信, 站点照常取值, 既不排除也不 held.
    只剩 dmm / r18dev 一组站、文件读不到时长时同样如此 (否则会是 held).
    """
    # 文件本身就是总集编 (2317 分): 文件时长印证站点, 与手改值一致; 只剩 dmm / r18dev 时读不到时长.
    media_id = await _bound_file(repo, tmp_path, minutes=2317)
    if only_dmm:
        await repo.update_media_file(media_id, duration=None)
    meta = await repo.get_metadata_by_number(NUMBER)
    assert meta is not None and meta.id is not None
    target = lunatics()
    await repo.update_metadata(meta.id, mode=WriteMode.MANUAL, **{field: getattr(target, field)})
    data = _all_sites()
    if only_dmm:
        data = {k: v for k, v in data.items() if k in ("dmm", "r18dev")}
    else:
        data = {**data, **{k: with_extras(lunatics(), k) for k in ("javlibrary", "javbus", "javdb")}}

    result = await _handler(repo, resource_store, data).handle(_by_number())

    assert result.success and result.result is not None
    assert result.result.excluded_sources == []
    if only_dmm and field == "release":
        # 只改了发行日 (一个维度, 又不是标题 / 演员) 且读不到文件时长: 不足以判旧 NFO 失信, 照常定不下 (held, 不供值).
        assert {e.site for e in result.result.held_sources} == {"dmm", "r18dev"}
        return
    assert result.result.held_sources == []
    assert result.result.witness is not None
    # 文件 2317 分与对立站吻合、与旧 NFO 不吻合 (有时长时), 或手改值与旧 NFO 原值不同 (读不到时长时): 旧 NFO 失信.
    assert result.result.witness.decision == "discredited"
    after = await repo.get_metadata_by_number(NUMBER)
    assert after is not None
    assert getattr(after, field) == getattr(target, field)
    assert after.runtime == 2317 and after.actors == [a.name for a in target.actors]


@pytest.mark.asyncio
async def test_held_keeps_a_prior_value_even_when_the_old_nfo_has_one_too(
    repo: Repository, resource_store: ResourceStore, tmp_path: Path
) -> None:
    """定不下时, 库里原值不来自对立站就保留 (kept), 不被旧 NFO 的值顶掉; 来自对立站的 (release) 才改用旧 NFO 的值."""
    media_id = await _bound_file(repo, tmp_path, nfo=NFO.replace("</movie>", "<plot>旧 NFO 的简介</plot></movie>"))
    await repo.update_media_file(media_id, duration=None)
    await repo.upsert_metadata(NUMBER, plot="库里原有的简介", field_sources={"release": "dmm", "plot": "javdb"})
    data = {k: v for k, v in _all_sites().items() if k in ("dmm", "r18dev")}

    result = await _handler(repo, resource_store, data).handle(_by_number())

    assert result.result is not None and result.result.witness is not None
    assert result.result.witness.filled.get("plot") == "kept"
    assert result.result.witness.filled.get("release") == "local_nfo"
    meta = await repo.get_metadata_by_number(NUMBER)
    assert meta is not None and meta.plot == "库里原有的简介" and meta.release == "2021-12-10"


# ---- 审核页三个动作各自让下一次刮削得出什么 (动作本身的 API 效果见 tests/api/test_identity_reviews.py) ----


async def _held_with_review(repo: Repository, resource_store: ResourceStore, tmp_path: Path):
    """只有 dmm / r18dev (总集编)、读不到文件时长: 第一次刮削定不下, 出 witness_conflict 待审. 返回 (media_id, review, data)."""
    media_id = await _bound_file(repo, tmp_path)
    await repo.update_media_file(media_id, duration=None)
    data = {k: v for k, v in _all_sites().items() if k in ("dmm", "r18dev")}
    first = await _handler(repo, resource_store, data).handle(_by_number())
    assert first.result is not None and first.result.witness is not None and first.result.witness.decision == "held"
    review = await repo.get_identity_review_by_media(media_id)
    assert review is not None and review.id is not None
    return media_id, review.id, data


@pytest.mark.asyncio
async def test_action_same_only_releases_organize_and_the_next_scrape_is_still_undecided(
    repo: Repository, resource_store: ResourceStore, tmp_path: Path
) -> None:
    from amane.db.models import IdentityResolution

    _media_id, review_id, data = await _held_with_review(repo, resource_store, tmp_path)
    await repo.resolve_identity(review_id, IdentityResolution.CONFIRMED)

    again = await _handler(repo, resource_store, data).handle(_by_number())

    assert again.result is not None and again.result.witness is not None
    assert again.result.witness.decision == "held" and again.result.witness.strength == "nfo"  # 没有变成用户强度
    assert {e.site for e in again.result.held_sources} == {"dmm", "r18dev"}
    meta = await repo.get_metadata_by_number(NUMBER)
    assert meta is not None and meta.raw["dmm"]["_identity"]["state"] == "held"  # 快照不动


@pytest.mark.asyncio
async def test_action_nfo_makes_the_next_scrape_exclude_the_online_sites_with_user_strength(
    repo: Repository, resource_store: ResourceStore, tmp_path: Path
) -> None:
    from amane.db.models import IdentityResolution

    _media_id, review_id, data = await _held_with_review(repo, resource_store, tmp_path)
    await repo.resolve_identity(review_id, IdentityResolution.NFO)

    again = await _handler(repo, resource_store, data).handle(_by_number())

    assert again.result is not None and again.result.witness is not None
    assert again.result.witness.decision == "user" and again.result.witness.strength == "user"
    assert {e.site for e in again.result.excluded_sources} == {"dmm", "r18dev"}
    assert again.result.held_sources == []
    meta = await repo.get_metadata_by_number(NUMBER)
    assert meta is not None and meta.title == yonaka().title and meta.raw["dmm"]["_identity"]["state"] == "excluded"
    assert not any(state.get("state") == "released" for state in (s.get("_identity", {}) for s in meta.raw.values()))


@pytest.mark.asyncio
async def test_action_online_makes_the_next_scrape_use_the_online_sites_and_survives_a_third_scrape(
    repo: Repository, resource_store: ResourceStore, tmp_path: Path
) -> None:
    from amane.db.models import IdentityResolution

    media_id, review_id, data = await _held_with_review(repo, resource_store, tmp_path)
    meta = await repo.get_metadata_by_number(NUMBER)
    assert meta is not None and meta.id is not None
    await repo.resolve_identity(review_id, IdentityResolution.ONLINE)
    await repo.release_held_snapshots(meta.id, reason="用户选了是网上那部", include_excluded=True)

    for _ in range(2):  # 第二次: 放行记录在重新取到数据后仍在
        again = await _handler(repo, resource_store, data).handle(_by_number())
        assert again.result is not None
        assert again.result.held_sources == [] and again.result.excluded_sources == []
        assert again.result.witness is None
        after = await repo.get_metadata_by_number(NUMBER)
        assert after is not None and after.title == lunatics().title
        assert after.raw["dmm"]["_identity"]["state"] == "released" and after.raw["dmm"]["_identity"]["dims"]
    assert (await repo.get_identity_review_by_media(media_id)) is not None  # 待审记录还在 (已处理)


@pytest.mark.asyncio
async def test_online_after_user_chose_nfo_clears_the_user_meaning(
    repo: Repository, resource_store: ResourceStore, tmp_path: Path
) -> None:
    """先选「是旧 NFO 那部」(dmm / r18dev 被排除), 再改选「是网上那部」: 同一行待审的结论被覆盖, 用户强度不再有效, 被排除的站放行."""
    from amane.db.models import IdentityResolution

    _media_id, review_id, data = await _held_with_review(repo, resource_store, tmp_path)
    await repo.resolve_identity(review_id, IdentityResolution.NFO)
    await _handler(repo, resource_store, data).handle(_by_number())
    meta = await repo.get_metadata_by_number(NUMBER)
    assert meta is not None and meta.id is not None and meta.raw["dmm"]["_identity"]["state"] == "excluded"

    await repo.resolve_identity(review_id, IdentityResolution.ONLINE)
    await repo.release_held_snapshots(meta.id, reason="改选", include_excluded=True)
    again = await _handler(repo, resource_store, data).handle(_by_number())

    assert again.result is not None and again.result.excluded_sources == [] and again.result.held_sources == []
    assert again.result.witness is None


@pytest.mark.asyncio
async def test_released_mark_is_dropped_when_the_site_content_changed(
    repo: Repository, resource_store: ResourceStore, tmp_path: Path
) -> None:
    """放行后站点改版 (内容指纹变了): 记录不带过去, 下一次照常核对 (这里又定不下)."""
    from amane.db.models import IdentityResolution

    _media_id, review_id, data = await _held_with_review(repo, resource_store, tmp_path)
    meta = await repo.get_metadata_by_number(NUMBER)
    assert meta is not None and meta.id is not None
    await repo.resolve_identity(review_id, IdentityResolution.ONLINE)
    await repo.release_held_snapshots(meta.id, reason="放行", include_excluded=True)
    changed = {
        site: with_extras(lunatics(runtime=2000, title=str(lunatics().title) + "【改版】"), site) for site in data
    }

    again = await _handler(repo, resource_store, changed).handle(_by_number())

    assert again.result is not None and again.result.witness is not None
    assert again.result.witness.decision == "held"
    after = await repo.get_metadata_by_number(NUMBER)
    assert after is not None and after.raw["dmm"]["_identity"]["state"] == "held"


@pytest.mark.asyncio
async def test_release_invalidated_by_a_different_film_reopens_the_review(
    repo: Repository, resource_store: ResourceStore, tmp_path: Path
) -> None:
    """放行后站点换成了另一部片 (比对维度冲突): 放行失效, 「是网上那部」的选择不再成立, 待审转回待确认."""
    from amane.db.models import IdentityResolution

    media_id, review_id, data = await _held_with_review(repo, resource_store, tmp_path)
    meta = await repo.get_metadata_by_number(NUMBER)
    assert meta is not None and meta.id is not None
    await repo.resolve_identity(review_id, IdentityResolution.ONLINE)
    await repo.release_held_snapshots(meta.id, reason="放行", include_excluded=True)
    other_film = {site: with_extras(yonaka(), site) for site in data}

    again = await _handler(repo, resource_store, other_film).handle(_by_number())

    assert again.result is not None and again.result.released_invalid
    review = await repo.get_identity_review_by_media(media_id)
    assert review is not None and review.status is IdentityReviewStatus.PENDING


@pytest.mark.asyncio
async def test_released_mark_of_the_main_entry_is_not_carried_to_a_variant_entry(
    repo: Repository, resource_store: ResourceStore, tmp_path: Path
) -> None:
    """同号的非主条目重刮时, 取 prior 要带 variant: 主条目 raw 里的放行标记不能搬过去."""
    from amane.db.models import IdentityResolution

    _media_id, review_id, data = await _held_with_review(repo, resource_store, tmp_path)
    meta = await repo.get_metadata_by_number(NUMBER)
    assert meta is not None and meta.id is not None
    await repo.resolve_identity(review_id, IdentityResolution.ONLINE)
    await repo.release_held_snapshots(meta.id, reason="放行", include_excluded=True)
    await repo.upsert_metadata(NUMBER, variant="2023", title="拆出的条目", release="2023-07-14")

    result = await _handler(repo, resource_store, data).handle(
        ScrapePayload(number=NUMBER, content_type=ContentType.CENSORED, use_cache=set(), variant="2023")
    )

    assert result.success, result.error
    assert result.result is not None
    other = await repo.get_metadata_by_number(NUMBER, "2023")
    assert other is not None
    assert not any(
        isinstance(s, dict) and s.get("_identity", {}).get("state") == "released" for s in other.raw.values()
    )

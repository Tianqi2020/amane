"""(fork) 发售日取值: 兜底站的实体日也参与取值、再版日不当实体日、站间不一致按独立站点票数取、单一来源与别处相差一年以上转人工审."""

import pytest

from amane.aggregate.release_dates import DateSource, ReleaseReview, is_reissue_snapshot, pick_dates, source_of
from amane.crawlers.editions import EditionKind, EditionRef, image_cid, is_reissue_cid
from amane.crawlers.models import MediaMetadata
from amane.crawlers.sites.dmm import merge_digital_mono
from tests.aggregate.test_engine import MockCrawler
from tests.aggregate.test_rescue import WB, _film, _gone_dmm_crawlers, _run


def _src(
    key: str, physical: str | None = None, digital: str | None = None, undeclared: str | None = None
) -> DateSource:
    return DateSource(key, physical, digital, undeclared)


class TestPick:
    def test_gvg268_reissue_cid_is_not_the_entity_date(self) -> None:
        """GVG-268: 抓到的通販 cid 7gvg268 实际是 DOD 重制 (图片 cid 7gvg268so), 日期 2018-10-18; r18dev 给原版 2016-02-18."""
        dmm = MediaMetadata(
            number="GVG-268",
            release="2018-10-18",
            release_physical="2018-10-18",
            thumb_urls=["https://pics.dmm.co.jp/mono/movie/adult/7gvg268so/7gvg268sopl.jpg"],
        )
        r18 = MediaMetadata(number="GVG-268", release="2016-02-18", release_physical="2016-02-18")
        sources = [s for k, d in (("dmm", dmm), ("r18dev:ja", r18)) if (s := source_of(k, d)) is not None]
        picked = pick_dates(sources)
        assert picked.physical == ("2016-02-18", "r18dev:ja")
        assert picked.reissue == ("2018-10-18", "dmm")

    def test_nsps675_so_cid_with_the_same_date_stays_the_entity_date(self) -> None:
        """NSPS-675: 商品号带 so, 但各站都是 2018-02-25: 不是再版, DMM 的日期照常当实体日. 旧快照把它挪进 release_reissue 的也捡回来."""
        cover = ["https://pics.dmm.co.jp/mono/movie/adult/1nsps675so/1nsps675sopl.jpg"]
        fresh = MediaMetadata(number="NSPS-675", release_physical="2018-02-25", thumb_urls=cover)
        old = MediaMetadata(number="NSPS-675", release_reissue="2018-02-25", thumb_urls=cover)
        r18 = MediaMetadata(number="NSPS-675", release="2018-02-25", release_physical="2018-02-25")
        for dmm in (fresh, old):
            sources = [s for k, d in (("dmm", dmm), ("r18dev:ja", r18)) if (s := source_of(k, d)) is not None]
            picked = pick_dates(sources)
            assert picked.physical is not None and picked.physical[0] == "2018-02-25"
            assert picked.dropped == [] and picked.reissue is None

    def test_so_cid_without_any_other_date_is_kept(self) -> None:
        dmm = MediaMetadata(
            number="X-1",
            release_physical="2018-10-18",
            thumb_urls=["https://pics.dmm.co.jp/mono/movie/adult/7x1so/7x1sopl.jpg"],
        )
        picked = pick_dates([s for s in [source_of("dmm", dmm)] if s])
        assert picked.physical == ("2018-10-18", "dmm") and picked.reissue is None

    @pytest.mark.parametrize("number", ["GAJK-001", "REAL-816", "REAL-825", "MDBK-222"])
    def test_relisted_dmm_date_dropped_when_another_site_is_near_the_digital_date(self, number: str) -> None:
        """DMM 重新上架: 实体日比自己的配信日晚两年, 别的独立站的实体日接近该配信日, 丢掉 DMM 的实体日."""
        dmm = _src("dmm", physical="2019-05-10", digital="2017-03-03")
        other = _src("javlibrary", physical="2017-03-24")
        picked = pick_dates([dmm, other])
        assert picked.physical == ("2017-03-24", "javlibrary"), number
        assert picked.dropped == [("dmm", "2019-05-10")]

    def test_relisted_dmm_date_dropped_when_the_mirror_keeps_the_original(self) -> None:
        """DMM 重出了盘、把页面上的实体日换新: 同一商品的镜像快照 (同一站点组) 还留着配信日附近的原实体日, 取它, 不转人工."""
        dmm = _src("dmm", physical="2019-05-10", digital="2017-03-03")
        mirror = _src("r18dev:ja", physical="2017-03-06", digital="2017-03-03")
        picked = pick_dates([dmm, mirror, _src("javbus", undeclared="2017-03-03")])
        assert picked.physical == ("2017-03-06", "r18dev:ja")
        assert picked.digital == ("2017-03-03", "dmm")
        assert picked.dropped == [("dmm", "2019-05-10")] and picked.reissue == ("2019-05-10", "dmm")
        assert picked.review is None

    def test_late_disc_after_streaming_is_kept_when_only_streaming_dates_are_near(self) -> None:
        """先配信、几年后才出盘: 别处只有配信口径的日期, 没有更早的实体日, 照旧."""
        picked = pick_dates(
            [_src("dmm", physical="2019-05-10", digital="2017-03-03"), _src("javbus", undeclared="2017-03-03")]
        )
        assert picked.physical == ("2019-05-10", "dmm") and picked.dropped == []

    def test_relisted_date_kept_when_nobody_else_has_an_entity_date(self) -> None:
        picked = pick_dates([_src("dmm", physical="2019-05-10", digital="2017-03-03")])
        assert picked.physical == ("2019-05-10", "dmm")

    def test_two_groups_outvote_a_lone_maker_page(self) -> None:
        maker = _src("nagae", physical="2017-01-25")
        others = [_src("dmm", physical="2017-02-13"), _src("javlibrary", physical="2017-02-13")]
        assert pick_dates([maker, *others]).physical == ("2017-02-13", "dmm")
        # 只有一个独立组写别的日期、但那是 DMM: 官网那天没有别家写同一天, 发行日首选 DMM (清单 A-08, Q409)
        assert pick_dates([maker, others[0], _src("r18dev:ja", physical="2017-02-13")]).physical == (
            "2017-02-13",
            "dmm",
        )
        # 那一个独立组不是 DMM: 保持官网
        assert pick_dates([maker, _src("javlibrary", physical="2017-02-13")]).physical == ("2017-01-25", "nagae")

    def test_dmm_archive_page_beats_aggregator_sites(self) -> None:
        sources = [
            _src("javlibrary", physical="2017-06-13"),
            _src("javdb", physical="2017-06-13"),
            _src("wayback_dmm", physical="2017-06-19"),
        ]
        assert pick_dates(sources).physical == ("2017-06-19", "wayback_dmm")

    def test_javbus_undeclared_date_is_not_an_entity_date(self) -> None:
        picked = pick_dates([_src("javbus", undeclared="2019-01-01"), _src("dmm", digital="2019-01-01")])
        assert picked.physical is None
        assert picked.digital == ("2019-01-01", "dmm")

    def test_disagreement_takes_earliest_supported_by_two_independent_sites(self) -> None:
        sources = [
            _src("dmm", physical="2018-06-01"),
            _src("javlibrary", physical="2016-02-18"),
            _src("sougouwiki_film", physical="2016-02-20"),
            _src("official", physical="2018-06-01"),
        ]
        assert pick_dates(sources).physical == ("2016-02-18", "javlibrary")

    def test_dmm_and_r18dev_are_one_independent_source(self) -> None:
        """dmm 与 r18dev 数据同源, 只算一票: 它们给的较早日期没有第二个独立来源支持, 按取值顺序取第一个."""
        sources = [
            _src("dmm", physical="2018-06-01"),
            _src("r18dev:ja", physical="2016-02-18"),
            _src("javdb", physical="2018-06-02"),
        ]
        assert pick_dates(sources).physical == ("2018-06-01", "dmm")

    def test_nsps123_single_official_date_disagreeing_with_others_goes_to_review(self) -> None:
        sources = [
            _src("official", physical="2013-05-01"),
            _src("dmm", digital="2011-04-01"),
            _src("javbus", undeclared="2011-04-01"),
        ]
        picked = pick_dates(sources)
        assert picked.physical == ("2013-05-01", "official")
        assert picked.review is not None
        assert picked.review.chosen_key == "official"
        assert set(picked.review.others) == {"dmm", "javbus"}

    def test_two_independent_supporters_do_not_need_review(self) -> None:
        sources = [
            _src("dmm", physical="2013-05-01"),
            _src("official", physical="2013-05-03"),
            _src("javbus", undeclared="2011-04-01"),
        ]
        assert pick_dates(sources).review is None

    def test_only_reissue_date_is_last_resort(self) -> None:
        data = MediaMetadata(number="X", release_reissue="2019-01-01")
        picked = pick_dates([s for s in [source_of("dmm", data)] if s])
        assert picked.physical is None and picked.digital is None
        assert picked.reissue == ("2019-01-01", "dmm")


class TestReissueDetection:
    def test_cid_helpers(self) -> None:
        assert image_cid("https://pics.dmm.co.jp/mono/movie/adult/7gvg268so/7gvg268sopl.jpg") == "7gvg268so"
        assert is_reissue_cid("7gvg268so") and is_reissue_cid("1gvg00268dod")
        assert not is_reissue_cid("7gvg268") and not is_reissue_cid("1sdms00491ai")

    def test_edition_kind_marks_reissue_for_any_site(self) -> None:
        data = MediaMetadata(
            number="X",
            release_physical="2020-01-01",
            edition=EditionRef(kind=EditionKind.REISSUE, product_id="x"),
        )
        assert is_reissue_snapshot("dmm", data)
        assert source_of("dmm", data) == DateSource("dmm", None, None, None, "2020-01-01")

    def test_merge_digital_mono_keeps_reissue_out_of_physical(self) -> None:
        digital = MediaMetadata(number="X", release="2016-02-18", release_digital="2016-02-18")
        mono = MediaMetadata(number="X", release="2018-10-18", release_reissue="2018-10-18")
        merged = merge_digital_mono(digital, mono)
        assert merged.release_physical is None
        assert merged.release == "2016-02-18"
        assert merged.release_reissue == "2018-10-18"


@pytest.mark.asyncio
async def test_rescue_site_entity_date_overrides_the_chain_date() -> None:
    """兜底站 (存档 DMM) 的实体日参与取值: 前两段只有没声明种类的日期时, 实体日压过它, 来源指向兜底站."""
    rescue = MockCrawler(_film(release="2018-08-17", release_physical="2018-08-17", plot="あらすじ"))
    result = await _run(_gone_dmm_crawlers(rescue))
    meta = result.metadata
    assert (meta.release, meta.release_physical) == ("2018-08-17", "2018-08-17")
    assert meta.field_sources["release"] == WB


def test_rule_reviews_name_the_site_and_the_gap() -> None:
    """(fork) 单一来源、相差一年以上的发售日转人工审: 理由写明哪个站、差多少天; 版次待定列出各来源的版次."""
    from types import SimpleNamespace

    from amane.aggregate.edition_decision import EditionDecision
    from amane.aggregate.engine import _rule_reviews
    from amane.crawlers.editions import EditionKind

    state = SimpleNamespace(
        release_review=ReleaseReview(chosen="2020-01-01", chosen_key="dmm:ja", others={"javlibrary:ja": "2022-03-01"}),
        edition=EditionDecision(kinds={"dmm:ja": EditionKind.STANDARD, "mgs:ja": EditionKind.REMASTER}, undecided=True),
        usable={},
        result=SimpleNamespace(title="タイトル"),
    )
    release, edition = _rule_reviews(state)  # type: ignore[arg-type]
    assert release["field"] == "release" and release["value"] == "2020-01-01" and release["alternative"] == "2022-03-01"
    assert "dmm" in release["reason"] and "javlibrary" in release["reason"] and "差 790 天" in release["reason"]
    assert edition["field"] == "title" and "mgs:ja=remaster" in edition["reason"]
    assert set(edition["evidence"]) == {"dmm", "mgs"}


@pytest.mark.asyncio
async def test_sync_rule_reviews_creates_replaces_and_clears(repo) -> None:  # type: ignore[no-untyped-def]
    from amane.db.models import NfoFieldReview, NfoReviewStatus
    from amane.enums import MetadataField

    meta = await repo.upsert_metadata("ABC-123", title="t")
    assert meta.id is not None

    def row(field: MetadataField, tag: str) -> NfoFieldReview:
        return NfoFieldReview(
            metadata_id=0,
            field=field,
            status=NfoReviewStatus.PENDING,
            nfo_value="b",
            online_value="a",
            reason=f"规则: {tag}: x",
        )

    managed = (MetadataField.RELEASE, MetadataField.TITLE)
    await repo.sync_rule_reviews(meta.id, [row(MetadataField.RELEASE, "发售日单一来源")], managed=managed)
    await repo.sync_rule_reviews(meta.id, [row(MetadataField.RELEASE, "发售日单一来源")], managed=managed)  # 幂等
    assert [r.field for r in await _reviews(repo, meta.id)] == [MetadataField.RELEASE]
    await repo.sync_rule_reviews(meta.id, [], managed=managed)  # 这次不再成立: 撤掉
    assert await _reviews(repo, meta.id) == []
    await repo.sync_rule_reviews(
        meta.id, [row(MetadataField.RELEASE, "发售日单一来源")], managed=managed, skip=[MetadataField.RELEASE]
    )
    assert await _reviews(repo, meta.id) == []  # 被锁 / 范围外的字段不碰


async def _reviews(repo, metadata_id: int):  # type: ignore[no-untyped-def]
    from sqlmodel import col, select

    from amane.db.models import NfoFieldReview, NfoReviewStatus

    async with repo._session() as session:
        return list(
            (
                await session.exec(
                    select(NfoFieldReview).where(
                        col(NfoFieldReview.metadata_id) == metadata_id,
                        col(NfoFieldReview.status) != NfoReviewStatus.SUPERSEDED,  # 历史行另算
                    )
                )
            ).all()
        )

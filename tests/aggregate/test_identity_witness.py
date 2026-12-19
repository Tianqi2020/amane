"""用户文件的证据参与站级身份核对 (``FileWitness``), 纯函数部分.

(A1) 旧 NFO 不是可信来源 (用户 2026-12-19), 不进证据: 证据只有文件片长、用户手改锁定的字段 (强度 USER) 与放行记录.
"""

import dataclasses

from amane.aggregate.identity import (
    FileWitness,
    WitnessDecision,
    WitnessStrength,
    build_views,
    judge_sites,
    view_dims,
    witness_view,
)
from amane.crawlers.models import MediaMetadata
from tests.aggregate.moon_data import NUMBER, file_duration, lunatics, yonaka
from tests.aggregate.test_identity import fns004, midv023  # noqa: F401


def _views(results: dict[str, MediaMetadata]):
    return build_views([(key.split(":")[0], meta) for key, meta in results.items()])


def _witness(*, minutes: float | None = None, manual: MediaMetadata | None = None) -> FileWitness:
    """没有旧 NFO: 只有文件片长, 和 (可选) 用户手改锁定的字段组成的视图."""
    view = witness_view(manual) if manual is not None else None
    return FileWitness(view=view, file_duration=file_duration(minutes) if minutes else None, user_note="用户手改")


MOON003 = {
    "dmm": lunatics(),
    "r18dev:jp": lunatics(),
    "javlibrary": yonaka(),
    "javbus": yonaka(),
    "javdb": yonaka(),
}


class TestMoon003:
    def test_without_witness_dmm_group_is_a_single_anchor_and_only_disputes(self) -> None:
        """没有文件证据时 dmm + r18dev 一组, 单锚保险生效 (不排除, 只记存疑)."""
        judgement = judge_sites(_views(MOON003))
        assert judgement.excluded == {}
        assert set(judgement.disputed) == {"javlibrary", "javbus", "javdb"}

    def test_file_duration_alone_excludes_the_dmm_group(self) -> None:
        judgement = judge_sites(_views(MOON003), witness=_witness(minutes=147))
        assert set(judgement.excluded) == {"dmm", "r18dev"}
        assert judgement.main == ("javlibrary", "javbus", "javdb")
        assert judgement.disputed == {} and judgement.held == {} and judgement.settled
        assert judgement.witness is not None
        assert judgement.witness.decision is WitnessDecision.DURATION
        assert judgement.witness.strength is WitnessStrength.FILE
        assert not judgement.witness.needs_review
        assert judgement.excluded["dmm"].basis == "file_duration" and not judgement.excluded["dmm"].needs_review

    def test_a_witness_without_any_nfo_never_holds_or_votes(self) -> None:
        """旧 NFO 不进证据: 没有文件时长、没有手改值时不会有 VOTE / HELD / FILE (以前旧 NFO 加站点多数会投票排除)."""
        judgement = judge_sites(_views(MOON003), witness=_witness())
        assert judgement.held == {} and judgement.excluded == {}
        assert judgement.witness is None or judgement.witness.decision is WitnessDecision.NONE


class TestMoon001And004:
    """MOON-001 / MOON-004 身份形状: 没有旧 NFO, 只靠文件片长 (147 分) 就判对哪边是这部片."""

    def test_moon001_dmm_mgstage_javlibrary_right_r18dev_javbus_wrong(self) -> None:
        views = _views(
            {
                "dmm": yonaka(),
                "r18dev:jp": lunatics(),
                "mgstage": yonaka(),
                "javlibrary": yonaka(),
                "javbus": lunatics(),
            }
        )
        # 站与站之间 (没有文件时长): dmm 与 r18dev 判为不同片, 与 dmm 同片的独立站点组 (dmm / mgstage / javlibrary) 多于 r18dev 一边, 按多数裁决.
        majority = judge_sites(views)
        assert set(majority.excluded) == {"r18dev", "javbus"} and majority.excluded["r18dev"].basis == "group_majority"
        judgement = judge_sites(views, witness=_witness(minutes=147))
        assert set(judgement.excluded) == {"r18dev", "javbus"}
        assert judgement.main == ("dmm", "mgstage", "javlibrary")
        assert judgement.disputed == {} and judgement.witness is not None
        assert judgement.witness.decision is WitnessDecision.DURATION and not judgement.witness.needs_review

    def test_moon004_mgstage_javbus_javdb_right_dmm_r18dev_wrong(self) -> None:
        views = _views(
            {
                "dmm": lunatics(),
                "r18dev:jp": lunatics(),
                "mgstage": yonaka(),
                "javbus": yonaka(),
                "javdb": yonaka(),
            }
        )
        judgement = judge_sites(views, witness=_witness(minutes=147))
        assert set(judgement.excluded) == {"dmm", "r18dev"}
        assert judgement.main == ("mgstage", "javbus", "javdb")
        assert judgement.disputed == {}


class TestManualUserView:
    """用户手改锁定的字段 (强度 USER) 是用户本人的判断: 与它判为不同片的站排除, 权威站也不例外."""

    def test_manual_values_contradicting_a_site_exclude_it(self) -> None:
        manual = MediaMetadata(number=NUMBER, actors=yonaka().actors, release=yonaka().release)
        judgement = judge_sites(_views(MOON003), witness=_witness(manual=manual))
        assert set(judgement.excluded) == {"dmm", "r18dev"}
        assert judgement.witness is not None and judgement.witness.decision is WitnessDecision.USER
        assert judgement.witness.strength is WitnessStrength.USER
        assert judgement.excluded["dmm"].basis == "user_witness"  # 用户本人的判断, 不是旧 NFO 时期的 file_witness

    def test_manual_title_matching_the_sites_opposes_nobody(self) -> None:
        """用户只把标题手改成了 LUNATICS 的: 与 dmm 组一致, 不排除它们 (也没有旧 NFO 的演员 / 片长去排除)."""
        manual = MediaMetadata(number=NUMBER, title=lunatics().title)
        judgement = judge_sites(_views({"dmm": lunatics(), "r18dev:jp": lunatics()}), witness=_witness(manual=manual))
        assert judgement.excluded == {} and judgement.held == {}


def test_identity_marked_and_cooling_stale_snapshot_is_skipped() -> None:
    from datetime import UTC, datetime

    from amane.aggregate.stale import identity_mark, retry_decision

    now = datetime.now(UTC).isoformat()
    snap = {
        "title": "x",
        "_identity": identity_mark("excluded", now),
        "_stale": {"reason": "timeout", "at": now, "tried_at": now},
    }
    assert retry_decision(snap) == "skip"
    old = {**snap, "_stale": {"reason": "timeout", "at": now, "tried_at": "2020-01-01T00:00:00+00:00"}}
    assert retry_decision(old) == "refetch"
    assert retry_decision({"title": "x", "_identity": identity_mark("held", now)}) == "refetch"


class TestReleasedSites:
    """放行记录按站、带内容指纹: 只对记过且内容没变的站有效, 其余的站 (新站、改版的站) 照常比对."""

    @staticmethod
    def _released(results: dict[str, MediaMetadata], *sites: str) -> dict[str, dict]:
        return {v.site: view_dims(v) for v in _views(results) if v.site in sites}

    def test_released_sites_are_neither_opposing_nor_excluded(self) -> None:
        witness = dataclasses.replace(_witness(minutes=147), released=self._released(MOON003, "dmm", "r18dev"))
        judgement = judge_sites(_views(MOON003), witness=witness)
        assert judgement.excluded == {} and judgement.held == {}

    def test_another_site_with_a_third_film_is_excluded_by_the_confirmed_anchor(self) -> None:
        """放行过的权威站算已确认锚 (M-c): 之后另有权威站返回别的片 (与它判为不同片), 以用户确认的一边为准, 另一边排除,
        不再只记存疑; 放行记录也没有让整份旧 NFO 的证据作废."""
        third = yonaka(
            title="全く別の作品のタイトルがここに入ります", actors=["別の女優"], release="2019-01-01", runtime=90
        )
        results = {"dmm": lunatics(), "r18dev:jp": lunatics(), "mgstage": third}
        witness = dataclasses.replace(_witness(), released=self._released(results, "dmm", "r18dev"))
        judgement = judge_sites(_views(results), witness=witness)
        assert set(judgement.excluded) == {"mgstage"} and judgement.disputed == {}
        assert judgement.excluded["mgstage"].basis == "confirmed_anchor"

    def test_a_small_change_keeps_the_release_valid(self) -> None:
        """标题多了【】、片长差几分钟: 与放行时仍是同一部, 放行有效 (M-b)."""
        from amane.aggregate.identity import released_status

        released = self._released(MOON003, "dmm", "r18dev")
        changed = {**MOON003, "dmm": lunatics(title=f"{lunatics().title}【新装版】", runtime=2300)}
        status = released_status(_views(changed), released)
        assert "dmm" in status.valid and not status.invalid

    def test_a_site_that_switched_to_another_film_loses_the_release(self) -> None:
        """站点换成了另一部片 (演员、日期、片长都变): 放行失效, 照常比对, 并报出冲突的维度."""
        from amane.aggregate.identity import released_status

        released = self._released(MOON003, "dmm", "r18dev")
        changed = {**MOON003, "dmm": yonaka(), "r18dev:jp": yonaka()}
        status = released_status(_views(changed), released)
        assert set(status.invalid) == {"dmm", "r18dev"} and status.invalid["dmm"]


def test_candidate_counts_site_groups_not_sites() -> None:
    """dmm 与 r18dev 是同一份数据, 只算一票: 主群里它俩判「不同片」、mgstage 与 javlibrary 判「同一片」时是 1 组对 3 组,
    不到一半, 不排除 (按站数是 2 对 4, 正好一半, 会排除)."""
    from amane.aggregate.identity import _candidate

    other = MediaMetadata.model_validate(
        {"number": NUMBER, "title": "別の作品のタイトルがここに入る", "actors": ["別人"], "release": "2015-05-05"}
    )
    views = _views(
        {
            "dmm": lunatics(),
            "r18dev:jp": lunatics(),
            "mgstage": other,
            "javlibrary": other,
            "javbus": other,
        }
    )
    by_site = {v.site: v for v in views}
    main = [by_site[s] for s in ("dmm", "r18dev", "mgstage", "javlibrary")]
    assert _candidate(by_site["javbus"], main) is None
    assert _candidate(by_site["javbus"], main[:3]) is not None  # 1 组对 2 组: 正好一半, 照旧排除

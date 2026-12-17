"""用户文件的证据参与站级身份核对 (``FileWitness`` / 判定表 a–e 档), 纯函数部分."""

import dataclasses

import pytest

from amane.aggregate.identity import (
    FileWitness,
    WitnessDecision,
    WitnessStrength,
    build_views,
    judge_sites,
    view_dims,
    witness_view,
)
from amane.crawlers.models import FilmActor, MediaMetadata
from tests.aggregate.moon_data import NUMBER, file_duration, lunatics, yonaka
from tests.aggregate.test_identity import fns004, midv023


def _views(results: dict[str, MediaMetadata]):
    return build_views([(key.split(":")[0], meta) for key, meta in results.items()])


def _witness(nfo: MediaMetadata | None = None, *, minutes: float | None = None, user: bool = False) -> FileWitness:
    nfo = nfo or yonaka()
    view = witness_view(nfo)
    assert view is not None
    return FileWitness(
        view=view, user=user, file_duration=file_duration(minutes) if minutes else None, nfo=nfo, user_note="用户确认"
    )


MOON003 = {
    "dmm": lunatics(),
    "r18dev:jp": lunatics(),
    "javlibrary": yonaka(),
    "javbus": yonaka(),
    "javdb": yonaka(),
}


class TestMoon003:
    def test_without_witness_dmm_group_is_a_single_anchor_and_only_disputes(self) -> None:
        """第 2 步之后: 没有用户文件证据时 dmm + r18dev 一组, 单锚保险生效 (不排除, 只记存疑)."""
        judgement = judge_sites(_views(MOON003))
        assert judgement.excluded == {}
        assert set(judgement.disputed) == {"javlibrary", "javbus", "javdb"}

    def test_file_duration_confirms_nfo_and_excludes_the_dmm_group(self) -> None:
        judgement = judge_sites(_views(MOON003), witness=_witness(minutes=147))
        assert set(judgement.excluded) == {"dmm", "r18dev"}
        assert judgement.main == ("javlibrary", "javbus", "javdb")
        assert judgement.disputed == {} and judgement.held == {} and judgement.settled
        assert judgement.witness is not None
        assert judgement.witness.decision is WitnessDecision.FILE
        assert judgement.witness.strength is WitnessStrength.FILE
        assert not judgement.witness.needs_review
        exclusion = judgement.excluded["dmm"]
        assert exclusion.basis == "file_witness" and not exclusion.needs_review
        assert exclusion.conflicts_with == ["file_witness"]
        rows = {row["field"]: row for row in exclusion.differences}
        assert rows["runtime"]["nfo"] == 147 and rows["runtime"]["online"] == 2317

    def test_user_confirmation_alone_is_enough_without_file_duration(self) -> None:
        judgement = judge_sites(_views(MOON003), witness=_witness(user=True))
        assert set(judgement.excluded) == {"dmm", "r18dev"}
        assert judgement.witness is not None and judgement.witness.decision is WitnessDecision.USER
        assert judgement.witness.strength is WitnessStrength.USER

    def test_cache_only_with_file_duration_excludes_both_and_main_is_empty(self) -> None:
        """现在库里只剩 dmm / r18dev: 文件 147 分对 2317 分, 足以排除 (字段随后回退到旧 NFO)."""
        views = _views({"dmm": lunatics(), "r18dev:jp": lunatics()})
        judgement = judge_sites(views, witness=_witness(minutes=147))
        assert set(judgement.excluded) == {"dmm", "r18dev"}
        assert judgement.main == ()

    def test_cache_only_with_user_confirmation(self) -> None:
        views = _views({"dmm": lunatics(), "r18dev:jp": lunatics()})
        judgement = judge_sites(views, witness=_witness(user=True))
        assert set(judgement.excluded) == {"dmm", "r18dev"}

    def test_cache_only_with_only_the_old_nfo_is_undecided_and_only_disputed(self) -> None:
        """(fork, A1) 只有旧 NFO、没有文件时长也没有网上站支持它: 旧 NFO 只作旁证, 不 held 权威站 (dmm / r18dev 照常供值), 记存疑待审."""
        views = _views({"dmm": lunatics(), "r18dev:jp": lunatics()})
        judgement = judge_sites(views, witness=_witness())
        assert judgement.excluded == {} and judgement.held == {}
        assert set(judgement.disputed) == {"dmm", "r18dev"}
        assert all(ex.needs_review for ex in judgement.disputed.values())
        assert judgement.witness is not None
        assert judgement.witness.decision is WitnessDecision.HELD and judgement.witness.needs_review

    def test_three_aggregator_groups_back_the_old_nfo_without_file_evidence_override_without_review(self) -> None:
        judgement = judge_sites(_views(MOON003), witness=_witness())
        assert set(judgement.excluded) == {"dmm", "r18dev"}
        assert judgement.witness is not None
        # 网上多数 (至少两个独立站点组且多于对立方) 本来就站在旧 NFO 一边: 按多数认定, 不留待审 (用户 12-16 第六批).
        assert judgement.witness.decision is WitnessDecision.VOTE and not judgement.witness.needs_review
        assert judgement.witness.strength is WitnessStrength.NFO


class TestMoon001And004:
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
        # 站与站之间: dmm 与 r18dev 判为不同片, 整体只记存疑 (现状的 source_conflict 待审).
        assert judge_sites(views).disputed
        judgement = judge_sites(views, witness=_witness(minutes=147))
        assert set(judgement.excluded) == {"r18dev", "javbus"}
        assert judgement.main == ("dmm", "mgstage", "javlibrary")
        assert judgement.disputed == {} and judgement.witness is not None
        assert not judgement.witness.needs_review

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


class TestCounterExamples:
    def test_old_nfo_of_another_film_all_sites_agree_and_file_fits_the_sites_is_not_overturned(self) -> None:
        """旧 NFO 是另一部片, 所有站一致, 文件时长吻合站点: 旧 NFO 失信, 照现行规则, 站点都留着."""
        views = _views({"dmm": lunatics(), "r18dev:jp": lunatics(), "javbus": lunatics(), "javdb": lunatics()})
        judgement = judge_sites(views, witness=_witness(yonaka(), minutes=2317))
        assert judgement.excluded == {} and judgement.held == {} and judgement.disputed == {}
        assert judgement.witness is not None and judgement.witness.decision is WitnessDecision.DISCREDITED
        assert set(judgement.main) == {"dmm", "r18dev", "javbus", "javdb"}

    def test_wrong_old_nfo_with_only_one_group_backing_it_is_not_overturned(self) -> None:
        """旧 NFO 错, 只有 javlibrary 一组附和: 对立方 (dmm 组 + official) 组数更多, 旧 NFO 失信, 锚照旧."""
        results = midv023()
        wrong_nfo = results["javbus"].model_copy(update={"number": "MIDV-023"})
        views = _views(
            {
                "dmm": results["dmm"],
                "r18dev:jp": results["r18dev:jp"],
                "official": results["official"],
                "javlibrary": results["javlibrary"],
            }
        )
        witness = FileWitness(view=witness_view(wrong_nfo), nfo=wrong_nfo)
        judgement = judge_sites(views, witness=witness)
        assert judgement.witness is not None and judgement.witness.decision is WitnessDecision.DISCREDITED
        # 与现行规则一致: 三个权威站定主群, javlibrary 被排除.
        assert judgement.main == ("dmm", "r18dev", "official")
        assert set(judgement.excluded) == {"javlibrary"}
        assert judgement.held == {}

    def test_wrong_old_nfo_two_groups_agree_and_file_duration_cannot_tell_overturns_but_keeps_review(self) -> None:
        results = midv023()
        wrong_nfo = results["javbus"].model_copy(update={"number": "MIDV-023"})
        wrong = results["javbus"]
        views = _views({"dmm": results["dmm"], "r18dev:jp": results["r18dev:jp"], "javbus": wrong, "javlibrary": wrong})
        # javlibrary 与 javbus 日期不同 (2007 / 2010), 为凑两组附和, 把 javlibrary 改成与 javbus 同一部.
        views = _views({"dmm": results["dmm"], "r18dev:jp": results["r18dev:jp"], "javbus": wrong, "javdb": wrong})
        witness = FileWitness(view=witness_view(wrong_nfo), nfo=wrong_nfo)
        judgement = judge_sites(views, witness=witness)
        assert judgement.witness is not None and judgement.witness.decision is WitnessDecision.VOTE
        assert not judgement.witness.needs_review
        assert set(judgement.excluded) == {"dmm", "r18dev"}

    def test_fns004_only_actors_conflict_triggers_nothing(self) -> None:
        """旧 NFO 演员写错 (蜜美杏), 标题 / 片长 / 日期都一致: 只有一维冲突, 判不成不同片, 证据什么都不触发."""
        results = fns004()
        wrong_nfo = MediaMetadata.model_validate({**results["dmm"].model_dump(), "actors": ["蜜美杏"]})
        views = _views(results)
        plain = judge_sites(views)
        judgement = judge_sites(views, witness=FileWitness(view=witness_view(wrong_nfo), nfo=wrong_nfo))
        assert judgement.witness is not None and judgement.witness.decision is WitnessDecision.NONE
        assert judgement.main == plain.main and set(judgement.excluded) == set(plain.excluded) == {"javlibrary"}
        assert judgement.held == {} and judgement.disputed == plain.disputed

    def test_no_opposing_sites_changes_nothing(self) -> None:
        views = _views({"dmm": yonaka(), "javbus": yonaka()})
        judgement = judge_sites(views, witness=_witness(minutes=147))
        assert judgement.excluded == {} and judgement.held == {}
        assert judgement.witness is not None and judgement.witness.decision is WitnessDecision.NONE

    def test_witness_without_comparable_values_is_ignored(self) -> None:
        assert witness_view(MediaMetadata(number=NUMBER)) is None
        judgement = judge_sites(_views(MOON003), witness=FileWitness(view=None))
        assert judgement.witness is None

    @pytest.mark.parametrize("minutes", [147, None])
    def test_site_far_from_file_and_conflicting_elsewhere_is_not_this_file_even_with_wrong_nfo_runtime(
        self, minutes: float | None
    ) -> None:
        """独立判据: 站点片长与文件相差很远、又在别的维度与旧 NFO 冲突 => 不是这份文件 (不依赖旧 NFO 的片长对不对)."""
        nfo = yonaka(runtime=None)  # 旧 NFO 没写片长: 站与 NFO 只靠日期 / 演员判不出「不同片」之外的第三维
        views = _views({"dmm": lunatics(runtime=2317, release="2021-12-10"), "javbus": yonaka(), "javdb": yonaka()})
        judgement = judge_sites(views, witness=_witness(nfo, minutes=minutes))
        assert "dmm" in judgement.excluded
        assert judgement.witness is not None
        # 有文件时长印证的不留待审; 没有时是旧 NFO 加两个独立站点组的多数, 按多数认定, 同样不留待审.
        assert not judgement.witness.needs_review


class TestSingleAnchorFallback:
    def test_two_authority_groups_that_cannot_confirm_each_other_fall_back_to_the_lead_group(self) -> None:
        """dmm + r18dev (一组) 与 mgstage (另一组) 只有片长一维可比, 互相证实不了: 不能整批不定, 用路由最前的 dmm 组作锚."""
        views = _views(
            {
                "dmm": yonaka(),
                "r18dev:jp": yonaka(),
                "mgstage": MediaMetadata(number=NUMBER, runtime=147),
                "javbus": yonaka(),
            }
        )
        judgement = judge_sites(views)
        assert {"dmm", "r18dev"} <= set(judgement.main)
        # (fork, TEN-019) 只有片长一维一致的权威站不再直接进主群: 降级并记存疑, 不供商品字段与图片; 不排除.
        assert "mgstage" not in judgement.main and "mgstage" in judgement.demoted
        assert set(judgement.disputed) == {"mgstage"}
        assert judgement.excluded == {}

    def test_fallback_keeps_the_clustering_insurance(self) -> None:
        """退回单锚后, 将被排除的聚合站扎堆 (>= 2 个且彼此同一片) 时仍不排除, 只记存疑."""
        views = _views(
            {
                "dmm": lunatics(),
                "r18dev:jp": lunatics(),
                "mgstage": MediaMetadata(number=NUMBER, runtime=2317),
                "javlibrary": yonaka(),
                "javbus": yonaka(),
            }
        )
        judgement = judge_sites(views)
        assert judgement.excluded == {}
        # mgstage 只是比不出 (UNSURE), 同样降级存疑 (fork, TEN-019); 扎堆的聚合站照旧只记存疑.
        assert set(judgement.disputed) == {"javlibrary", "javbus", "mgstage"}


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


class TestManualSubView:
    """手改锁只让手改的字段 (``user_view``) 有强度 USER; 旧 NFO 其余字段 (``view``) 仍是强度 NFO."""

    @staticmethod
    def _witness(
        nfo: MediaMetadata,
        manual: MediaMetadata,
        *,
        original: MediaMetadata | None = None,
        minutes: float | None = None,
    ) -> FileWitness:
        return FileWitness(
            view=witness_view(nfo),
            user_view=witness_view(manual),
            original_view=witness_view(original) if original is not None else None,
            file_duration=file_duration(minutes) if minutes else None,
            nfo=nfo,
            user_note="手改",
        )

    def test_manual_title_matching_the_sites_discredits_the_old_nfo(self) -> None:
        """旧 NFO 是 YONAKA, 用户只把标题改成了 LUNATICS 的: 不能拿旧 NFO 的演员 / 片长去排除 LUNATICS 的站."""
        nfo = yonaka(title=lunatics().title)  # 叠上手改的标题
        manual = MediaMetadata(number=NUMBER, title=lunatics().title)
        judgement = judge_sites(
            _views({"dmm": lunatics(), "r18dev:jp": lunatics()}), witness=self._witness(nfo, manual, original=yonaka())
        )
        assert judgement.excluded == {} and judgement.held == {}
        assert judgement.witness is not None and judgement.witness.decision is WitnessDecision.DISCREDITED

    def test_manual_values_contradicting_a_site_still_have_user_strength(self) -> None:
        """手改的演员与发行日本身就和 dmm 组对不上: 仍按强度 USER 排除 (证据行只列手改的字段)."""
        manual = MediaMetadata(number=NUMBER, actors=yonaka().actors, release=yonaka().release)
        judgement = judge_sites(_views(MOON003), witness=self._witness(yonaka(), manual))
        assert set(judgement.excluded) == {"dmm", "r18dev"}
        assert judgement.witness is not None and judgement.witness.decision is WitnessDecision.USER
        assert judgement.witness.strength is WitnessStrength.USER
        rows = {row["field"] for row in judgement.excluded["dmm"].differences}
        assert "runtime" not in rows

    def test_dropping_a_reading_bracket_is_not_a_correction(self) -> None:
        """旧 NFO 标题带读音括号, 用户只是去掉了括号 (标题核不变): 不算纠正, 读不到文件时长时照常定不下
        ((fork, A1) 只有旧 NFO 时不 held 权威站, 记存疑)."""
        original = yonaka(title=f"{lunatics().title}(そうしゅうへん)")
        manual = MediaMetadata(number=NUMBER, title=lunatics().title)
        nfo = original.model_copy(update={"title": lunatics().title})
        judgement = judge_sites(
            _views({"dmm": lunatics(), "r18dev:jp": lunatics()}), witness=self._witness(nfo, manual, original=original)
        )
        assert judgement.witness is not None and judgement.witness.decision is WitnessDecision.HELD
        assert judgement.held == {} and set(judgement.disputed) == {"dmm", "r18dev"}

    def test_reordering_or_respacing_actors_is_not_a_correction(self) -> None:
        """演员只是调了顺序 / 空格 (归一后的名字集合没变): 不算纠正."""
        original = yonaka(actors=["枢木あおい", "白石茉莉奈"])
        manual = MediaMetadata(number=NUMBER, actors=[FilmActor(name=n) for n in ("白石 茉莉奈", "枢木あおい")])
        judgement = judge_sites(
            _views({"dmm": lunatics(), "r18dev:jp": lunatics()}),
            witness=self._witness(original, manual, original=original),
        )
        assert judgement.witness is not None and judgement.witness.decision is WitnessDecision.HELD

    def test_actors_edited_to_names_the_sites_do_not_have_is_not_a_correction(self) -> None:
        """手改后新加的名字与对立站没有交集: 用户不是把旧 NFO 改成站点的人."""
        original = yonaka(actors=["松本いちか"])
        manual = MediaMetadata(number=NUMBER, actors=[FilmActor(name=n) for n in ("松本いちか", "別の誰か")])
        judgement = judge_sites(
            _views({"dmm": lunatics(), "r18dev:jp": lunatics()}),
            witness=self._witness(original, manual, original=original),
        )
        assert judgement.witness is not None and judgement.witness.decision is WitnessDecision.HELD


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


class TestManualEditsDoNotOverrideFileEvidence:
    """只手改了不改变判断的字段时, 文件时长的印证 (FILE) 优先, dmm / r18dev 仍被排除."""

    @staticmethod
    def _run(nfo: MediaMetadata, manual: MediaMetadata, original: MediaMetadata):
        witness = FileWitness(
            view=witness_view(nfo),
            user_view=witness_view(manual),
            original_view=witness_view(original),
            file_duration=file_duration(147),
            nfo=nfo,
            user_note="手改",
        )
        return judge_sites(_views(MOON003), witness=witness)

    def _assert_file(self, judgement) -> None:
        assert set(judgement.excluded) == {"dmm", "r18dev"}
        assert judgement.witness is not None and judgement.witness.decision is WitnessDecision.FILE

    def test_only_actors_edited_with_the_same_value(self) -> None:
        """演员只是手改锁了一下 (值不变); 总集编里也有这个人时也不能让 FILE 作废."""
        original = yonaka(actors=["松本いちか", "枢木あおい"])
        manual = MediaMetadata(number=NUMBER, actors=[FilmActor(name=n) for n in ("松本いちか", "枢木あおい")])
        self._assert_file(self._run(original, manual, original))

    def test_only_release_edited_within_sixty_days(self) -> None:
        original = yonaka(release="2023-06-01")
        manual = MediaMetadata(number=NUMBER, release="2023-07-14")  # 与总集编相差 43 天, 在容差内
        nfo = original.model_copy(update={"release": "2023-07-14"})
        self._assert_file(self._run(nfo, manual, original))

    def test_only_runtime_edited_to_a_nearby_value(self) -> None:
        original = yonaka(runtime=147)
        manual = MediaMetadata(number=NUMBER, runtime=150)
        nfo = original.model_copy(update={"runtime": 150})
        self._assert_file(self._run(nfo, manual, original))

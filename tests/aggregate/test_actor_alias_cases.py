"""(fork, 用户 12-21 第 8 项第 2 轮) 别名「混人」的三类页面组合, 合成数据复现.

审计点名的三位 (改名后旧名作品被署名的、只有旧名署名影片的、库里没有影片的多名熟女) 查下来都不是混人: 各独立来源互相印证同一组名字,
重合的片都是她那一格 (名单里只有她能对上). 这里锁住两件事:

- 这类页面组合里的名字 (含名字规则采用的页面带来的读音、旧名) 照写, 不因「没有第二个来源组」被丢;
- 真正的共演巧合 (多人片里页面那位是另一格, ``FilmRefs.unproven``) 不算作品重合, 页面主名没有别的佐证时整条不用, 别名不写.
"""

from __future__ import annotations

import dataclasses
from collections.abc import Mapping

from amane.aggregate.actor_identity import (
    COSTAR_OVERLAP,
    SHARED_PAGE,
    Evidence,
    FilmCast,
    FilmRefs,
    PageClaim,
    SiteStatus,
    assess_film_overlap,
    build_film_refs,
    identity_key,
    merge_actor_checked,
    resolve_site_results,
    unproven_films,
)
from amane.crawlers.actor import ActorMetadata
from amane.crawlers.parsing import fold_number

ORDER = ["minnano", "avbase", "wikipedia", "javdb", "sougouwiki", "avwiki_perfect", "javdatabase", "wikidata"]


def _refs(numbers: list[str], *, cast_hits: Mapping[str, list[str]] | None = None) -> FilmRefs:
    refs = build_film_refs((n, [], "2020-01-01") for n in numbers)
    hits = tuple((identity_key(name), tuple(films)) for name, films in (cast_hits or {}).items())
    return dataclasses.replace(refs, cast_hits=hits)


def _run(results: Mapping[str, ActorMetadata | None], refs: FilmRefs | Mapping[str, FilmRefs], display: str):
    resolution = resolve_site_results(results, refs, display_name=display, order=ORDER)
    merged = merge_actor_checked(results, resolution, profile_sites=ORDER, image_sites=[])
    return resolution, merged


def _others(prefix: str, count: int) -> list[str]:
    return [f"{prefix}-{i:03d}" for i in range(count)]


class TestRenamedActressWithOldCredits:
    """1506 那一类: 展示名是现名, 库里的影片多半按旧名署名 (名单里只剩旧名一格 -> 影片侧佐证), 作品表大的页面主名是旧名."""

    LIBRARY = _refs(["OLD-001", "OLD-002", "NEW-001"], cast_hits={"旧名あいり": ["OLD-001", "OLD-002"]})
    PAGES: Mapping[str, ActorMetadata] = {
        "minnano": ActorMetadata(
            name="新名あい",
            aliases=["しんめいあい", "Shinmei Ai", "別名一子", "べつめいいちこ", "Betsumei Ichiko", "旧名あいり"],
            film_titles=["タイトル一", "タイトル二"],
            birthday="1995-03-04",
        ),
        "sougouwiki": ActorMetadata(
            name="旧名あいり",
            aliases=["新名あい", "別名一子", "別名二子", "別名三子"],
            film_numbers=["OLD-001", "OLD-002", "NEW-001", *_others("SGW", 150)],
        ),
        "avbase": ActorMetadata(
            name="新名あい",
            current_name="新名あい",
            aliases=["旧名あいり", "別名一子"],
            film_numbers=[*_others("SGW", 7), *_others("AVB", 20)],
            birthday="1995-03-04",
        ),
        "wikipedia": ActorMetadata(name="旧名あいり", aliases=["旧名愛理"], birthday="1995-03-04"),
    }

    def test_names_of_the_same_person_are_all_written(self) -> None:
        resolution, merged = _run(self.PAGES, self.LIBRARY, "新名あい")
        assert all(status is SiteStatus.ACCEPTED for status in resolution.status.values()), resolution.reasons
        assert resolution.assessments["sougouwiki"].evidence is Evidence.CONFIRMED
        for name in ("旧名あいり", "別名一子", "別名二子", "別名三子", "旧名愛理"):
            assert name in merged.aliases
        # 名字规则采用的页面 (minnano) 给的读音与旧名照写: 不要求第二个来源组也列着
        for name in ("しんめいあい", "Shinmei Ai", "べつめいいちこ", "Betsumei Ichiko"):
            assert name in merged.aliases

    def test_costar_coincidence_is_not_evidence(self) -> None:
        """页面那位只是多人片里的共演 (库里同片另一位就叫这个名字): 重合不算, 她的页面也没提这个名字 -> 整条不用, 别名不写."""
        refs = dataclasses.replace(self.LIBRARY, unproven=frozenset({fold_number("OLD-002")}))
        pages = {
            "minnano": self.PAGES["minnano"],
            "sougouwiki": ActorMetadata(
                name="共演花子", aliases=["共演の旧名"], film_numbers=["OLD-002", *_others("CST", 80)]
            ),
        }
        resolution, merged = _run(pages, {"minnano": self.LIBRARY, "sougouwiki": refs}, "新名あい")
        assessment = resolution.assessments["sougouwiki"]
        assert assessment.evidence is not Evidence.CONFIRMED
        assert assessment.detail[COSTAR_OVERLAP] == ["old002"]
        assert resolution.status["sougouwiki"] is not SiteStatus.ACCEPTED
        assert "共演の旧名" not in merged.aliases and "共演花子" not in merged.aliases

    def test_costar_film_counts_when_a_confirmed_page_vouches_the_main_name(self) -> None:
        """页面主名是另一个直接核对通过的页面的主名 (已证实的名字): 不按共演巧合扣片."""
        refs = dataclasses.replace(self.LIBRARY, unproven=frozenset({fold_number("OLD-002")}))
        pages = {
            "sougouwiki": ActorMetadata(name="旧名あいり", film_numbers=["OLD-002", *_others("SGW", 10)]),
            "javdb": ActorMetadata(name="旧名あいり", film_numbers=["OLD-001"]),
        }
        resolution, _ = _run(pages, {"sougouwiki": refs, "javdb": self.LIBRARY}, "新名あい")
        assert resolution.assessments["sougouwiki"].evidence is Evidence.CONFIRMED


class TestOldNameOnlyCredits:
    """1377 那一类: 库里只有两部按旧名署名的影片, 展示名是现名; 大作品表页面 (主名是现名) 列着十几个艺名, 别的站主名是旧名。"""

    LIBRARY = _refs(["BBB-001", "BBB-002"], cast_hits={"旧名じゅん": ["BBB-001", "BBB-002"]})
    MANY: tuple[str, ...] = tuple(f"艺名{i:02d}子" for i in range(12))
    PAGES: Mapping[str, ActorMetadata] = {
        "sougouwiki": ActorMetadata(
            name="現名かえで",
            current_name="現名かえで",
            aliases=["旧名じゅん", *MANY],
            film_numbers=["BBB-001", "BBB-002", *_others("SGW", 147)],
        ),
        "minnano": ActorMetadata(
            name="旧名じゅん", aliases=["きゅうめいじゅん", "Kyumei Jun"], film_titles=["タイトル"]
        ),
        "avwiki_perfect": ActorMetadata(name="旧名じゅん", film_numbers=["BBB-002", "XXX-1"], birthday="1985-05-05"),
        "javdatabase": ActorMetadata(name="Jun Kyumei", film_numbers=["BBB-001", "BBB-002", *_others("JDB", 5)]),
        "avbase": ActorMetadata(
            name="別名椿子",
            aliases=["現名かえで", "旧名じゅん", MANY[0], MANY[1]],
            film_numbers=[*_others("JDB", 5), *_others("AVB", 25)],
            birthday="1985-05-05",
        ),
        "wikipedia": ActorMetadata(name="現名かえで", aliases=["Kaede Genmei"], birthday="1985-05-05"),
    }

    def test_old_name_and_all_stage_names_are_kept(self) -> None:
        resolution, merged = _run(self.PAGES, self.LIBRARY, "現名かえで")
        assert all(status is SiteStatus.ACCEPTED for status in resolution.status.values()), resolution.reasons
        assert resolution.assessments["minnano"].evidence is Evidence.CONFIRMED  # 影片侧佐证: 名单里只剩旧名一格
        for name in ("旧名じゅん", "別名椿子", "きゅうめいじゅん", "Kyumei Jun", "Kaede Genmei", *self.MANY):
            assert name in merged.aliases
        assert merged.birthday == "1985-05-05"


class TestManyNamesWithoutFilms:
    """2599 那一类: 库里这位一部影片都没有 (署名拆错后挂到了别的实体), 各站互相印证同一组名字与生日; 孤立的错人页面不采."""

    PAGES: Mapping[str, ActorMetadata] = {
        "avbase": ActorMetadata(
            name="結城玲子",
            current_name="結城玲子",
            aliases=["結希玲子", "藤岡奈津", "三上夕子", "美咲礼子"],
            film_numbers=_others("AVB", 30),
            birthday="1967-01-28",
        ),
        "minnano": ActorMetadata(
            name="結希玲子",
            aliases=["ゆうきれいこ", "Yuki Reiko", "美咲礼子", "池口紀子", "結城玲子", "三上夕子", "藤岡奈津"],
            film_titles=["タイトル"],
            birthday="1967-01-28",
        ),
        "sougouwiki": ActorMetadata(
            name="藤岡奈津",
            aliases=["結希玲子", "美咲礼子", "結城玲子", "三上夕子", "斉藤れいこ", "笠原由紀"],
            film_numbers=_others("SGW", 101),
        ),
        "wikipedia": ActorMetadata(name="三上夕子", aliases=["Yūko Mikami", "結城玲子"], birthday="1967-01-28"),
        "javdb": ActorMetadata(name="全然違う人", aliases=["違う人の別名"], birthday="1999-09-09"),
    }

    def test_consistent_names_are_kept_and_isolated_page_is_not_used(self) -> None:
        resolution, merged = _run(self.PAGES, FilmRefs(), "結城玲子")
        for site in ("avbase", "minnano", "sougouwiki", "wikipedia"):
            assert resolution.status[site] is SiteStatus.ACCEPTED, (site, resolution.reasons.get(site))
        assert resolution.status["javdb"] is not SiteStatus.ACCEPTED
        for name in (
            "結希玲子",
            "藤岡奈津",
            "三上夕子",
            "美咲礼子",
            "池口紀子",
            "斉藤れいこ",
            "笠原由紀",
            "ゆうきれいこ",
            "Yuki Reiko",
        ):
            assert name in merged.aliases
        assert "違う人の別名" not in merged.aliases and "全然違う人" not in merged.aliases
        assert merged.birthday == "1967-01-28"


class TestFarBirthdayName:
    """别名对应的人生日与她 (强来源: 两个作品核对通过的独立来源组一致) 相差 5 年以上: 不写; 她名字的读音照写."""

    def test_name_of_a_page_far_from_the_strong_birthday_is_not_written(self) -> None:
        numbers = ["AAA-001", "AAA-002"]
        pages = {
            "avbase": ActorMetadata(name="花野つぼみ", birthday="1990-05-05", film_numbers=numbers),
            "javdb": ActorMetadata(name="花野つぼみ", birthday="1990-05-05", film_numbers=numbers),
            "wikipedia": ActorMetadata(name="同名の別人", birthday="1967-01-28"),
            "minnano": ActorMetadata(
                name="花野つぼみ", aliases=["はなのつぼみ", "Hanano Tsubomi", "同名の別人", "本物の旧名"]
            ),
        }
        resolution, merged = _run(pages, _refs(numbers), "花野つぼみ")
        assert resolution.strong_birth_year == 1990
        assert "同名の別人" not in merged.aliases
        assert {"はなのつぼみ", "Hanano Tsubomi", "本物の旧名"} <= set(merged.aliases)
        assert identity_key("同名の別人") in resolution.far_birthday_names


class TestUnprovenFilms:
    """``unproven_films``: 多人片里哪些重合片不能证明页面就是她."""

    HER = frozenset({identity_key("新名あい")})

    def _cast(self, costars: list[list[str]], *lists: list[str]) -> FilmCast:
        keys = tuple(frozenset(identity_key(n) for n in names) for names in costars)
        return FilmCast(fold_number("MMM-001"), keys, tuple(frozenset(identity_key(n) for n in lst) for lst in lists))

    def test_rules(self) -> None:
        page = "旧名あいり"
        cases = {
            "page-name-is-a-costar": (self._cast([["旧名あいり"]], ["新名あい", "旧名あいり"]), True),
            "listed-next-to-her-verified-name": (
                self._cast([["共演花子"]], ["新名あい", "旧名あいり", "共演花子"]),
                True,
            ),
            "the-only-unmatched-slot-is-hers": (self._cast([["共演花子"]], ["旧名あいり", "共演花子"]), False),
            "two-unmatched-slots": (self._cast([["共演花子"]], ["旧名あいり", "誰か", "共演花子"]), True),
            "page-name-not-listed": (self._cast([["共演花子"]], ["新名あい", "共演花子"]), False),
        }
        for case, (film, unproven) in cases.items():
            assert bool(unproven_films([film], page, self.HER)) is unproven, case
        # 页面主名是她已证实的名字: 一部都不扣
        film = cases["page-name-is-a-costar"][0]
        assert unproven_films([film], "新名あい", self.HER) == frozenset()


class TestSymmetricPageClaims:
    """(第 2 轮) 同一外部页两位都认领: 各自按同一条规则判, 结果与谁先处理无关."""

    PAGE = ActorMetadata(name="長谷川みく", film_numbers=["ZZZ-001"], provider_ids={"javdatabase": "hasegawa-miku"})

    def _status(self, display: str, refs: FilmRefs, claims: list[PageClaim]):
        resolution = resolve_site_results(
            {"javdatabase": self.PAGE},
            refs,
            display_name=display,
            order=["javdatabase"],
            page_claims={"javdatabase": claims},
            page_ids={"javdatabase": {"javdatabase": "hasegawa-miku"}},
        )
        return resolution.status["javdatabase"], resolution.assessments["javdatabase"].detail

    def test_neither_has_evidence_both_held(self) -> None:
        a, _ = self._status("甲野みく", _refs(["AAA-001"]), [PageClaim(2, "乙野みく", False)])
        b, _ = self._status("乙野みく", _refs(["BBB-001"]), [PageClaim(1, "甲野みく", False)])
        assert a is SiteStatus.HELD and b is SiteStatus.HELD

    def test_both_have_evidence_both_keep_and_neither_writes_the_page_ids(self) -> None:
        a, detail_a = self._status("甲野みく", _refs(["ZZZ-001"]), [PageClaim(2, "乙野みく", True)])
        b, detail_b = self._status("乙野みく", _refs(["ZZZ-001"]), [PageClaim(1, "甲野みく", True)])
        assert a is SiteStatus.ACCEPTED and b is SiteStatus.ACCEPTED
        assert detail_a[SHARED_PAGE] is True and detail_b[SHARED_PAGE] is True

    def test_one_has_evidence_only_she_keeps_it(self) -> None:
        a, detail_a = self._status("甲野みく", _refs(["ZZZ-001"]), [PageClaim(2, "乙野みく", False)])
        b, _ = self._status("乙野みく", _refs(["BBB-001"]), [PageClaim(1, "甲野みく", True)])
        assert a is SiteStatus.ACCEPTED and SHARED_PAGE not in detail_a
        assert b is SiteStatus.HELD

    def test_page_naming_both_display_names_is_a_same_person_claim(self) -> None:
        page = ActorMetadata(name="甲野みく", aliases=["乙野みく"], film_numbers=["ZZZ-001"])
        resolution = resolve_site_results(
            {"avbase": page},
            _refs(["ZZZ-001"]),
            display_name="甲野みく",
            order=["avbase"],
            page_claims={"avbase": [PageClaim(2, "乙野みく", True)]},
        )
        assert [(site, claim.actor_id) for site, claim in resolution.same_person_claims] == [("avbase", 2)]


def test_generic_credit_is_not_cast_evidence() -> None:
    """影片署名是只有名的短假名 (ひな), 页面主名也是它: 同名的人多, 不算影片侧佐证; 全名照算."""
    refs = _refs(["AAA-001"], cast_hits={"ひな": ["AAA-001"], "永井みひな": ["AAA-001"]})
    generic = assess_film_overlap(ActorMetadata(name="ひな", film_numbers=_others("ZZZ", 5)), refs)
    assert generic.evidence is not Evidence.CONFIRMED
    full = assess_film_overlap(ActorMetadata(name="永井みひな", film_numbers=_others("ZZZ", 5)), refs)
    assert full.evidence is Evidence.CONFIRMED

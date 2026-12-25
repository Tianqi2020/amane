"""资源跳过 PR 复审第 2 轮的修补: 占位图表补漏、待审清单文件不丢裁决、没带判据的入口兜底、大小下限的校准范围、
重裁保留 ``sr_legacy``、同网址后来被采用时清掉旧疑似项、重下被拒的节流、时区比较、点边界、同哈希线索、哈希集缓存."""

import json
from pathlib import Path
from typing import cast

import pytest

from amane.media import ResourceStore
from amane.media import placeholders as ph
from amane.media.placeholder_scan import RowInfo, Usage, evaluate_rows, scan_stored_resources
from amane.media.placeholders import (
    HostRule,
    LedgerUnwritable,
    PlaceholderLedger,
    SizePolicy,
    extrafanart_kind,
    host_matches,
    placeholder_sizes,
    rules_for_host,
    size_calibrated,
    size_policy_from_config,
)
from amane.net.http import RemoteInfo, WebClient
from tests.media.test_placeholders import _img, _sha
from tests.media.test_resource_recheck import IMG, VID, _age_check, _Client, _png, _row, _wc

pytestmark = pytest.mark.placeholder_size

DMM_PS = "https://pics.dmm.co.jp/digital/video/rbk00012/rbk00012ps.jpg"
DMM_COVER = "https://awsimgsrc.dmm.co.jp/pics_dig/digital/video/abc00001/abc00001pl.jpg"
OTHER_COVER = "https://unknown-host.example/c.jpg"  # 表里没有的主机: 默认下限没在这里校准过
NOW_PRINTING_SHA = "373c167c1e71cf0740cfad63dcec89641dd33ca69fe19a31e4ba6449759f35b8"
POLICY = SizePolicy()
COVER_URL = "https://unknown-host.example/t.jpg"  # 未校准主机: 小图照常采用, 测的是调用时传的类别


# --------------------------------------------------------------------------- 第 1 条


class TestNowPrintingPoster:
    def test_in_table_with_size_and_source_note(self) -> None:
        assert NOW_PRINTING_SHA in ph.known_placeholder_sha256()
        assert 3424 in placeholder_sizes(DMM_PS)
        dmm = next(r for r in ph.HOST_RULES if "dmm.co.jp" in r.hosts)
        assert dmm.sha256[NOW_PRINTING_SHA] == 3424
        assert "实测 2026-12-12" in dmm.source  # 来源与日期写在表里, 方便以后加站

    def test_shared_hash_across_numbers_is_listed_as_lead(self) -> None:
        shared = "7" * 64
        rows = [
            RowInfo("https://s/a-ps.jpg", 9000, shared),
            RowInfo("https://s/b-ps.jpg", 9000, shared),
            RowInfo("https://s/c-ps.jpg", 9000, "8" * 64),  # 独一份的不列
        ]
        usages = {
            "https://s/a-ps.jpg": [Usage("poster", "poster_urls", number="RBK-012")],
            "https://s/b-ps.jpg": [Usage("poster", "poster_urls", number="MIDE-443")],
            "https://s/c-ps.jpg": [Usage("poster", "poster_urls", number="ABC-001")],
        }
        report = evaluate_rows(rows, usages, policy=POLICY)
        assert {h.url for h in report.shared} == {"https://s/a-ps.jpg", "https://s/b-ps.jpg"}
        assert {h.why for h in report.shared} == {"shared_hash"}
        assert report.placeholders == report.suspects == []

    def test_actor_portrait_reused_as_still_is_not_a_lead(self) -> None:
        shared = "7" * 64
        rows = [RowInfo("https://s/face.jpg", 9000, shared), RowInfo("https://s/still.jpg", 9000, shared)]
        usages = {
            "https://s/face.jpg": [Usage("actor", "image_urls", actor="甲")],
            "https://s/still.jpg": [Usage("fanart", "extrafanart_urls", number="ABC-001")],
        }
        assert evaluate_rows(rows, usages, policy=POLICY).shared == []

    def test_avatar_shared_by_actors_stays_a_lead_when_one_film_uses_it_as_still(self) -> None:
        shared = "7" * 64
        rows = [RowInfo(f"https://s/{n}.jpg", 9000, shared) for n in ("a", "b", "still")]
        usages = {
            "https://s/a.jpg": [Usage("actor", "image_urls", actor="甲")],
            "https://s/b.jpg": [Usage("actor", "image_urls", actor="乙")],
            "https://s/still.jpg": [Usage("fanart", "extrafanart_urls", number="ABC-001")],
        }
        assert len(evaluate_rows(rows, usages, policy=POLICY).shared) == 3

    def test_same_number_or_confirmed_normal_or_known_placeholder_not_listed(self) -> None:
        shared = "7" * 64
        rows = [RowInfo("https://s/a.jpg", 9000, shared), RowInfo("https://s/b.jpg", 9000, shared)]
        same_number = {
            "https://s/a.jpg": [Usage("poster", "poster_urls", number="ABC-001")],
            "https://s/b.jpg": [Usage("cover", "thumb_urls", number="ABC-001")],
        }
        assert evaluate_rows(rows, same_number, policy=POLICY).shared == []
        two = {
            "https://s/a.jpg": [Usage("poster", "poster_urls", number="ABC-001")],
            "https://s/b.jpg": [Usage("poster", "poster_urls", number="ABC-002")],
        }
        assert evaluate_rows(rows, two, policy=POLICY, confirmed_normal=frozenset({shared})).shared == []
        known = [RowInfo("https://s/a.jpg", 3424, NOW_PRINTING_SHA), RowInfo("https://s/b.jpg", 3424, NOW_PRINTING_SHA)]
        report = evaluate_rows(known, two, policy=POLICY)
        assert len(report.placeholders) == 2
        assert report.shared == []  # 已命中占位表的不重复列

    def test_actor_avatars_shared_by_different_actors_are_leads(self) -> None:
        shared = "9" * 64
        rows = [RowInfo("https://s/x.jpg", 4000, shared), RowInfo("https://s/y.jpg", 4000, shared)]
        usages = {
            "https://s/x.jpg": [Usage("actor", "image_urls", actor="甲")],
            "https://s/y.jpg": [Usage("actor", "image_urls", actor="乙")],
        }
        assert len(evaluate_rows(rows, usages, policy=POLICY).shared) == 2


# --------------------------------------------------------------------------- 第 3 条


def _ledger(tmp_path: Path) -> PlaceholderLedger:
    return PlaceholderLedger(tmp_path)


def _corrupt_files(tmp_path: Path) -> list[Path]:
    return sorted(tmp_path.glob("placeholder_review.json.corrupt-*"))


GOOD = {
    "suspects": {},
    "confirmed_placeholder": {"a" * 64: {"at": "2026-12-12T00:00:00+00:00", "url": "https://s/x.jpg", "size": 777}},
    "confirmed_normal": {"b" * 64: {"at": "2026-12-12T00:00:00+00:00"}},
}


class TestLedgerCorruption:
    @pytest.mark.parametrize(
        "text",
        [
            '{"suspects": {',  # JSON 语法错
            "[1, 2, 3]",  # 顶层不是对象
            '{"suspects": [], "confirmed_normal": {}}',  # 段不是对象 (list)
            '{"confirmed_placeholder": "oops"}',  # 段是字符串
            "\xff\xfe not utf8",  # 写成别的编码
        ],
    )
    def test_bad_file_is_preserved_aside_then_ledger_starts_empty(self, tmp_path: Path, text: str) -> None:
        path = tmp_path / PlaceholderLedger.FILENAME
        raw = text.encode("latin-1") if text.startswith("\xff") else text.encode()
        path.write_bytes(raw)
        ledger = _ledger(tmp_path)
        assert ledger.confirmed_placeholder() == frozenset()  # 读不抛
        assert ledger.snapshot()["suspects"] == {}
        kept = _corrupt_files(tmp_path)
        assert len(kept) == 1
        assert kept[0].read_bytes() == raw  # 原样保留
        assert not path.exists()
        ledger.add_suspect("https://s/x.jpg", "cover", 500, "c" * 64, "min_bytes")  # 之后可以正常写
        assert "https://s/x.jpg" in json.loads(path.read_text(encoding="utf-8"))["suspects"]
        assert kept[0].read_bytes() == raw

    def test_user_verdicts_are_never_overwritten_by_a_write_after_corruption(self, tmp_path: Path) -> None:
        """用户裁决在一份语法坏掉的文件里: 写之前先改名保留, 裁决原文还在 (不被新内容覆盖)."""
        path = tmp_path / PlaceholderLedger.FILENAME
        broken = json.dumps(GOOD, ensure_ascii=False)[:-2]  # 截断
        path.write_text(broken, encoding="utf-8")
        ledger = _ledger(tmp_path)
        ledger.add_suspect("https://s/x.jpg", "cover", 500, "c" * 64, "min_bytes")
        assert [p.read_text(encoding="utf-8") for p in _corrupt_files(tmp_path)] == [broken]
        assert "a" * 64 in broken  # 裁决文字完整留在保留的那份里

    def test_two_corruptions_in_the_same_second_keep_both(self, tmp_path: Path) -> None:
        ledger = _ledger(tmp_path)
        for n in range(2):
            (tmp_path / PlaceholderLedger.FILENAME).write_text(f"broken {n}", encoding="utf-8")
            ledger._cache, ledger._stamp = None, None
            ledger.snapshot()
        assert sorted(p.read_text(encoding="utf-8") for p in _corrupt_files(tmp_path)) == ["broken 0", "broken 1"]

    def test_rename_failure_refuses_to_write_and_leaves_file_alone(
        self, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        path = tmp_path / PlaceholderLedger.FILENAME
        path.write_text("{ broken", encoding="utf-8")
        ledger = _ledger(tmp_path)
        real = Path.replace

        def no_rename(self: Path, target: str | Path) -> Path:
            if ".corrupt-" in str(target):
                raise PermissionError("locked")
            return real(self, target)

        monkeypatch.setattr(Path, "replace", no_rename)
        assert ledger.confirmed_normal() == frozenset()  # 读照常 (按空), 不抛
        with pytest.raises(LedgerUnwritable):
            ledger.add_suspect("https://s/x.jpg", "cover", 500, "c" * 64, "min_bytes")
        with pytest.raises(LedgerUnwritable):
            ledger.confirm("d" * 64, "normal")
        assert path.read_text(encoding="utf-8") == "{ broken"  # 没被覆盖

    def test_transient_read_error_is_not_corruption(self, tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
        """文件只是暂时读不了 (被占用): 不改名、读不抛、写被拒; 恢复后一切照旧."""
        path = tmp_path / PlaceholderLedger.FILENAME
        path.write_text(json.dumps(GOOD), encoding="utf-8")
        ledger = _ledger(tmp_path)
        assert ledger.confirmed_placeholder() == frozenset({"a" * 64})
        path.write_text(json.dumps(GOOD) + " ", encoding="utf-8")  # mtime / 大小变了, 要重读
        real = Path.read_text

        def locked(self: Path, *a: object, **k: object) -> str:
            if self.name == PlaceholderLedger.FILENAME:
                raise PermissionError("in use")
            return real(self, *a, **k)  # type: ignore[arg-type]

        monkeypatch.setattr(Path, "read_text", locked)
        assert ledger.confirmed_placeholder() == frozenset({"a" * 64})  # 用上次读到的
        with pytest.raises(LedgerUnwritable):
            ledger.add_suspect("https://s/x.jpg", "cover", 500, "c" * 64, "min_bytes")
        assert _corrupt_files(tmp_path) == []
        monkeypatch.undo()
        ledger.add_suspect("https://s/x.jpg", "cover", 500, "c" * 64, "min_bytes")
        data = json.loads(path.read_text(encoding="utf-8"))
        assert "a" * 64 in data["confirmed_placeholder"]  # 裁决还在

    def test_transient_stat_error_then_unchanged_file_allows_writes(
        self, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        """stat 偶然失败一次后文件没变 (走缓存命中): 拒写状态要解除, 不能一直 503 到重启."""
        path = tmp_path / PlaceholderLedger.FILENAME
        path.write_text(json.dumps(GOOD), encoding="utf-8")
        ledger = _ledger(tmp_path)
        assert ledger.confirmed_placeholder() == frozenset({"a" * 64})
        real = Path.stat

        def flaky(self: Path, *a: object, **k: object):
            if self.name == PlaceholderLedger.FILENAME:
                raise PermissionError("in use")
            return real(self, *a, **k)  # type: ignore[arg-type]

        monkeypatch.setattr(Path, "stat", flaky)
        with pytest.raises(LedgerUnwritable):
            ledger.add_suspect("https://s/x.jpg", "cover", 500, "c" * 64, "min_bytes")
        monkeypatch.undo()
        ledger.add_suspect("https://s/x.jpg", "cover", 500, "c" * 64, "min_bytes")
        data = json.loads(path.read_text(encoding="utf-8"))
        assert "https://s/x.jpg" in data["suspects"] and "a" * 64 in data["confirmed_placeholder"]
        assert "https://s/x.jpg" in data["suspects"]

    def test_bad_entries_inside_valid_file_do_not_break_writes(self, tmp_path: Path) -> None:
        path = tmp_path / PlaceholderLedger.FILENAME
        path.write_text(
            json.dumps(
                {"suspects": {"u": "not a dict", "v": {"sha256": "e" * 64, "url": "v"}}, "confirmed_normal": {}}
            ),
            encoding="utf-8",
        )
        ledger = _ledger(tmp_path)
        assert ledger.confirm("e" * 64, "normal") == 1  # 坏条目不抛, 照样裁决
        assert not ledger.is_suspect("u", "x")
        assert "e" * 64 in ledger.confirmed_normal()


class TestLedgerSave:
    def test_replace_is_retried_on_permission_error(self, tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
        monkeypatch.setattr(ph.time, "sleep", lambda _s: None)
        real = Path.replace
        calls: list[str] = []

        def flaky(self: Path, target: str | Path) -> Path:
            if self.name.endswith(".tmp"):
                calls.append("replace")
                if len(calls) < 3:
                    raise PermissionError("busy")
            return real(self, target)

        monkeypatch.setattr(Path, "replace", flaky)
        ledger = _ledger(tmp_path)
        ledger.add_suspect("https://s/x.jpg", "cover", 500, "c" * 64, "min_bytes")
        assert len(calls) == 3
        assert "https://s/x.jpg" in ledger.snapshot()["suspects"]
        assert list(tmp_path.glob("*.tmp")) == []

    def test_failure_removes_temp_file_and_raises(self, tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
        monkeypatch.setattr(ph.time, "sleep", lambda _s: None)

        def busy(self: Path, target: str | Path) -> Path:
            raise PermissionError("busy")

        monkeypatch.setattr(Path, "replace", busy)
        ledger = _ledger(tmp_path)
        with pytest.raises(PermissionError):
            ledger.add_suspect("https://s/x.jpg", "cover", 500, "c" * 64, "min_bytes")
        assert list(tmp_path.glob("*.tmp")) == []

    @pytest.mark.asyncio
    async def test_unwritable_ledger_does_not_change_the_rejection(
        self, resource_store: ResourceStore, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        """清单写不进去只告警, 「这次不采用」的结论照旧 (取图不抛)."""

        def boom(*_a: object, **_k: object) -> None:
            raise LedgerUnwritable("nope")

        monkeypatch.setattr(resource_store.ledger, "add_suspect", boom)
        got = await resource_store.acquire(
            DMM_COVER, _wc(_Client(_img(900))), kind="cover", size_policy=size_policy_from_config(_scraping())
        )
        assert got is None
        assert await resource_store.get_by_url(DMM_COVER) is None

    @pytest.mark.asyncio
    async def test_corrupt_ledger_file_does_not_stop_image_fetching(self, resource_store: ResourceStore) -> None:
        resource_store.ledger.path.write_text("{ not json", encoding="utf-8")
        path = await resource_store.acquire(IMG, _wc(_Client(_png())), kind="actor", size_policy=POLICY)
        assert path is not None  # 清单坏了, 取图照常
        assert _corrupt_files(resource_store.ledger.path.parent)  # 坏文件被留了下来


def _scraping():
    from amane.config import ScrapingConfig

    return ScrapingConfig()


# --------------------------------------------------------------------------- 第 2 条 (store 兜底)


class TestBackstopWithoutPolicy:
    @pytest.mark.asyncio
    async def test_listed_suspect_is_not_adopted_by_policyless_callers(self, resource_store: ResourceStore) -> None:
        content = _img(900)
        policy = size_policy_from_config(_scraping())
        assert await resource_store.acquire(DMM_COVER, _wc(_Client(content)), kind="cover", size_policy=policy) is None
        assert resource_store.ledger.is_suspect(DMM_COVER, _sha(content))
        # 没带判据的入口 (图片代理、resolve_source 等): 同网址同哈希的疑似项也不采用
        assert await resource_store.acquire(DMM_COVER, _wc(_Client(content))) is None
        assert await resource_store.get_by_url(DMM_COVER) is None
        assert await resource_store.resolve_source(DMM_COVER, _wc(_Client(content))) is None

    @pytest.mark.asyncio
    async def test_confirmed_normal_is_adopted_again(self, resource_store: ResourceStore) -> None:
        content = _img(900)
        policy = size_policy_from_config(_scraping())
        await resource_store.acquire(DMM_COVER, _wc(_Client(content)), kind="cover", size_policy=policy)
        resource_store.ledger.confirm(_sha(content), "normal")
        assert await resource_store.acquire(DMM_COVER, _wc(_Client(content))) is not None

    @pytest.mark.asyncio
    async def test_different_bytes_at_same_url_are_not_blocked(self, resource_store: ResourceStore) -> None:
        policy = size_policy_from_config(_scraping())
        await resource_store.acquire(DMM_COVER, _wc(_Client(_img(900))), kind="cover", size_policy=policy)
        assert await resource_store.acquire(DMM_COVER, _wc(_Client(_img(30000))), kind="cover") is not None

    @pytest.mark.asyncio
    async def test_a_given_policy_is_authoritative(self, resource_store: ResourceStore) -> None:
        """带了判据的以判据为准: 用户把下限调低后, 同一张图就能被采用."""
        content = _img(900)
        await resource_store.acquire(
            DMM_COVER, _wc(_Client(content)), kind="cover", size_policy=size_policy_from_config(_scraping())
        )
        lax = _scraping()
        lax.placeholder_min_bytes.cover = 0
        got = await resource_store.acquire(
            DMM_COVER, _wc(_Client(content)), kind="cover", size_policy=size_policy_from_config(lax)
        )
        assert got is not None


# --------------------------------------------------------------------------- 第 4 条


class TestDerivedKeepsLegacy:
    @pytest.mark.asyncio
    async def test_remake_keeps_sr_legacy_and_uses_retrying_replace(
        self, resource_store: ResourceStore, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        from amane.media import resource_store as rs

        async def run(dest: Path) -> bool:
            dest.write_bytes(_png("red"))
            return True

        first = await resource_store.acquire_derived(IMG, "crop", "0.7", run)
        assert first is not None
        legacy = {
            "file": {"path": "legacy/ab/x.jpg"},
            "params": {"scale": 2},
            "archived_at": "2026-12-01T00:00:00+00:00",
        }
        assert await resource_store.patch_meta(first.url, set_={"sr_legacy": legacy, "sr_recrop": True})
        used: list[Path] = []
        real = rs._replace_with_retry

        async def spy(src: Path, dst: Path) -> None:
            used.append(dst)
            await real(src, dst)

        monkeypatch.setattr(rs, "_replace_with_retry", spy)

        async def run_blue(dest: Path) -> bool:
            dest.write_bytes(_png("blue"))
            return True

        again = await resource_store.acquire_derived(IMG, "crop", "0.7", run_blue)
        assert again is not None
        meta = (await _row(resource_store, first.url)).meta
        assert meta["sr_legacy"] == legacy  # 重裁不丢另存的旧超分结果
        assert meta["op"] == "crop"
        assert "sr_recrop" not in meta
        assert used  # 改名走带重试的那条


# --------------------------------------------------------------------------- 第 6 条


class TestCalibrationScope:
    @pytest.mark.parametrize(
        ("url", "expected"),
        [
            ("https://awsimgsrc.dmm.co.jp/a.jpg", True),
            ("https://pics.dmm.co.jp/a.jpg", True),
            ("https://cdn.up-timely.com/a.jpg", True),
            ("https://image.mgstage.com/a.jpg", True),
            ("https://www.prestige-av.com/a.jpg", True),
            ("https://www.javbus.com/a.jpg", False),
            ("https://www.minnano-av.com/a.jpg", False),
            ("https://unknown-host.example/a.jpg", False),
            ("https://notdmm.com/a.jpg", False),
        ],
    )
    def test_size_calibrated(self, url: str, expected: bool) -> None:
        assert size_calibrated(url) is expected

    @pytest.mark.asyncio
    async def test_small_image_from_uncalibrated_host_is_adopted_and_listed(
        self, resource_store: ResourceStore
    ) -> None:
        content = _img(900)
        policy = size_policy_from_config(_scraping())
        got = await resource_store.acquire(OTHER_COVER, _wc(_Client(content)), kind="cover", size_policy=policy)
        assert got is not None  # 照常采用
        entry = resource_store.ledger.snapshot()["suspects"][OTHER_COVER]
        assert entry["reason"] == "uncalibrated_small"
        assert entry["size"] == 900
        assert entry["sha256"] == _sha(content)

    @pytest.mark.asyncio
    async def test_uncalibrated_listing_is_not_a_rejection_basis(self, resource_store: ResourceStore) -> None:
        """未校准主机上照常采用的小图, 之后文件丢了没带判据地重下, 同样采用 (清单只是请用户裁决)."""
        content = _img(900)
        policy = size_policy_from_config(_scraping())
        path = await resource_store.acquire(OTHER_COVER, _wc(_Client(content)), kind="cover", size_policy=policy)
        assert path is not None
        path.unlink()
        assert await resource_store.acquire(OTHER_COVER, _wc(_Client(content))) is not None

    @pytest.mark.asyncio
    async def test_confirmed_normal_hash_is_not_listed_at_all(self, resource_store: ResourceStore) -> None:
        content = _img(900)
        resource_store.ledger.confirm(_sha(content), "normal")
        policy = size_policy_from_config(_scraping())
        assert await resource_store.acquire(OTHER_COVER, _wc(_Client(content)), kind="cover", size_policy=policy)
        assert OTHER_COVER not in resource_store.ledger.snapshot()["suspects"]

    @pytest.mark.asyncio
    async def test_ratio_still_rejects_on_uncalibrated_host(self, resource_store: ResourceStore) -> None:
        """比例判据 (同网址重下小于旧文件一半) 不依赖主机校准, 仍然不替换."""
        policy = size_policy_from_config(_scraping())
        client = _Client(_img(30000))
        path = await resource_store.acquire(OTHER_COVER, _wc(client), kind="cover", size_policy=policy)
        assert path is not None
        await _age_check(resource_store, OTHER_COVER, 48)
        client.head = RemoteInfo(25000, "e2", "lm2", None)
        client.content = _img(9000)
        await resource_store.acquire(OTHER_COVER, _wc(client), kind="cover", size_policy=policy, recheck_hours=24)
        assert (await _row(resource_store, OTHER_COVER)).size == 30000

    @pytest.mark.asyncio
    async def test_calibrated_host_still_rejects(self, resource_store: ResourceStore) -> None:
        policy = size_policy_from_config(_scraping())
        assert (
            await resource_store.acquire(DMM_COVER, _wc(_Client(_img(900))), kind="cover", size_policy=policy) is None
        )
        assert resource_store.ledger.snapshot()["suspects"][DMM_COVER]["reason"] == "min_bytes"

    @pytest.mark.asyncio
    async def test_scan_lists_uncalibrated_rows_with_lead_reason(self, resource_store: ResourceStore) -> None:
        from amane.media.placeholder_scan import ScanHit

        class _Repo:
            async def image_url_rows(self, after_id: int, _limit: int):
                return [] if after_id else [(1, "ABC-001", [], [OTHER_COVER], {})]

            async def actor_image_rows(self, _after_id: int, _limit: int):
                return []

        await resource_store.acquire(OTHER_COVER, _wc(_Client(_img(900))))  # 无判据地存进库
        report = await scan_stored_resources(resource_store, cast("object", _Repo()), policy=POLICY, mark=True)  # type: ignore[arg-type]
        hit = next(h for h in report.suspects if h.url == OTHER_COVER)
        assert isinstance(hit, ScanHit)
        assert resource_store.ledger.snapshot()["suspects"][OTHER_COVER]["reason"] == "uncalibrated_small"


# --------------------------------------------------------------------------- 第 8 条


class TestStaleSuspectDropped:
    @pytest.mark.asyncio
    async def test_later_normal_adoption_removes_the_old_suspect(self, resource_store: ResourceStore) -> None:
        policy = size_policy_from_config(_scraping())
        assert (
            await resource_store.acquire(DMM_COVER, _wc(_Client(_img(900))), kind="cover", size_policy=policy) is None
        )
        assert DMM_COVER in resource_store.ledger.snapshot()["suspects"]
        got = await resource_store.acquire(DMM_COVER, _wc(_Client(_img(60000))), kind="cover", size_policy=policy)
        assert got is not None
        assert DMM_COVER not in resource_store.ledger.snapshot()["suspects"]

    @pytest.mark.asyncio
    async def test_other_urls_suspects_are_untouched(self, resource_store: ResourceStore) -> None:
        resource_store.ledger.add_suspect("https://s/other.jpg", "cover", 500, "c" * 64, "min_bytes")
        assert await resource_store.acquire(IMG, _wc(_Client(_png()))) is not None
        assert "https://s/other.jpg" in resource_store.ledger.snapshot()["suspects"]


# --------------------------------------------------------------------------- 第 9 条


class TestRejectedRedownloadThrottle:
    async def _lose_file(self, store: ResourceStore, url: str) -> None:
        path = store.full_path(await _row(store, url))
        path.unlink()

    @pytest.mark.asyncio
    async def test_missing_file_redownload_gets_404_is_throttled(self, resource_store: ResourceStore) -> None:
        client = _Client(_png())
        await resource_store.acquire(IMG, _wc(client))
        await self._lose_file(resource_store, IMG)
        client.fail_status = [404]
        assert await resource_store.acquire(IMG, _wc(client), recheck_hours=24) is None
        remote = (await _row(resource_store, IMG)).meta["remote"]
        assert remote["check"] == "source_gone"
        assert remote["checked_at"]
        assert len(client.downloads) == 2
        # 核对间隔内再取: 不再去撞上游
        assert await resource_store.acquire(IMG, _wc(client), recheck_hours=24) is None
        assert len(client.downloads) == 2
        # 0 小时: 每次都试
        assert await resource_store.acquire(IMG, _wc(client), recheck_hours=0) is None
        assert len(client.downloads) == 3
        # 上游恢复: 间隔过了就能重下
        await _age_check(resource_store, IMG, 48)
        client.fail_status = None
        assert await resource_store.acquire(IMG, _wc(client), recheck_hours=24) is not None

    @pytest.mark.asyncio
    async def test_corrupt_file_redownload_gets_placeholder_is_throttled(
        self, resource_store: ResourceStore, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        client = _Client(_png())
        path = await resource_store.acquire(IMG, _wc(client))
        assert path is not None
        path.write_bytes(path.read_bytes()[:-5])  # 损坏
        client.content = _img(300, "green")
        rule = HostRule(hosts=("s",), source="test", sha256={_sha(client.content): 300})
        monkeypatch.setattr(ph, "HOST_RULES", (*ph.HOST_RULES, rule))
        assert await resource_store.acquire(IMG, _wc(client), recheck_hours=24) is None
        assert (await _row(resource_store, IMG)).meta["remote"]["check"] == "source_gone"
        n = len(client.downloads)
        assert await resource_store.acquire(IMG, _wc(client), recheck_hours=24) is None
        assert len(client.downloads) == n

    @pytest.mark.asyncio
    async def test_transient_network_failure_is_not_throttled(self, resource_store: ResourceStore) -> None:
        client = _Client(_png())
        await resource_store.acquire(IMG, _wc(client))
        await self._lose_file(resource_store, IMG)
        client.fail_status = []  # 网络错, 没有状态码
        assert await resource_store.acquire(IMG, _wc(client), recheck_hours=24) is None
        assert await resource_store.acquire(IMG, _wc(client), recheck_hours=24) is None
        assert len(client.downloads) == 3  # 瞬时失败不节流

    @pytest.mark.asyncio
    async def test_video_records_are_not_touched_by_a_404(self, resource_store: ResourceStore) -> None:
        client = _Client(b"video-bytes")
        await resource_store.acquire(VID, _wc(client), kind="video")
        await self._lose_file(resource_store, VID)
        before = (await _row(resource_store, VID)).meta
        client.fail_status = [404]
        assert await resource_store.acquire(VID, _wc(client), kind="video") is None
        assert (await _row(resource_store, VID)).meta.get("remote") == before.get("remote")


# --------------------------------------------------------------------------- 第 10 / 11 / 12 / 13 / 15 条


class TestSmallFixes:
    def test_last_modified_naive_is_treated_as_utc(self) -> None:
        same = ResourceStore._same_last_modified
        assert same("Wed, 21 Oct 2015 07:28:00 GMT", "Wed, 21 Oct 2015 07:28:00 -0000")  # -0000 解析成不带时区
        assert same("Wed, 21 Oct 2015 07:28:00", "Wed, 21 Oct 2015 07:28:00 GMT")
        assert not same("Wed, 21 Oct 2015 07:28:00 -0000", "Wed, 21 Oct 2015 07:28:01 GMT")
        assert same("not a date", "not a date")  # 解析失败退回比字符串
        assert not same("not a date", "other")

    def test_host_match_has_dot_boundary(self) -> None:
        assert host_matches("pics.dmm.co.jp", "dmm.co.jp")
        assert host_matches("dmm.co.jp", "dmm.co.jp")
        assert not host_matches("notdmm.co.jp", "dmm.co.jp")
        assert extrafanart_kind("https://notdmm.com/video/x-1.jpg") == "fanart"
        assert extrafanart_kind("https://pics.dmm.com/video/x-1.jpg") == "other"
        assert rules_for_host("evildmm.com") == []

    def test_scan_default_does_not_mark(self) -> None:
        assert (scan_stored_resources.__kwdefaults__ or {})["mark"] is False

    @pytest.mark.asyncio
    async def test_confirmed_placeholder_keeps_size_and_head_length_uses_it(
        self, resource_store: ResourceStore
    ) -> None:
        client = _Client(_png())
        path = await resource_store.acquire(IMG, _wc(client))
        assert path is not None
        resource_store.ledger.add_suspect("https://s/other.jpg", "cover", 777, "d" * 64, "min_bytes")
        resource_store.ledger.confirm("d" * 64, "placeholder")
        entry = resource_store.ledger.snapshot()["confirmed_placeholder"]["d" * 64]
        assert entry["size"] == 777
        assert entry["url"] == "https://s/other.jpg"  # 网址与大小取自清单里同哈希的疑似项
        assert resource_store.ledger.confirmed_placeholder_sizes() == frozenset({777})
        await _age_check(resource_store, IMG, 48)
        client.head = RemoteInfo(777, "e2", "lm1", None)  # HEAD 只拿到长度, 且等于确认过的占位图大小
        assert await resource_store.acquire(IMG, _wc(client), recheck_hours=24) == path
        assert len(client.downloads) == 1  # 宁可不换
        assert (await _row(resource_store, IMG)).meta["remote"]["check"] == "source_gone"

    def test_known_sha_set_is_cached_and_follows_table_replacement(self, monkeypatch: pytest.MonkeyPatch) -> None:
        assert ph.known_placeholder_sha256() is ph.known_placeholder_sha256()
        extra = HostRule(hosts=("t",), source="test", sha256={"1" * 64: 5})
        monkeypatch.setattr(ph, "HOST_RULES", (*ph.HOST_RULES, extra))
        assert "1" * 64 in ph.known_placeholder_sha256()
        monkeypatch.undo()
        assert "1" * 64 not in ph.known_placeholder_sha256()


# --------------------------------------------------------------------------- 第 7 条: 剧照首张的类别


@pytest.mark.asyncio
async def test_borrowed_sample_poster_uses_fanart_kind(resource_store: ResourceStore, tmp_path: Path) -> None:
    from amane.config import HotSettings, ScrapingConfig
    from amane.enums import DownloadableResource
    from amane.media import materialize_images
    from amane.parsing import ContentType
    from tests.media.test_pipeline import FakeClient

    calls: dict[str, object] = {}
    real = resource_store.acquire

    async def spy(url: str, client: object, **kwargs: object):
        calls[url] = kwargs.get("kind")
        return await real(url, client, **kwargs)  # type: ignore[arg-type]

    resource_store.acquire = spy  # type: ignore[method-assign]
    cfg = HotSettings(
        scraping=ScrapingConfig(
            download_resources=[DownloadableResource.thumb, DownloadableResource.poster],
            crop_poster=True,
            verify_cover=True,
        )
    )
    sample_other = "https://pics.dmm.co.jp/digital/video/x/x-1.jpg"
    poster = "https://pics.dmm.co.jp/mono/x/xps.jpg"
    client = FakeClient({COVER_URL: (1280, 720), sample_other: (30, 42), poster: (30, 42)})
    await materialize_images(
        [poster],
        [COVER_URL],
        [],
        resource_store,
        cast("WebClient", client),
        cfg,
        tmp_path,
        content_type=ContentType.CENSORED,
        extrafanart_urls={"dmm": [sample_other]},
    )
    assert calls[sample_other] == "other"  # 借来的剧照首张按剧照类别 (DMM 的 -N.jpg 小样图), 不是 poster
    assert calls[COVER_URL] == "cover"

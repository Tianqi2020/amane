"""任务可观测会话 / 导出 表测试."""

import io
import json
import zipfile
from io import BytesIO
from pathlib import Path
from typing import Any

import pytest
import structlog

from amane.config import HotSettings
from amane.crawlers.block import FailureReason
from amane.db.models import Task, TaskStatus, TaskType
from amane.enums import SiteName
from amane.net import reset_skip_http_body, set_skip_http_body
from amane.observability import shared_config
from amane.observability.export import build_record_zip
from amane.observability.models import (
    OUTCOME_DETAIL_LIMIT,
    SECRETS_HOT_FILENAME,
    CaptureReason,
    SiteOutcomeKind,
    SiteOutcomeRecord,
)
from amane.observability.recorder import Recorder, _LogOnly, task_dir_for
from amane.secret_scrub import account_names, register_secrets, scrub_body, scrub_text


@pytest.fixture
def task() -> Task:
    return Task(
        id=42,
        type=TaskType.SCRAPE,
        status=TaskStatus.RUNNING,
        payload={"number": "SSIS-497", "content_type": "censored"},
        priority=0,
    )


def test_recorder_failure_keeps_http(tmp_path: Path, task: Task):
    hot = HotSettings()
    hot.scraping.site_config[SiteName.JAVDB].cookie = {"session": "secret"}
    rec = Recorder.begin(tmp_path, task, hot)
    rec.update_summary(eligible_sites=["javdb"], sites_queried=["javdb"])
    rec.record_site_outcome(site="javdb", outcome=SiteOutcomeKind.FAILED, reason=FailureReason.NO_USABLE_METADATA)
    structlog.contextvars.bind_contextvars(site="javdb")
    try:
        rec.record_http(
            method="GET",
            url="https://example.com/search",
            status=200,
            error=None,
            content_type="text/html",
            body=b"<html>ok</html>",
            elapsed_ms=12,
        )
    finally:
        structlog.contextvars.unbind_contextvars("site")
    task.status = TaskStatus.FAILED
    task.error = "No metadata found"
    rec.finalize(task, success=False, error=task.error, debug_capture=False)

    root = task_dir_for(tmp_path, 42)
    manifest = json.loads((root / "manifest.json").read_text(encoding="utf-8"))
    assert manifest["http_captured"] is True
    assert manifest["capture_reason"] == CaptureReason.FAILURE
    assert manifest["redacted"] is True
    assert (root / "http" / "index.jsonl").is_file()
    idx = json.loads((root / "http" / "index.jsonl").read_text(encoding="utf-8").splitlines()[0])
    assert idx["site"] == "javdb"
    assert (root / "task.log").is_file()
    cfg = json.loads(shared_config.read(root))
    assert "watcher" not in cfg
    assert "worker" not in cfg
    assert cfg["scraping"]["site_config"]["javdb"]["cookie"]["session"] == "***"
    assert not (root / SECRETS_HOT_FILENAME).exists()  # Q116: 任务目录不存密钥原值
    summary = json.loads((root / "summary.json").read_text(encoding="utf-8"))
    assert "error" not in summary
    assert "number" not in summary
    assert summary["sites_queried"] == ["javdb"]
    assert summary["outcomes"]["javdb"]["outcome"] == "failed"
    assert summary["outcomes"]["javdb"]["reason"] == "no_usable_metadata"


def test_recorder_never_writes_secrets_file(tmp_path: Path, task: Task):
    rec = Recorder.begin(tmp_path, task, HotSettings())
    task.status = TaskStatus.FAILED
    rec.finalize(task, success=False, error="boom", debug_capture=False)
    root = task_dir_for(tmp_path, 42)
    assert not (root / SECRETS_HOT_FILENAME).exists()
    cfg = json.loads(shared_config.read(root))
    assert set(cfg.keys()) == {"scraping", "network", "llm", "nfo_import", "r18", "plugins"}


def test_recorder_success_discards_http_unless_debug(tmp_path: Path, task: Task):
    rec = Recorder.begin(tmp_path, task, HotSettings())
    rec.record_http(
        method="GET",
        url="https://example.com/a",
        status=200,
        error=None,
        content_type="text/html",
        body=b"<html/>",
        elapsed_ms=1,
    )
    task.status = TaskStatus.DONE
    rec.finalize(task, success=True, error=None, debug_capture=False)
    root = task_dir_for(tmp_path, 42)
    manifest = json.loads((root / "manifest.json").read_text(encoding="utf-8"))
    assert manifest["http_captured"] is False
    assert not (root / "http").exists()


def test_recorder_success_keeps_http_with_debug(tmp_path: Path, task: Task):
    rec = Recorder.begin(tmp_path, task, HotSettings())
    rec.record_http(
        method="GET",
        url="https://example.com/a",
        status=200,
        error=None,
        content_type="text/html",
        body=b"<html/>",
        elapsed_ms=1,
    )
    task.status = TaskStatus.DONE
    rec.finalize(task, success=True, error=None, debug_capture=True)
    root = task_dir_for(tmp_path, 42)
    manifest = json.loads((root / "manifest.json").read_text(encoding="utf-8"))
    assert manifest["http_captured"] is True
    assert manifest["capture_reason"] == CaptureReason.DEBUG_FLAG


def test_build_record_zip_is_always_redacted(tmp_path: Path, task: Task):
    hot = HotSettings()
    hot.llm.api_key = "sk-secret"
    rec = Recorder.begin(tmp_path, task, hot)
    task.status = TaskStatus.FAILED
    rec.finalize(task, success=False, error="boom", debug_capture=False)

    data = build_record_zip(tmp_path, 42)
    with zipfile.ZipFile(BytesIO(data)) as zf:
        names = zf.namelist()
        assert all(SECRETS_HOT_FILENAME not in n for n in names)
        cfg = json.loads(zf.read("task-42/config.hot.json"))
        assert cfg["llm"]["api_key"] == "***"
        man = json.loads(zf.read("task-42/manifest.json"))
        assert man["redacted"] is True


def test_build_record_zip_skips_legacy_secrets_file(tmp_path: Path, task: Task):
    """旧版本留在目录里的 .secrets.hot.json 不进导出包, 也不影响导出."""
    rec = Recorder.begin(tmp_path, task, HotSettings())
    task.status = TaskStatus.FAILED
    rec.finalize(task, success=False, error="boom", debug_capture=False)
    root = task_dir_for(tmp_path, 42)
    (root / SECRETS_HOT_FILENAME).write_text('{"llm": {"api_key": "LEGACY-SECRET"}}', encoding="utf-8")

    data = build_record_zip(tmp_path, 42)
    with zipfile.ZipFile(BytesIO(data)) as zf:
        assert all(SECRETS_HOT_FILENAME not in n for n in zf.namelist())
        assert all(b"LEGACY-SECRET" not in zf.read(n) for n in zf.namelist())


def test_begin_removes_legacy_secrets_file_on_id_reuse(tmp_path: Path, task: Task):
    root = task_dir_for(tmp_path, 42)
    root.mkdir(parents=True)
    (root / SECRETS_HOT_FILENAME).write_text('{"llm": {"api_key": "LEGACY-SECRET"}}', encoding="utf-8")
    Recorder.begin(tmp_path, task, HotSettings()).close()
    assert not (root / SECRETS_HOT_FILENAME).exists()


def test_record_http_skip_body(tmp_path: Path, task: Task):
    rec = Recorder.begin(tmp_path, task, HotSettings())
    token = set_skip_http_body(True)
    try:
        rec.record_http(
            method="GET",
            url="https://cdn.example/img.jpg",
            status=200,
            error=None,
            content_type="image/jpeg",
            body=b"\xff\xd8" + b"\x00" * 100,
            elapsed_ms=5,
        )
    finally:
        reset_skip_http_body(token)
    assert rec._exchanges[0].body is None
    assert rec._exchanges[0].meta.body_file is None
    rec.close()


def test_record_http_body_cap_drops_oldest(tmp_path: Path, task: Task):
    """留存正文超过 ``logging.capture_body_max_mb``: 丢最早的并标明, 单份超限的也不留."""
    hot = HotSettings()
    hot.logging.capture_body_max_mb = 1
    rec = Recorder.begin(tmp_path, task, hot)
    half = 500 * 1024
    for index, size in enumerate((half, half, half, 2 * 1024 * 1024, 10)):
        rec.record_http(
            method="GET",
            url=f"https://example.com/{index}",
            status=200,
            error=None,
            content_type="text/html",
            body=b"a" * size,
            elapsed_ms=1,
        )
        assert sum(len(item.body or b"") for item in rec._exchanges) <= 1024 * 1024
    rec.finalize(task, success=False, error="x", debug_capture=False)

    http = task_dir_for(tmp_path, 42) / "http"
    metas = [json.loads(line) for line in (http / "index.jsonl").read_text(encoding="utf-8").splitlines()]
    assert [meta["body_file"] is not None for meta in metas] == [False, False, False, False, True]
    assert all("上限" in meta["body_note"] for meta in metas[:4])
    assert [meta["body_size"] for meta in metas] == [half, half, half, 2 * 1024 * 1024, 10]


def test_record_site_outcome_merge_keeps_specific_reason(tmp_path: Path, task: Task):
    """拦截原因先行上报后, 引擎后续上报不覆盖具体 reason / outcome 只升级不降级."""
    rec = Recorder.begin(tmp_path, task, HotSettings())
    # 拦截检测先行: 具体原因
    rec.record_site_outcome(
        site="javdb",
        outcome=SiteOutcomeKind.FAILED,
        reason=FailureReason.CLOUDFLARE_CHALLENGE,
        http_status=None,
        detail="https://javdb.com/search",
    )
    # 引擎后续上报: 无可用元数据 (不应覆盖具体原因)
    rec.record_site_outcome(site="javdb", outcome=SiteOutcomeKind.FAILED, reason=FailureReason.NO_USABLE_METADATA)
    # 缓存命中先于失败? 不可能 — 命中不调 fetch; 这里验证 failed 不会被后续 ok 降级
    rec.record_site_outcome(site="javdb", outcome=SiteOutcomeKind.OK)

    out = rec.summary.outcomes["javdb"]
    assert out.outcome == SiteOutcomeKind.FAILED
    assert out.reason == FailureReason.CLOUDFLARE_CHALLENGE
    assert out.detail == "https://javdb.com/search"
    rec.close()


def test_record_site_outcome_cache_then_failed_upgrades(tmp_path: Path, task: Task):
    """同站点结果合并: cache_hit < ok < failed, 后上报的更差结果升级 outcome."""
    rec = Recorder.begin(tmp_path, task, HotSettings())
    rec.record_site_outcome(site="dmm", outcome=SiteOutcomeKind.CACHE_HIT)
    assert rec.summary.outcomes["dmm"].outcome == SiteOutcomeKind.CACHE_HIT
    rec.record_site_outcome(site="dmm", outcome=SiteOutcomeKind.OK)
    assert rec.summary.outcomes["dmm"].outcome == SiteOutcomeKind.OK
    rec.record_site_outcome(site="dmm", outcome=SiteOutcomeKind.FAILED, reason=FailureReason.TIMEOUT)
    out = rec.summary.outcomes["dmm"]
    assert out.outcome == SiteOutcomeKind.FAILED
    assert out.reason == FailureReason.TIMEOUT
    rec.close()


def test_recorder_begin_discards_stale_summary(tmp_path: Path):
    """任务 id 复用时 begin 丢弃目录里残留的刮削摘要, 避免 ORGANIZE 读到旧 summary.json."""
    leftover = Task(id=7, type=TaskType.ORGANIZE, status=TaskStatus.RUNNING, payload={"library_id": 1})
    root = task_dir_for(tmp_path, 7)
    root.mkdir(parents=True)
    (root / "summary.json").write_text(
        json.dumps(
            {
                "sites_queried": ["javdb"],
                "outcomes": {"javdb": {"site": "javdb", "outcome": "ok"}},
            }
        ),
        encoding="utf-8",
    )
    rec = Recorder.begin(tmp_path, leftover, HotSettings())
    rec.close()
    assert not (root / "summary.json").is_file()


@pytest.mark.parametrize(
    ("queried", "recorded", "expected"),
    [
        # 按查询顺序, 未查询的站点不出现.
        (["javdb", "dmm"], ["dmm", "javdb"], ["javdb", "dmm"]),
        (["javdb"], ["javdb", "dmm"], ["javdb"]),
        (["javdb", "dmm"], ["javdb"], ["javdb"]),
        ([], ["javdb"], []),
        (["javdb"], [], []),
    ],
)
def test_site_outcomes_follows_queried_order(
    tmp_path: Path, task: Task, queried: list[str], recorded: list[str], expected: list[str]
):
    rec = Recorder.begin(tmp_path, task, HotSettings())
    rec.update_summary(sites_queried=queried)
    for site in recorded:
        rec.record_site_outcome(site=site, outcome=SiteOutcomeKind.FAILED, reason=FailureReason.NOT_FOUND)
    assert [record.site for record in rec.site_outcomes()] == expected


def test_site_outcomes_truncates_detail(tmp_path: Path, task: Task):
    """任务结果里的 detail 截断; 记录中仍是完整文本."""
    rec = Recorder.begin(tmp_path, task, HotSettings())
    long_detail = "x" * (OUTCOME_DETAIL_LIMIT + 50)
    rec.update_summary(sites_queried=["javdb", "dmm"])
    rec.record_site_outcome(site="javdb", outcome=SiteOutcomeKind.FAILED, detail=long_detail)
    rec.record_site_outcome(site="dmm", outcome=SiteOutcomeKind.FAILED, detail="x" * OUTCOME_DETAIL_LIMIT)

    truncated = rec.site_outcomes()[0]
    assert truncated.detail == "x" * OUTCOME_DETAIL_LIMIT
    assert truncated.detail_truncated is True
    assert rec.summary.outcomes["javdb"].detail == long_detail
    assert rec.summary.outcomes["javdb"].detail_truncated is False
    assert rec.site_outcomes()[1].detail_truncated is False  # 恰好等于上限不算截断


def test_site_outcomes_include_unqueried(tmp_path: Path, task: Task):
    """抓取中崩掉时站点已上报、调度顺序还没写: 补交要把它们带上, 排在已查询站点之后."""
    rec = Recorder.begin(tmp_path, task, HotSettings())
    rec.update_summary(eligible_sites=["dmm", "javdb"])
    rec.record_site_outcome(site="javdb", outcome=SiteOutcomeKind.FAILED, reason=FailureReason.NOT_FOUND)
    rec.record_site_outcome(site="dmm", outcome=SiteOutcomeKind.OK)

    assert rec.site_outcomes() == []
    assert [row.site for row in rec.site_outcomes(include_unqueried=True)] == ["javdb", "dmm"]

    rec.update_summary(sites_queried=["dmm"])
    assert [row.site for row in rec.site_outcomes()] == ["dmm"]
    assert [row.site for row in rec.site_outcomes(include_unqueried=True)] == ["dmm", "javdb"]


def test_site_outcomes_without_recorder_is_empty():
    """无 begin 时 (回放等) 的空壳没有站点结果."""
    assert _LogOnly(structlog.get_logger()).site_outcomes() == []


_BINARY_CASES = [
    # (name, url, content_type, body, kind)
    ("text", "https://e.com/a", "text/html; charset=utf-8", b"<html/>", "text"),
    ("json", "https://e.com/b", "application/json", b'{"a":1}', "text"),
    ("image", "https://e.com/c.jpg", "image/jpeg", b"\xff\xd8\xff\xe0abc", "image"),
    ("video", "https://e.com/d.mp4", "video/mp4", b"\x00\x00\x00\x18ftypmp42", "video"),
    ("segment", "https://e.com/e.ts?x=1", "application/octet-stream", b"\x47\x00\x00", "video"),
    ("audio", "https://e.com/f.mp3", "audio/mpeg", b"ID3\x00", "other"),
    ("zip", "https://e.com/g.zip", "application/octet-stream", b"PK\x03\x04\x00", "other"),
]


def _record_all(rec: Recorder) -> None:
    for _, url, ct, body, _ in _BINARY_CASES:
        rec.record_http(method="GET", url=url, status=200, error=None, content_type=ct, body=body, elapsed_ms=1)


def _stored_kinds(root: Path) -> dict[str, tuple[bool, str | None]]:
    out: dict[str, tuple[bool, str | None]] = {}
    for line in (root / "http" / "index.jsonl").read_text(encoding="utf-8").splitlines():
        meta = json.loads(line)
        saved = meta["body_file"] is not None
        if saved:
            assert (root / "http" / meta["body_file"]).is_file()
        else:
            assert meta["body_note"] == "正文未保存（二进制）"
            assert meta["body_size"] is not None
        out[meta["url"]] = (saved, meta["content_type"])
    return out


@pytest.mark.parametrize("success", [True, False])
@pytest.mark.parametrize(
    ("images", "videos"),
    [(False, False), (True, False), (False, True), (True, True)],
)
def test_capture_binary_switches(tmp_path: Path, task: Task, success: bool, images: bool, videos: bool):
    rec = Recorder.begin(tmp_path, task, HotSettings())
    _record_all(rec)
    task.status = TaskStatus.DONE if success else TaskStatus.FAILED
    rec.finalize(
        task,
        success=success,
        error=None if success else "x",
        debug_capture=True,
        capture_images=images,
        capture_videos=videos,
    )
    stored = _stored_kinds(task_dir_for(tmp_path, 42))
    expect = {
        "text": True,
        "json": True,
        "image": images,
        "video": videos,
        "segment": videos,
        "audio": False,
        "zip": False,
    }
    for name, url, _, _, _ in _BINARY_CASES:
        assert stored[url][0] is expect[name], name


def test_capture_sniffs_when_content_type_missing(tmp_path: Path, task: Task):
    rec = Recorder.begin(tmp_path, task, HotSettings())
    rec.record_http(
        method="GET", url="https://e.com/t", status=200, error=None, content_type=None, body=b"hello", elapsed_ms=1
    )
    rec.record_http(
        method="GET",
        url="https://e.com/u",
        status=200,
        error=None,
        content_type=None,
        body=b"\x89PNG\r\n\x00\x00",
        elapsed_ms=1,
    )
    rec.finalize(task, success=False, error="x", debug_capture=False)
    stored = _stored_kinds(task_dir_for(tmp_path, 42))
    assert stored["https://e.com/t"][0] is True
    assert stored["https://e.com/u"][0] is False


def test_note_fallback_route_marks_existing_outcome_only(tmp_path: Path, task: Task):
    rec = Recorder.begin(tmp_path, task, HotSettings())
    try:
        rec.record_site_outcome(site="giga", outcome=SiteOutcomeKind.OK)
        rec.note_fallback_route("giga")
        rec.note_fallback_route("never-ran")  # 没有结果记录的站不凭空造一条
        assert rec.summary.outcomes["giga"].fallback_route is True
        assert "never-ran" not in rec.summary.outcomes
    finally:
        rec.close()


def test_site_outcome_record_reads_old_payload_without_new_fields():
    from amane.handlers.models import ScrapeResult

    old = {"site": "dmm", "outcome": "ok"}
    assert SiteOutcomeRecord.model_validate(old).fallback_route is False
    result = ScrapeResult.model_validate(
        {"type": "scrape", "metadata_id": 1, "field_sources": {}, "failed_sites": [], "outcomes": [old]}
    )
    assert (result.skipped_by_prefix, result.fallback_sites, result.fallback_hits) == ([], [], [])


def test_record_http_keeps_queue_ms_separate(tmp_path: Path, task: Task):
    """Q184: queue_ms 与 elapsed_ms 各自落进 http 记录; 不传 queue_ms 的旧调用该项为空."""
    rec = Recorder.begin(tmp_path, task, HotSettings())
    kw: dict[str, Any] = {"method": "GET", "status": 200, "error": None, "content_type": None, "body": b"x"}
    rec.record_http(url="https://e.com/a", elapsed_ms=900, queue_ms=250_000, **kw)
    rec.record_http(url="https://e.com/b", elapsed_ms=5, **kw)
    assert [(p.meta.elapsed_ms, p.meta.queue_ms) for p in rec._exchanges] == [(900, 250_000), (5, None)]


def test_http_exchange_log_carries_queue_ms(tmp_path: Path, task: Task):
    """Q184: 「http exchange」日志行带 queue_ms (没传则不带该键)."""
    rec = Recorder.begin(tmp_path, task, HotSettings())
    kw: dict[str, Any] = {"method": "GET", "status": 200, "error": None, "content_type": None, "body": b"x"}
    with structlog.testing.capture_logs() as logs:
        rec.record_http(url="https://e.com/a", elapsed_ms=900, queue_ms=250_000, **kw)
        rec.record_http(url="https://e.com/b", elapsed_ms=5, **kw)
    exchanges = [e for e in logs if e["event"] == "http exchange"]
    assert [e.get("queue_ms") for e in exchanges] == [250_000, None]


def test_http_exchange_not_found_logs_info_not_warning(tmp_path: Path, task: Task):
    """Q203: 404 / 410 是「查无此页」, 记 info; 其它出错仍记 warning, 成功记 debug."""
    rec = Recorder.begin(tmp_path, task, HotSettings())
    base: dict[str, Any] = {"method": "GET", "content_type": None, "body": b"x", "elapsed_ms": 5}
    with structlog.testing.capture_logs() as logs:
        rec.record_http(url="https://e.com/missing", status=404, error="HTTP 404", **base)
        rec.record_http(url="https://e.com/gone", status=410, error="HTTP 410", **base)
        rec.record_http(url="https://e.com/denied", status=403, error="HTTP 403", **base)
        rec.record_http(url="https://e.com/ok", status=200, error=None, **base)
    levels = [e["log_level"] for e in logs if e["event"] == "http exchange"]
    assert levels == ["info", "info", "warning", "debug"]


def test_account_name_stays_out_of_the_record_and_the_export(tmp_path: Path, task: Task):
    """(fork, Q490) 登录后页面回显的账号名: 任务记录正文与导出包里都没有 (链接上认出来的, 和设置里填的)."""
    nav = '<a class="navbar-link" href="/users/profile"><span></span> FAKEacct-9 </a>'
    pages = [f"<html>{nav}</html>", "<html>hi FAKEacct-9</html>", "<html>user FAKEconfigured_1</html>"]
    register_secrets({"scraping": {"site_config": {"javdb": {"login_username": "FAKEconfigured_1"}}}})
    try:
        rec = Recorder.begin(tmp_path, task, HotSettings())
        for number, page in enumerate(pages):
            rec.record_http(
                method="GET",
                url=f"https://example.test/{number}",
                status=200,
                error=None,
                content_type="text/html",
                body=page.encode(),
                elapsed_ms=1,
            )
        rec.finalize(task, success=False, error="boom", debug_capture=False)
        root = task_dir_for(tmp_path, 42)
        stored = b"".join(path.read_bytes() for path in sorted((root / "http" / "bodies").iterdir()))
        (root / "http" / "bodies" / "old.html").write_bytes(pages[0].encode())  # 旧版本原样写下的
        with zipfile.ZipFile(io.BytesIO(build_record_zip(tmp_path, 42))) as zf:
            packed = b"".join(zf.read(name) for name in zf.namelist())
    finally:
        register_secrets({})
    assert b"<html>" in stored
    for blob in (stored, packed):
        assert b"FAKEacct-9" not in blob and b"FAKEconfigured_1" not in blob


@pytest.mark.parametrize(
    "written",
    [
        "甲乙丙",
        "%E7%94%B2%E4%B9%99%E4%B8%99",
        "%e7%94%b2%e4%b9%99%e4%b8%99",
        "\\u7532\\u4e59\\u4e19",
        "\\u7532\\u4E59\\u4E19",
        "&#x7532;&#x4e59;&#x4e19;",
        "&#30002;&#20057;&#19993;",
    ],
    ids=["plain", "url", "url-lower", "json", "json-upper", "entity-hex", "entity-dec"],
)
def test_account_name_is_masked_in_every_spelling(written: str):
    page = '<a href="/users/profile">甲乙丙</a>'.encode()
    names = account_names(page)
    assert scrub_body(f"<p>{written}</p>".encode(), names) == b"<p>***</p>"


@pytest.mark.parametrize(
    ("name", "written", "masked"),
    [
        ("abcd", "ABCD", True),
        ("abcd", "aBcD", True),
        ("abcd", "%41%62%43%64", True),
        ("abcd", "&#x0061;&#X0062;&#x43;&#100;", True),
        ("abcd", "&#0097;&#00098;&#0099;&#000100;", True),
        ("abcd", "&#97&#98&#99&#100", True),  # 浏览器也认省掉分号的实体
        ("abcd", "\\u0041\\u0062\\u0063\\u0044", True),
        ("甲乙丙", "&#x07532;&#x4e59;&#019993;", True),
        ("abcd", "&#971;bcd", False),  # 是另一个字
        ("abcd", "&#x61a;bcd", False),
        ("甲乙丙", "甲乙", False),
    ],
)
def test_account_name_case_and_entity_spellings(name: str, written: str, masked: bool):
    """(fork, Q490) ASCII 账号名不分大小写; HTML 数字实体带前导零、省分号的也算同一个字."""
    text = f"<p>{written}</p>"
    assert (scrub_body(text.encode(), {name}) == b"<p>***</p>") is masked


def test_short_configured_account_name_and_url_are_masked(tmp_path: Path, task: Task):
    register_secrets({"scraping": {"site_config": {"javdb": {"login_username": "abq"}}}})
    try:
        rec = Recorder.begin(tmp_path, task, HotSettings())
        link = '<a href="/users/profile">Zq用户9</a>'
        for url, body in [("https://example.test/a", link), ("https://example.test/u?n=Zq%E7%94%A8%E6%88%B79", "abq")]:
            rec.record_http(
                method="GET",
                url=url,
                status=200,
                error=None,
                content_type="text/html",
                body=body.encode(),
                elapsed_ms=1,
            )
        rec.finalize(task, success=False, error="boom", debug_capture=False)
        root = task_dir_for(tmp_path, 42) / "http"
        stored = b"".join(path.read_bytes() for path in [root / "index.jsonl", *(root / "bodies").iterdir()])
    finally:
        register_secrets({})
    assert b"abq" not in stored and b"%E7%94%A8" not in stored


def test_account_names_do_not_touch_ordinary_logs():
    register_secrets({"scraping": {"site_config": {"javdb": {"api_user": "sakura"}}}})
    try:
        assert scrub_text("actor sakura found") == "actor sakura found"
        assert scrub_body(b"<p>sakura</p>", set()) == b"<p>***</p>"
    finally:
        register_secrets({})


@pytest.mark.parametrize("href", ["myaccount.php", "/cn/myaccount.php", "./myaccount.php?x=1"])
def test_account_link_may_be_relative_and_a_fixed_label_is_not_a_name(href: str):
    assert account_names(f'<a href="{href}">Zq9name</a>'.encode()) == {"Zq9name"}
    assert account_names(f'<a href="{href}">我的帐号</a>'.encode()) == set()

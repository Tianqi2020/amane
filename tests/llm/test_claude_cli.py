"""经本机 Claude Code 无界面模式裁决: 子进程用假的 ``subprocess.run`` 替身, 不起真进程 (真机用例默认跳过)."""

import asyncio
import json
import os
import subprocess
import threading
import time
from datetime import UTC, datetime, timedelta
from typing import Any

import pytest
from structlog.testing import capture_logs

from amane.aggregate.reconcile import compare_field
from amane.config import NfoImportConfig, NfoLlmProvider
from amane.db.models import FacetKind
from amane.enums import MetadataField
from amane.llm import claude_cli
from amane.llm import facet_dedup as facet_dedup_llm
from amane.llm.adjudicator import (
    Choice,
    ClaudeCliAdjudicator,
    IdentityQuestion,
    LLMAdjudicator,
    SameFilm,
    build_adjudicator,
)
from amane.llm.claude_cli import ClaudeCliClient, parse_reset_time, parse_result
from amane.llm.facet_dedup import ClaudeCliFacetGrouper, DedupItem, LLMFacetGrouper, build_facet_grouper

F = MetadataField

CONFLICTS = [compare_field(F.TITLE, "中文标题", "日本語タイトル", {"dmm": "日本語タイトル"})]
ANSWER = json.dumps(
    {
        "rulings": [{"field": "title", "choice": "nfo", "confidence": 0.9, "reason": "中文是译文"}],
        "identity": {"same_film": "yes", "confidence": 0.95, "reason": "演员一致"},
    },
    ensure_ascii=False,
)


def _stdout(result: str, *, is_error: bool = False) -> bytes:
    obj = {"type": "result", "subtype": "success", "is_error": is_error, "result": result}
    return json.dumps(obj, ensure_ascii=False).encode("utf-8")


def _done(stdout: bytes, code: int = 0, stderr: bytes = b"") -> subprocess.CompletedProcess[bytes]:
    return subprocess.CompletedProcess(args=[], returncode=code, stdout=stdout, stderr=stderr)


class FakeRun:
    def __init__(self, *responses: Any, delay: float = 0.0) -> None:
        self.responses = list(responses)
        self.calls: list[dict[str, Any]] = []
        self.delay = delay
        self._lock = threading.Lock()
        self.active = 0
        self.peak = 0

    def __call__(self, args: list[str], **kwargs: Any) -> subprocess.CompletedProcess[bytes]:
        with self._lock:
            self.calls.append({"args": args, **kwargs})
            self.active += 1
            self.peak = max(self.peak, self.active)
            response = self.responses.pop(0) if len(self.responses) > 1 else self.responses[0]
        try:
            if self.delay:
                time.sleep(self.delay)
        finally:
            with self._lock:
                self.active -= 1
        if isinstance(response, BaseException):
            raise response
        return response


@pytest.fixture
def fake_run(monkeypatch: pytest.MonkeyPatch, tmp_path: Any) -> Any:
    def install(*responses: Any, delay: float = 0.0) -> FakeRun:
        fake = FakeRun(*responses, delay=delay)
        monkeypatch.setattr(claude_cli.subprocess, "run", fake)
        return fake

    monkeypatch.setattr(claude_cli.shutil, "which", lambda name: f"/fake/{name}")
    return install


def _client(tmp_path: Any, **kwargs: Any) -> ClaudeCliClient:
    return ClaudeCliClient(model="sonnet", workdir=str(tmp_path / "work"), **kwargs)


@pytest.mark.asyncio(loop_scope="function")
async def test_ask_parses_result_and_builds_command(
    fake_run: Any, tmp_path: Any, monkeypatch: pytest.MonkeyPatch
) -> None:
    for key in ("ANTHROPIC_API_KEY", "ANTHROPIC_AUTH_TOKEN", "ANTHROPIC_BASE_URL"):
        monkeypatch.setenv(key, "secret")
    fake = fake_run(_done(_stdout("你好 結果")))
    client = _client(tmp_path)
    assert await client.ask("ABC-1", "系统提示", "用户提示 中文") == "你好 結果"
    call = fake.calls[0]
    args = call["args"]
    assert args[1:3] == ["-p", "--tools"] and args[3] == ""
    assert "--no-session-persistence" in args and "--strict-mcp-config" in args
    assert args[args.index("--setting-sources") + 1] == ""
    assert args[args.index("--system-prompt") + 1] == "系统提示"
    assert args[args.index("--model") + 1] == "sonnet"
    assert call["input"] == "用户提示 中文".encode()
    assert call["cwd"] == tmp_path / "work" and (tmp_path / "work").is_dir()
    assert not {"ANTHROPIC_API_KEY", "ANTHROPIC_AUTH_TOKEN", "ANTHROPIC_BASE_URL"} & set(call["env"])
    assert call["timeout"] == 180.0


def test_parse_result_tolerates_extra_objects_and_noise() -> None:
    noisy = b'{"type":"system","x":1}\nwarning {oops\n' + _stdout("答案") + b'\n{"type":"other"}\n'
    parsed = parse_result(noisy)
    assert parsed is not None and parsed["result"] == "答案"
    assert parse_result(b"not json") is None
    assert parse_result(b'{"type":"system"}') is None


@pytest.mark.asyncio(loop_scope="function")
async def test_retry_once_then_success(fake_run: Any, tmp_path: Any) -> None:
    fake = fake_run(_done(b"", 1, b"boom"), _done(_stdout("ok")))
    assert await _client(tmp_path).ask("A-1", "s", "u") == "ok"
    assert len(fake.calls) == 2


@pytest.mark.asyncio(loop_scope="function")
@pytest.mark.parametrize(
    "response",
    [
        _done(b"", 1, b"boom"),
        _done(_stdout("bad", is_error=True)),
        _done(b"garbage"),
        _done(_stdout("  ")),
        subprocess.TimeoutExpired("claude", 1),
    ],
)
async def test_two_failures_return_none(fake_run: Any, tmp_path: Any, response: Any) -> None:
    fake = fake_run(response)
    with capture_logs() as logs:
        assert await _client(tmp_path).ask("A-1", "s", "u") is None
    assert len(fake.calls) == 2
    assert [e for e in logs if e["log_level"] == "warning" and e["event"] == "claude cli request failed"]


@pytest.mark.asyncio(loop_scope="function")
async def test_usage_limit_enters_cooldown_once(fake_run: Any, tmp_path: Any) -> None:
    limited = _done(_stdout("You've hit your limit · resets 3pm (America/New_York)", is_error=True), 1)
    fake = fake_run(limited)
    client = _client(tmp_path)
    with capture_logs() as logs:
        assert await client.ask("A-1", "s", "u") is None
        assert await client.ask("A-2", "s", "u") is None
        assert await client.ask("A-3", "s", "u") is None
    assert len(fake.calls) == 1  # 不重试, 冷却期内不再起进程
    warnings = [e for e in logs if e["log_level"] == "warning"]
    assert len(warnings) == 1 and "usage limited" in warnings[0]["event"]
    assert client.cooling_down()
    assert client.cooldown_until is not None  # 冷却结束时刻对外可读 (冷却后自动重裁据此等到结束)
    assert (await client.ask_answer("A-4", "s", "u")).failure == "额度冷却中"


@pytest.mark.parametrize(
    "text",
    [
        "API Error: 429 rate limit exceeded, please retry",
        "Request failed; the file resets every day at midnight",
        "rate limit",
        "Server is overloaded, try again later. Connection resets by peer",
        "context window limit exceeded",
    ],
)
def test_broad_words_are_not_usage_limit(text: str) -> None:
    from amane.llm.claude_cli import is_usage_limited

    assert not is_usage_limited(text)


@pytest.mark.parametrize(
    "text",
    [
        "You've hit your limit \u00b7 resets 3pm (America/New_York)",
        "You\u2019ve hit your usage limit",
        "Claude AI usage limit reached|1796731200",
        "Credit balance is too low",
        "5-hour limit reached \u2219 resets 9am",
    ],
)
def test_real_cli_limit_formats_are_usage_limit(text: str) -> None:
    from amane.llm.claude_cli import is_usage_limited

    assert is_usage_limited(text)


def test_parse_dated_weekly_reset() -> None:
    from zoneinfo import ZoneInfo

    from amane.llm.claude_cli import is_usage_limited

    text = "You've hit your weekly limit \u00b7 resets Dec 18, 11am (America/New_York)"
    assert is_usage_limited(text)
    now = datetime(2026, 12, 16, 5, 0, tzinfo=ZoneInfo("America/New_York"))
    at = parse_reset_time(text, now)
    assert at == datetime(2026, 12, 18, 11, 0, tzinfo=ZoneInfo("America/New_York"))
    # 刚过 (早不到半年): 仍是那个时刻, 调用方按最小冷却; 早了半年以上才是明年
    late = datetime(2026, 12, 20, 5, 0, tzinfo=ZoneInfo("America/New_York"))
    assert parse_reset_time(text, late) == datetime(2026, 12, 18, 11, 0, tzinfo=ZoneInfo("America/New_York"))
    far = datetime(2027, 8, 1, 5, 0, tzinfo=ZoneInfo("America/New_York"))
    assert parse_reset_time(text, far) == datetime(2027, 12, 18, 11, 0, tzinfo=ZoneInfo("America/New_York"))
    assert parse_reset_time("resets Dec 18 (America/New_York)", now) == datetime(
        2026, 12, 18, 0, 0, tzinfo=ZoneInfo("America/New_York")
    )
    assert parse_reset_time("resets Dec 18, 11:30pm", now) is not None


@pytest.mark.asyncio(loop_scope="function")
async def test_429_status_enters_cooldown_until_dated_reset(fake_run: Any, tmp_path: Any) -> None:
    import json
    from zoneinfo import ZoneInfo

    # 重置日取 3 天后: 写死日期的话, 过了那一刻这条测试就会失败.
    reset_day = datetime.now(ZoneInfo("America/New_York")) + timedelta(days=3)
    body = json.dumps(
        {
            "type": "result",
            "is_error": True,
            "api_error_status": 429,
            "result": f"You've hit your weekly limit \u00b7 resets {reset_day:%b} {reset_day.day}, 11am (America/New_York)",
        }
    ).encode()
    fake_run(_done(body, 1))
    client = _client(tmp_path)
    assert await client.ask("A-1", "s", "u") is None
    assert client.cooling_down()
    assert client._cooldown_until is not None
    assert client._cooldown_until - datetime.now().astimezone() > timedelta(minutes=31)  # 不再是默认 30 分钟


@pytest.mark.asyncio(loop_scope="function")
async def test_429_without_limit_text_does_not_cool_down(fake_run: Any, tmp_path: Any) -> None:
    body = json.dumps(
        {"type": "result", "is_error": True, "api_error_status": 429, "result": "Server busy, slow down"}
    ).encode()
    fake = fake_run(_done(body, 1))
    client = _client(tmp_path)
    assert await client.ask("A-1", "s", "u") is None
    assert not client.cooling_down()
    assert len(fake.calls) == 2


@pytest.mark.asyncio(loop_scope="function")
async def test_just_passed_dated_reset_gets_minimum_cooldown(fake_run: Any, tmp_path: Any) -> None:
    yesterday = datetime.now(UTC) - timedelta(days=1)
    text = f"You've hit your weekly limit \u00b7 resets {yesterday:%b} {yesterday.day}, 12am (UTC)"
    body = json.dumps({"type": "result", "is_error": True, "api_error_status": 429, "result": text}).encode()
    fake_run(_done(body, 1))
    client = _client(tmp_path)
    now = datetime.now().astimezone()
    assert await client.ask("A-1", "s", "u") is None
    assert client._cooldown_until is not None
    assert (
        timedelta(seconds=30) < client._cooldown_until - now <= timedelta(minutes=2)
    )  # 最小冷却, 不是 30 分钟也不是一年后


@pytest.mark.asyncio(loop_scope="function")
async def test_cooldown_logs_raw_error_head(fake_run: Any, tmp_path: Any) -> None:
    fake_run(
        _done(_stdout("You've hit your limit \u00b7 resets 3pm (America/New_York) " + "x" * 800, is_error=True), 1)
    )
    with capture_logs() as logs:
        assert await _client(tmp_path).ask("A-1", "s", "u") is None
    warning = next(e for e in logs if e["log_level"] == "warning")
    assert warning["raw_error"].startswith("You've hit your limit")
    assert len(warning["raw_error"]) == 500


@pytest.mark.asyncio(loop_scope="function")
async def test_broad_word_failure_does_not_cool_down(fake_run: Any, tmp_path: Any) -> None:
    fake = fake_run(_done(_stdout("API Error: rate limit exceeded", is_error=True), 1))
    client = _client(tmp_path)
    assert await client.ask("A-1", "s", "u") is None
    assert not client.cooling_down()
    assert len(fake.calls) == 2  # 照常重试, 没进冷却


@pytest.mark.asyncio(loop_scope="function")
async def test_concurrent_limit_hits_log_once(fake_run: Any, tmp_path: Any) -> None:
    fake = fake_run(_done(b"", 1, b"Claude AI usage limit reached"), delay=0.05)
    client = _client(tmp_path, max_concurrency=4)
    with capture_logs() as logs:
        results = await asyncio.gather(*(client.ask(f"A-{i}", "s", "u") for i in range(4)))
    assert results == [None] * 4
    assert len(fake.calls) == 4
    assert len([e for e in logs if e["log_level"] == "warning"]) == 1


@pytest.mark.asyncio(loop_scope="function")
async def test_default_cooldown_is_30_minutes(fake_run: Any, tmp_path: Any) -> None:
    fake_run(_done(_stdout("credit balance is too low", is_error=True), 1))
    client = _client(tmp_path)
    await client.ask("A-1", "s", "u")
    until = client._cooldown_until
    assert until is not None
    remaining = until - datetime.now().astimezone()
    assert timedelta(minutes=29) < remaining <= timedelta(minutes=30)


def test_parse_reset_time() -> None:
    now = datetime(2026, 12, 8, 10, 0, tzinfo=UTC)
    at = parse_reset_time("limit · resets 3pm (America/New_York)", now)
    assert at is not None and at.utcoffset() is not None
    assert at.astimezone(UTC) == datetime(2026, 12, 8, 20, 0, tzinfo=UTC)  # 纽约冬令时 UTC-5
    nxt = parse_reset_time("resets 9am", now)
    assert nxt == datetime(2026, 12, 9, 9, 0, tzinfo=UTC)
    assert parse_reset_time("Claude AI usage limit reached|1796731200", now) == datetime.fromtimestamp(
        1796731200, tz=UTC
    )
    assert parse_reset_time("no time here", now) is None


@pytest.mark.asyncio(loop_scope="function")
async def test_concurrency_cap(fake_run: Any, tmp_path: Any) -> None:
    fake = fake_run(_done(_stdout("ok")), delay=0.05)
    client = _client(tmp_path, max_concurrency=2)
    results = await asyncio.gather(*(client.ask(f"A-{i}", "s", "u") for i in range(6)))
    assert results == ["ok"] * 6
    assert fake.peak == 2


@pytest.mark.asyncio(loop_scope="function")
async def test_missing_executable_warns_once(monkeypatch: pytest.MonkeyPatch, tmp_path: Any) -> None:
    monkeypatch.setattr(claude_cli.shutil, "which", lambda name: None)
    client = _client(tmp_path)
    with capture_logs() as logs:
        assert await client.ask("A-1", "s", "u") is None
        assert await client.ask("A-2", "s", "u") is None
    assert len([e for e in logs if e["log_level"] == "warning"]) == 1


@pytest.mark.asyncio(loop_scope="function")
async def test_adjudicator_uses_cli(fake_run: Any, tmp_path: Any) -> None:
    fake = fake_run(_done(_stdout(ANSWER)))
    adjudicator = ClaudeCliAdjudicator(_client(tmp_path))
    rulings = await adjudicator.adjudicate("ABC-1", CONFLICTS)
    assert rulings[F.TITLE].choice is Choice.NFO
    result = await adjudicator.adjudicate_identity("ABC-1", CONFLICTS, IdentityQuestion(120, CONFLICTS))
    assert result.identity.same_film is SameFilm.YES
    assert "中文标题" in fake.calls[0]["input"].decode("utf-8")
    assert "identity" in fake.calls[1]["args"][fake.calls[1]["args"].index("--system-prompt") + 1]


def test_build_adjudicator_provider_switch() -> None:
    assert build_adjudicator(NfoImportConfig()) is None
    cli = NfoImportConfig(llm_enabled=True, provider=NfoLlmProvider.CLAUDE_CLI)  # 无 api_key 也能建
    assert isinstance(build_adjudicator(cli), ClaudeCliAdjudicator)
    api = NfoImportConfig(llm_enabled=True, api_key="k")
    assert isinstance(build_adjudicator(api), LLMAdjudicator)
    assert build_adjudicator(NfoImportConfig(llm_enabled=True)) is None  # api 方式缺密钥
    assert build_adjudicator(NfoImportConfig(provider=NfoLlmProvider.CLAUDE_CLI)) is None  # 总开关
    cfg = NfoImportConfig()
    assert (cfg.provider, cfg.cli_max_concurrency, cfg.cli_timeout, cfg.cli_path, cfg.cli_workdir) == (
        NfoLlmProvider.API,
        5,
        180.0,
        None,
        None,
    )


@pytest.mark.skipif(
    not os.environ.get("AMANE_REAL_CLAUDE_CLI"), reason="set AMANE_REAL_CLAUDE_CLI=1 to call the real claude"
)
@pytest.mark.asyncio(loop_scope="function")
async def test_real_claude_cli_roundtrip(tmp_path: Any) -> None:
    client = ClaudeCliClient(model=os.environ.get("AMANE_REAL_CLAUDE_MODEL", "sonnet"), workdir=str(tmp_path / "w"))
    marker = "中文往返：標題・ビデオ「テスト」"
    text = await client.ask("REAL-1", "你是回声工具. 只原样输出用户给出的那一行文字, 不要加任何其它内容.", marker)
    assert text is not None
    assert marker in text, text


FACET_ANSWER = json.dumps(
    {"groups": [{"names": ["A社", "Ａ社"], "canonical": "A社", "confidence": 0.9, "reason": "全半角"}]},
    ensure_ascii=False,
)


@pytest.mark.asyncio(loop_scope="function")
async def test_facet_grouper_uses_cli(fake_run: Any, tmp_path: Any) -> None:
    fake = fake_run(_done(_stdout(FACET_ANSWER)))
    grouper = ClaudeCliFacetGrouper(_client(tmp_path))
    groups = await grouper.group(FacetKind.STUDIO, [DedupItem("A社", 3), DedupItem("Ａ社", 1)], [])
    assert groups is not None and groups[0].names == ["A社", "Ａ社"]
    assert "A社 | 3" in fake.calls[0]["input"].decode("utf-8")
    assert "片商" in fake.calls[0]["args"][fake.calls[0]["args"].index("--system-prompt") + 1]


@pytest.mark.asyncio(loop_scope="function")
async def test_facet_grouper_failure_returns_none(fake_run: Any, tmp_path: Any) -> None:
    fake_run(_done(b"", 1, b"boom"))
    grouper = ClaudeCliFacetGrouper(_client(tmp_path))
    assert await grouper.group(FacetKind.STUDIO, [DedupItem("A社", 3), DedupItem("Ａ社", 1)], []) is None


def test_build_facet_grouper_provider_switch(monkeypatch: pytest.MonkeyPatch) -> None:
    def no_http(*args: Any, **kwargs: Any) -> Any:
        raise AssertionError("claude_cli 方式不应构造 HTTP 模型")

    monkeypatch.setattr(facet_dedup_llm, "build_model", no_http)
    monkeypatch.setattr(facet_dedup_llm, "AsyncClient", no_http)
    # 配了 api_key 也不走 API.
    cli = NfoImportConfig(llm_enabled=True, provider=NfoLlmProvider.CLAUDE_CLI, api_key="k")
    assert isinstance(build_facet_grouper(cli), ClaudeCliFacetGrouper)
    assert build_facet_grouper(NfoImportConfig(provider=NfoLlmProvider.CLAUDE_CLI)) is None  # 总开关
    assert build_facet_grouper(NfoImportConfig(llm_enabled=True)) is None  # api 方式缺密钥


def test_build_facet_grouper_api_unchanged() -> None:
    api = NfoImportConfig(llm_enabled=True, api_key="k")
    assert isinstance(build_facet_grouper(api), LLMFacetGrouper)


@pytest.mark.asyncio(loop_scope="function")
async def test_facet_grouper_respects_cli_max_concurrency(fake_run: Any, tmp_path: Any) -> None:
    fake = fake_run(_done(_stdout(FACET_ANSWER)), delay=0.05)
    grouper = build_facet_grouper(
        NfoImportConfig(
            llm_enabled=True,
            provider=NfoLlmProvider.CLAUDE_CLI,
            cli_max_concurrency=2,
            cli_workdir=str(tmp_path / "w"),
        )
    )
    assert grouper is not None
    items = [DedupItem("A社", 3), DedupItem("Ａ社", 1)]
    await asyncio.gather(*(grouper.group(FacetKind.STUDIO, items, []) for _ in range(6)))
    assert fake.peak == 2


def _handlers(nfo: NfoImportConfig) -> Any:
    from unittest.mock import MagicMock

    from amane.app.runtime import build_handlers
    from amane.config import HotSettings

    hot = HotSettings()
    hot.nfo_import = nfo
    return build_handlers(MagicMock(), MagicMock(), MagicMock(), MagicMock(), hot, semantic=MagicMock())


def test_build_handlers_share_one_cli_client(tmp_path: Any) -> None:
    from amane.db.models import TaskType

    nfo = NfoImportConfig(llm_enabled=True, provider=NfoLlmProvider.CLAUDE_CLI, cli_workdir=str(tmp_path / "w"))
    handlers = _handlers(nfo)
    adjudicator = handlers[TaskType.SCRAPE]._adjudicator
    grouper = handlers[TaskType.FACET_DEDUP]._grouper
    assert isinstance(adjudicator, ClaudeCliAdjudicator) and isinstance(grouper, ClaudeCliFacetGrouper)
    assert adjudicator._client is grouper._client


@pytest.mark.asyncio(loop_scope="function")
async def test_cooldown_in_adjudicator_stops_facet_grouper_too(fake_run: Any, tmp_path: Any) -> None:
    from amane.db.models import TaskType

    nfo = NfoImportConfig(llm_enabled=True, provider=NfoLlmProvider.CLAUDE_CLI, cli_workdir=str(tmp_path / "w"))
    handlers = _handlers(nfo)
    adjudicator = handlers[TaskType.SCRAPE]._adjudicator
    grouper = handlers[TaskType.FACET_DEDUP]._grouper
    fake = fake_run(_done(_stdout("usage limit reached"), 1))
    assert await adjudicator._client.ask("A-1", "s", "u") is None
    calls = len(fake.calls)
    assert calls >= 1
    items = [DedupItem("A社", 3), DedupItem("Ａ社", 1)]
    assert await grouper.group(FacetKind.STUDIO, items, []) is None
    assert len(fake.calls) == calls


def test_build_handlers_api_provider_builds_no_cli_client() -> None:
    from amane.db.models import TaskType

    handlers = _handlers(NfoImportConfig(llm_enabled=True, api_key="k"))
    assert isinstance(handlers[TaskType.FACET_DEDUP]._grouper, LLMFacetGrouper)


BLOCKED = "API Error: Opus 5.5's safeguards flagged this message"


@pytest.mark.asyncio(loop_scope="function")
@pytest.mark.parametrize(
    ("response", "category"),
    [
        (_done(_stdout(BLOCKED, is_error=True)), "内容审核拦截"),
        (_done(b"", 1, BLOCKED.encode()), "内容审核拦截"),
        (_done(b"", 3, b"boom"), "CLI 退出码 3"),
        (subprocess.TimeoutExpired("claude", 1), "超时"),
        (_done(_stdout("  ")), "空结果"),
    ],
)
async def test_cli_failure_has_category_without_raw_error(
    fake_run: Any, tmp_path: Any, response: Any, category: str
) -> None:
    fake_run(response)
    answer = await _client(tmp_path).ask_answer("A-1", "s", "u")
    assert answer.text is None and answer.failure == category


@pytest.mark.asyncio(loop_scope="function")
async def test_failed_request_is_failure_not_undecided(fake_run: Any, tmp_path: Any) -> None:
    """请求失败 (内容审核拦截) 的裁决带失败理由, 且与「模型判定定不下」(IdentityRuling.failed 为假) 分开."""
    fake_run(_done(_stdout(BLOCKED, is_error=True)))
    adjudicator = ClaudeCliAdjudicator(_client(tmp_path))
    result = await adjudicator.adjudicate_identity("ABC-1", CONFLICTS, IdentityQuestion(120, CONFLICTS))
    assert result.identity.failed and result.identity.same_film is SameFilm.UNDECIDED
    assert result.identity.reason == "裁决请求失败：内容审核拦截"
    ruling = result.rulings[F.TITLE]
    assert ruling.failed and ruling.reason == "裁决请求失败：内容审核拦截"
    assert "safeguards" not in result.identity.reason
    assert await adjudicator.try_adjudicate_identity("ABC-1", CONFLICTS, IdentityQuestion(120, CONFLICTS)) is None


@pytest.mark.asyncio(loop_scope="function")
async def test_unparsable_answer_reason(fake_run: Any, tmp_path: Any) -> None:
    fake_run(_done(_stdout("not json")))
    result = await ClaudeCliAdjudicator(_client(tmp_path)).adjudicate_identity(
        "ABC-1", CONFLICTS, IdentityQuestion(120, CONFLICTS)
    )
    assert result.identity.failed and result.identity.reason == "裁决请求失败：答复无法解析"


@pytest.mark.asyncio(loop_scope="function")
async def test_failure_category_recorded_through_kept_path(fake_run: Any, tmp_path: Any) -> None:
    """配了留存 (走 ``_ask_kept`` 的留存分支) 时失败类别同样记下, 失败答复不进留存."""
    from amane.llm.adjudicator import CallSignature, RulingStore

    store = RulingStore(tmp_path / "llm_rulings.db")
    try:
        fake_run(_done(_stdout(BLOCKED, is_error=True)))
        adjudicator = ClaudeCliAdjudicator(_client(tmp_path))
        adjudicator.keep_rulings(store, CallSignature(model="claude_cli/sonnet"))
        result = await adjudicator.adjudicate_identity("ABC-1", CONFLICTS, IdentityQuestion(120, CONFLICTS))
        assert result.identity.failed and result.identity.reason == "裁决请求失败：内容审核拦截"
        assert result.rulings[F.TITLE].reason == "裁决请求失败：内容审核拦截"
    finally:
        await store.close()


def test_api_failure_400_with_safeguard_is_content_blocked() -> None:
    from amane.llm.adjudicator import _api_failure

    class _Err(Exception):
        status_code = 400

    assert _api_failure(_Err("request flagged by safeguards")) == "内容审核拦截"
    assert _api_failure(_Err("bad request")) == "接口返回 400"
    assert _api_failure(RuntimeError("x")) == "接口异常"


PLOT_CONFLICTS = [*CONFLICTS, compare_field(F.PLOT, "旧简介", "新简介", {"dmm": "新简介"})]


@pytest.mark.asyncio(loop_scope="function")
async def test_blocked_identity_retries_without_plot_and_notes_it(fake_run: Any, tmp_path: Any) -> None:
    """身份请求被内容审核拦截: 去掉简介重问一次, 身份结论的理由记一笔; 简介不再单独问."""
    fake = fake_run(_done(_stdout(BLOCKED, is_error=True)), _done(_stdout(ANSWER)))
    adjudicator = ClaudeCliAdjudicator(_client(tmp_path))
    result = await adjudicator.adjudicate_identity("ABC-1", PLOT_CONFLICTS, IdentityQuestion(120, PLOT_CONFLICTS))
    assert result.identity.same_film is SameFilm.YES and not result.identity.failed
    assert "内容审核拦截" in result.identity.reason
    assert result.rulings[F.TITLE].choice is Choice.NFO
    assert result.rulings[F.PLOT].failed
    assert result.rulings[F.PLOT].reason == "裁决请求失败：内容审核拦截"
    inputs = [c["input"].decode("utf-8") for c in fake.calls]
    assert "旧简介" in inputs[0] and "旧简介" not in inputs[-1]


@pytest.mark.asyncio(loop_scope="function")
async def test_other_failure_does_not_retry_without_plot(fake_run: Any, tmp_path: Any) -> None:
    fake = fake_run(subprocess.TimeoutExpired("claude", 1))
    result = await ClaudeCliAdjudicator(_client(tmp_path)).adjudicate_identity(
        "ABC-1", PLOT_CONFLICTS, IdentityQuestion(120, PLOT_CONFLICTS)
    )
    assert result.identity.reason == "裁决请求失败：超时"
    assert len(fake.calls) == 2  # 一次请求 (含 CLI 自己的一次重试), 没有去掉简介重问


@pytest.mark.asyncio(loop_scope="function")
async def test_identity_failure_category_is_not_overwritten_by_later_requests(fake_run: Any, tmp_path: Any) -> None:
    """重问也失败时, 身份结论的失败类别是身份请求自己的 (超时), 不被后面的请求覆盖."""
    fake_run(_done(_stdout(BLOCKED, is_error=True)), subprocess.TimeoutExpired("claude", 1))
    result = await ClaudeCliAdjudicator(_client(tmp_path)).adjudicate_identity(
        "ABC-1", PLOT_CONFLICTS, IdentityQuestion(120, PLOT_CONFLICTS)
    )
    assert result.identity.failed and result.identity.reason == "裁决请求失败：超时"


@pytest.mark.asyncio(loop_scope="function")
async def test_blocked_request_is_not_retried_by_the_cli(fake_run: Any, tmp_path: Any) -> None:
    """内容审核拦截: 重试必定还会被拦, 子进程只调用一次 (其他失败仍重试一次)."""
    fake = fake_run(_done(_stdout(BLOCKED, is_error=True)))
    answer = await _client(tmp_path).ask_answer("A-1", "s", "u")
    assert answer.text is None and answer.failure == "内容审核拦截"
    assert len(fake.calls) == 1


@pytest.mark.asyncio(loop_scope="function")
async def test_unparsable_identity_then_timed_out_group_keeps_parse_reason(fake_run: Any, tmp_path: Any) -> None:
    """身份请求答复解析不了, 接着拆组的字段请求超时: 身份理由仍是「答复无法解析」, 不被字段请求的超时覆盖."""
    fake_run(_done(_stdout("not json")), subprocess.TimeoutExpired("claude", 1))
    result = await ClaudeCliAdjudicator(_client(tmp_path)).adjudicate_identity(
        "ABC-1", CONFLICTS, IdentityQuestion(120, CONFLICTS)
    )
    assert result.identity.failed and result.identity.reason == "裁决请求失败：答复无法解析"
    assert result.rulings[F.TITLE].failed


def test_env_strips_inherited_claude_session_vars(monkeypatch: pytest.MonkeyPatch) -> None:
    """从 Claude 会话里重启的开发版会继承会话变量; 子进程不能带着它们, 否则会用那个会话的账号."""
    from amane.llm.claude_cli import ClaudeCliClient

    for k, v in {
        "CLAUDE_CODE_OAUTH_TOKEN": "x",
        "CLAUDE_CODE_SDK_HAS_HOST_AUTH_REFRESH": "1",
        "CLAUDE_CODE_ACCOUNT_UUID": "u",
        "CLAUDE_AGENT_SDK_VERSION": "1",
        "CLAUDECODE": "1",
        "ANTHROPIC_API_KEY": "k",
        "CLAUDE_CONFIG_DIR": "C:/cfg",
        "AMANE_KEEP_ME": "1",
    }.items():
        monkeypatch.setenv(k, v)
    env = ClaudeCliClient(model="m")._env()
    assert not [k for k in env if k.startswith(("CLAUDE_CODE_", "CLAUDE_AGENT_SDK_"))]
    assert "CLAUDECODE" not in env and "ANTHROPIC_API_KEY" not in env
    assert env["CLAUDE_CONFIG_DIR"] == "C:/cfg" and env["AMANE_KEEP_ME"] == "1"

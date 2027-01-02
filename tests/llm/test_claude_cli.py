"""经本机 Claude Code 无界面模式裁决: 子进程用假的 ``subprocess.run`` 替身, 不起真进程 (真机用例默认跳过)."""

import asyncio
import json
import os
import subprocess
import sys
import threading
import time
from datetime import UTC, datetime, timedelta, tzinfo
from pathlib import Path
from typing import Any

import pytest
from structlog.testing import capture_logs

from amane.aggregate.reconcile import compare_field
from amane.config import NfoImportConfig, NfoLlmProvider
from amane.db.models import FacetKind
from amane.enums import QUOTA_COOLDOWN_FAILURE, QUOTA_EXHAUSTED_FAILURE, MetadataField
from amane.llm import claude_cli, offline
from amane.llm import router as router_llm
from amane.llm.adjudicator import (
    Choice,
    ClaudeCliAdjudicator,
    LLMAdjudicator,
    build_adjudicator,
)
from amane.llm.claude_cli import ClaudeCliClient, parse_reset_time, parse_result
from amane.llm.facet_dedup import ClaudeCliFacetGrouper, DedupItem, LLMFacetGrouper, build_facet_grouper
from amane.llm.failures import collect_failures
from amane.llm.shared_slots import SharedModelSlots

F = MetadataField

CONFLICTS = [compare_field(F.TITLE, "中文标题", "日本語タイトル", {"dmm": "日本語タイトル"})]
ANSWER = json.dumps(
    {
        "rulings": [{"field": "title", "choice": "nfo", "confidence": 0.9, "reason": "中文是译文"}],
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
        monkeypatch.setattr(claude_cli, "_run_tree", fake)  # (fork) Windows 走它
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


@pytest.mark.asyncio(loop_scope="function")
async def test_usage_limit_cooldown_is_shared_between_recompute_workers(fake_run: Any, tmp_path: Any) -> None:
    """(fork) 重算子进程之间共用 CLI 额度冷却: 一个客户端撞上限额后登记, 同一份共享状态下的另一个客户端 (另一个子进程) 不再起进程;
    闸门不带共享状态时 (普通刮削) 各管各的."""
    fake = fake_run(_done(_stdout("You've hit your limit · resets 3pm (America/New_York)", is_error=True), 1))
    slots = SharedModelSlots.create(llm=1, cli=1)
    with offline.offline_gate(offline.OfflineGate(allow_calls=True, slots=slots)):
        assert (await _client(tmp_path).ask_answer("A-1", "s", "u")).failure == QUOTA_EXHAUSTED_FAILURE
        until = slots.cooldown_until()
        assert until is not None
        other = _client(tmp_path)
        assert (await other.ask_answer("A-2", "s", "u")).failure == QUOTA_COOLDOWN_FAILURE
        assert other.cooldown_until == until
    assert len(fake.calls) == 1
    assert not _client(tmp_path).cooling_down()  # 没有闸门: 看不到重算子进程的冷却
    slots.publish_cooldown(until - timedelta(seconds=30))  # 登记更早的结束时刻不会缩短冷却
    assert slots.cooldown_until() == until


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


@pytest.mark.parametrize(
    ("now", "text", "expected"),
    [  # (fork, Q613) 只有月日的重置时刻取离现在最近的一年
        (datetime(2027, 1, 1, 0, 30, tzinfo=UTC), "resets Dec 31, 12am (UTC)", datetime(2026, 12, 31, tzinfo=UTC)),
        (datetime(2026, 12, 31, 23, 0, tzinfo=UTC), "resets Jan 2, 11am (UTC)", datetime(2027, 1, 2, 11, tzinfo=UTC)),
        (datetime(2026, 12, 31, 23, 0, tzinfo=UTC), "resets Dec 30, 12am (UTC)", datetime(2026, 12, 30, tzinfo=UTC)),
        (datetime(2027, 1, 1, 0, 30, tzinfo=UTC), "resets Jan 3, 12am (UTC)", datetime(2027, 1, 3, tzinfo=UTC)),
    ],
)
def test_dated_reset_across_the_new_year(now: datetime, text: str, expected: datetime) -> None:
    assert parse_reset_time(text, now) == expected


@pytest.mark.parametrize(
    "fixed",
    [datetime(2027, 1, 1, 12, tzinfo=UTC), datetime(2026, 12, 31, 12, tzinfo=UTC)],
    ids=["jan-1", "dec-31"],
)
@pytest.mark.asyncio(loop_scope="function")
async def test_just_passed_dated_reset_gets_minimum_cooldown(
    fake_run: Any, tmp_path: Any, monkeypatch: pytest.MonkeyPatch, fixed: datetime
) -> None:
    class Frozen(datetime):
        @classmethod
        def now(cls, tz: tzinfo | None = None) -> Frozen:
            at = fixed.astimezone(tz) if tz is not None else fixed.astimezone().replace(tzinfo=None)
            return cls.combine(at.date(), at.timetz())

    monkeypatch.setattr(claude_cli, "datetime", Frozen)
    yesterday = fixed - timedelta(days=1)
    text = f"You've hit your weekly limit \u00b7 resets {yesterday:%b} {yesterday.day}, 12am (UTC)"
    body = json.dumps({"type": "result", "is_error": True, "api_error_status": 429, "result": text}).encode()
    fake_run(_done(body, 1))
    client = _client(tmp_path)
    assert await client.ask("A-1", "s", "u") is None
    assert client._cooldown_until is not None
    # 最小冷却, 不是 30 分钟也不是一年后
    assert timedelta(seconds=30) < client._cooldown_until - fixed <= timedelta(minutes=2)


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
    assert "中文标题" in fake.calls[0]["input"].decode("utf-8")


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
    not os.environ.get("AMANE_REAL_CLAUDE_CLI"),
    reason="真调 claude 要登录账号并产生用量, CI 不跑; 本机设 AMANE_REAL_CLAUDE_CLI=1",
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
    with collect_failures() as recorder:
        assert await grouper.group(FacetKind.STUDIO, [DedupItem("A社", 3), DedupItem("Ａ社", 1)], []) is None
    assert len(recorder.failures) == 1


def test_build_facet_grouper_provider_switch(monkeypatch: pytest.MonkeyPatch) -> None:
    def no_http(*args: Any, **kwargs: Any) -> Any:
        raise AssertionError("claude_cli 方式不应构造 HTTP 模型")

    monkeypatch.setattr(router_llm, "build_model", no_http)
    monkeypatch.setattr(router_llm, "llm_http_client", no_http)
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
    """请求失败 (内容审核拦截) 的裁决带失败理由, 且与「模型判定定不下」(``Ruling.failed`` 为假) 分开."""
    fake_run(_done(_stdout(BLOCKED, is_error=True)))
    adjudicator = ClaudeCliAdjudicator(_client(tmp_path))
    ruling = (await adjudicator.adjudicate("ABC-1", CONFLICTS))[F.TITLE]
    assert ruling.failed and ruling.reason == "裁决请求失败：内容审核拦截"
    assert "safeguards" not in ruling.reason
    assert await adjudicator.try_adjudicate("ABC-1", CONFLICTS) is None


@pytest.mark.asyncio(loop_scope="function")
async def test_failure_category_recorded_through_kept_path(fake_run: Any, tmp_path: Any) -> None:
    """配了留存 (走 ``_ask_kept`` 的留存分支) 时失败类别同样记下, 失败答复不进留存."""
    from amane.llm.adjudicator import CallSignature, RulingStore

    store = RulingStore(tmp_path / "llm_rulings.db")
    try:
        fake_run(_done(_stdout(BLOCKED, is_error=True)))
        adjudicator = ClaudeCliAdjudicator(_client(tmp_path))
        adjudicator.keep_rulings(store, CallSignature(model="claude_cli/sonnet"))
        result = await adjudicator.adjudicate("ABC-1", CONFLICTS)
        assert result[F.TITLE].reason == "裁决请求失败：内容审核拦截"
    finally:
        await store.close()


def test_api_failure_400_with_safeguard_is_content_blocked() -> None:
    from amane.llm.adjudicator import _api_failure

    class _Err(Exception):
        status_code = 400

    assert _api_failure(_Err("request flagged by safeguards")) == "内容审核拦截"
    assert _api_failure(_Err("bad request")) == "接口返回 400"
    assert _api_failure(RuntimeError("x")) == "接口异常"


@pytest.mark.asyncio(loop_scope="function")
async def test_blocked_request_is_not_retried_by_the_cli(fake_run: Any, tmp_path: Any) -> None:
    """内容审核拦截: 重试必定还会被拦, 子进程只调用一次 (其他失败仍重试一次)."""
    fake = fake_run(_done(_stdout(BLOCKED, is_error=True)))
    answer = await _client(tmp_path).ask_answer("A-1", "s", "u")
    assert answer.text is None and answer.failure == "内容审核拦截"
    assert len(fake.calls) == 1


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


@pytest.mark.asyncio(loop_scope="function")
@pytest.mark.parametrize(
    ("gate_timeout", "expected"),
    [(None, 180.0), (60.0, 60.0), (300.0, 180.0)],
    ids=["闸门没给时限: 用客户端的", "闸门的更短: 用闸门的", "闸门的更长: 仍用客户端的"],
)
async def test_offline_gate_can_only_shorten_the_cli_timeout(
    fake_run: Any, tmp_path: Any, gate_timeout: float | None, expected: float
) -> None:
    """(fork) 重算给闸门设了更短的 CLI 时限时按它; 普通路径 (没有闸门) 照旧用客户端的."""
    fake = fake_run(_done(_stdout("ok")))
    with offline.offline_gate(offline.OfflineGate(allow_calls=True, cli_timeout=gate_timeout)):
        assert await _client(tmp_path).ask("A-1", "s", "u") == "ok"
    assert await _client(tmp_path).ask("A-2", "s", "u") == "ok"
    assert [c["timeout"] for c in fake.calls] == [expected, 180.0]


@pytest.mark.asyncio(loop_scope="function")
@pytest.mark.parametrize(
    ("first", "partial"),
    [
        (subprocess.TimeoutExpired("claude", 1), "no output"),
        (subprocess.TimeoutExpired("claude", 1, output=b'{"type":"system"}'), 'stdout 17 bytes: {"type":"system"}'),
        (subprocess.TimeoutExpired("claude", 1, output=b"", stderr="连接中".encode()), "stderr 9 bytes: 连接中"),
        (subprocess.TimeoutExpired("claude", 1, output=b"x" * 1000), "stdout 1000 bytes: " + "x" * 300),
        (_done(b"", 1, b"boom"), None),
    ],
    ids=["一点输出都没有", "只收到开头", "只有 stderr", "输出很长只留结尾", "不是超时: 不记"],
)
async def test_timeout_logs_the_output_received_before_it(
    fake_run: Any, tmp_path: Any, first: Any, partial: str | None
) -> None:
    """(fork) 超时被结束时, 已经收到的输出摘要写进「attempt failed」日志, 分得清卡在拿到回应之前还是输出到一半."""
    fake_run(first, _done(_stdout("ok")))
    with capture_logs() as logs:
        assert await _client(tmp_path).ask("A-1", "s", "u") == "ok"
    failed = next(e for e in logs if e["event"] == "claude cli attempt failed")
    assert failed.get("partial") == partial


def _result(result: str = "ok", *, is_error: bool = False, **extra: Any) -> bytes:
    obj = {"type": "result", "subtype": "success", "is_error": is_error, "result": result, **extra}
    return json.dumps(obj, ensure_ascii=False).encode("utf-8")


def _usage(model: str) -> dict[str, Any]:
    return {model: {"outputTokens": 5}}


def _option(call: dict[str, Any], name: str) -> str | None:
    args = call["args"]
    return args[args.index(name) + 1] if name in args else None


@pytest.mark.asyncio(loop_scope="function")
async def test_model_is_given_per_call(fake_run: Any, tmp_path: Any) -> None:
    fake = fake_run(_done(_stdout("ok")))
    client = _client(tmp_path)
    await client.ask("A-1", "s", "u", model="claude-opus-latest")
    await client.ask("A-2", "s", "u", model="claude-opus-5-5")
    await client.ask("A-3", "s", "u")
    assert [_option(c, "--model") for c in fake.calls] == ["opus", "claude-opus-5-5", "sonnet"]
    assert not any("--fallback-model" in c["args"] for c in fake.calls)


@pytest.mark.asyncio(loop_scope="function")
async def test_asking_the_backup_is_a_fresh_identical_request(fake_run: Any, tmp_path: Any) -> None:
    """(fork) 主用被拦后问备用: 新起进程, 命令行只有型号不同, 输入一字不差, 不续接会话."""
    fake = fake_run(_done(_stdout(BLOCKED, is_error=True)), _done(_stdout("ok")))
    client = _client(tmp_path)
    assert (await client.ask_answer("A-1", "系统", "题面", model="claude-opus-5-6")).failure == "内容审核拦截"
    assert await client.ask("A-1", "系统", "题面", model="claude-opus-5-5") == "ok"
    first, second = fake.calls
    assert [(a, b) for a, b in zip(first["args"], second["args"], strict=True) if a != b] == [
        ("claude-opus-5-6", "claude-opus-5-5")
    ]
    assert first["input"] == second["input"] == "题面".encode()
    assert not {"--resume", "--continue", "-r", "-c"} & set(second["args"])


@pytest.mark.parametrize(
    ("model", "backup", "expected"),
    [
        ("claude-opus-latest", "claude-opus-5-5", "claude-opus-5-5"),
        ("claude-opus-5-5", "claude-opus-latest", "opus"),
        ("claude-opus-latest", "opus", None),
        ("claude-opus-5-5", "claude-opus-5-5", None),
        ("claude-opus-5-5", None, None),
        ("", "claude-opus-5-5", None),
    ],
)
def test_fallback_model_is_passed_only_when_it_differs(model: str, backup: str | None, expected: str | None) -> None:
    args = ClaudeCliClient(model=model)._args("claude", "sys", fallback_model=backup)
    assert _option({"args": args}, "--fallback-model") == expected


@pytest.mark.asyncio(loop_scope="function")
@pytest.mark.parametrize(
    ("model", "backup", "answered", "switched"),
    [
        ("claude-opus-latest", "claude-opus-5-5", "claude-opus-5-5", True),
        ("claude-opus-latest", "claude-opus-5-5", "claude-opus-5-5-20260101", True),
        ("claude-opus-latest", "claude-opus-5-5", "claude-opus-5-6", False),
        ("claude-opus-5-5", "claude-opus-latest", "claude-opus-5-6", True),
        ("claude-opus-5-5", "claude-opus-latest", "claude-opus-5-5[1m]", False),
        ("claude-opus-latest", "claude-sonnet-latest", "claude-sonnet-5-6", True),
        ("claude-opus-latest", None, "claude-opus-5-5", False),
    ],
)
async def test_tells_when_claude_code_switched_by_itself(
    fake_run: Any, tmp_path: Any, model: str, backup: str | None, answered: str, switched: bool
) -> None:
    fake_run(_done(_result(modelUsage=_usage(answered), stop_reason="end_turn")))
    answer = await _client(tmp_path).ask_answer("A-1", "s", "u", model=model, fallback_model=backup)
    assert (answer.model, answer.by_cli_fallback, answer.stop_reason) == (answered, switched, "end_turn")


@pytest.mark.asyncio(loop_scope="function")
@pytest.mark.parametrize(
    ("response", "category", "calls"),
    [
        (_done(_result("There's an issue with the selected model (x).", is_error=True), 1), "型号不可用", 1),
        (_done(_result("API Error", is_error=True, api_error_status=404), 1), "型号不可用", 1),
        (_done(_result("API Error: 529 overloaded_error", is_error=True), 1), "过载", 2),
        (_done(_result("API Error: 429 rate_limit_error", is_error=True), 1), "接口限流", 2),
        (_done(b"", 1, b"API Error: Connection error."), "连不上接口", 2),
        (_done(_result("Please run /login", is_error=True), 1), "登录或密钥被拒", 2),
        (_done(_result("API Error: 500", is_error=True, api_error_status=500), 1), "CLI 退出码 1", 2),
        (_done(_result("", stop_reason="refusal")), "内容审核拦截", 1),
    ],
)
async def test_failure_categories_and_same_model_retry(
    fake_run: Any, tmp_path: Any, response: Any, category: str, calls: int
) -> None:
    fake = fake_run(response)
    answer = await _client(tmp_path).ask_answer("A-1", "s", "u")
    assert (answer.text, answer.failure, len(fake.calls)) == (None, category, calls)


@pytest.mark.asyncio(loop_scope="function")
async def test_failed_result_still_reports_the_model(fake_run: Any, tmp_path: Any) -> None:
    fake_run(_done(_result("boom", is_error=True, modelUsage=_usage("claude-opus-5-5")), 1))
    answer = await _client(tmp_path).ask_answer(
        "A-1", "s", "u", model="claude-opus-latest", fallback_model="claude-opus-5-5"
    )
    assert (answer.model, answer.by_cli_fallback) == ("claude-opus-5-5", True)


def test_env_strips_model_overrides(monkeypatch: pytest.MonkeyPatch) -> None:
    """(fork) 从会话里重启的开发版带着默认型号变量; 带进子进程「最新」就会被改掉."""
    names = (
        "ANTHROPIC_DEFAULT_OPUS_MODEL",
        "ANTHROPIC_DEFAULT_SONNET_MODEL",
        "ANTHROPIC_MODEL",
        "ANTHROPIC_SMALL_FAST_MODEL",
    )
    for name in names:
        monkeypatch.setenv(name, "claude-opus-5-5")
    assert not set(names) & set(ClaudeCliClient(model="m")._env())


@pytest.mark.skipif(sys.platform != "win32", reason="Windows 专有: .cmd 包装")
def test_timeout_returns_promptly_when_claude_is_a_cmd_wrapper(tmp_path: Path) -> None:
    """超时设 1 秒: 包装底下的进程 (占着输出管道) 一起杀掉, 不等它 12 秒后自己退出."""
    sleeper = tmp_path / "sleeper.py"
    sleeper.write_text("import time\ntime.sleep(12)\n", encoding="utf-8")
    wrapper = tmp_path / "claude.cmd"
    wrapper.write_text(f'@echo off\r\n"{sys.executable}" "{sleeper}"\r\n', encoding="mbcs")

    begun = time.monotonic()
    outcome = _client(tmp_path)._run([str(wrapper)], "user", 1.0)

    assert outcome.error.startswith("timeout"), outcome
    assert time.monotonic() - begun < 9


@pytest.mark.skipif(sys.platform != "win32", reason="Windows 专有: taskkill")
def test_timeout_still_returns_when_taskkill_cannot_run(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    def broken(*args: Any, **kwargs: Any) -> Any:
        raise OSError("no taskkill")

    monkeypatch.setattr(claude_cli.subprocess, "run", broken)
    begun = time.monotonic()
    with pytest.raises(subprocess.TimeoutExpired):
        claude_cli._run_tree(
            [sys._base_executable, "-c", "import time; time.sleep(30)"],
            input=b"",
            timeout=1.0,
            cwd=tmp_path,
            env=dict(os.environ),
            creationflags=0x08000000,
        )
    assert time.monotonic() - begun < 15

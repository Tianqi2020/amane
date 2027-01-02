"""(fork) 大模型调用台账验收 (Q253④ Q437 Q466 Q480 Q515 Q539 Q570 Q586② Q598 Q602)."""

from __future__ import annotations

import asyncio
import subprocess
import sys
import time
from pathlib import Path
from typing import Any, cast

import pytest
from pydantic_ai.exceptions import ContentFilterError
from pydantic_ai.messages import ModelMessage, ModelResponse, TextPart
from pydantic_ai.models.function import AgentInfo, FunctionModel

from amane.aggregate.unmask_llm import UnmaskQuestion
from amane.app.runtime import build_hot_translator
from amane.config import HotSettings
from amane.config.manager import NfoImportConfig
from amane.db.models import FacetKind
from amane.enums import ApiType, Language, MetadataField
from amane.llm import TranslationCache, build_translator, service_process, translation_check
from amane.llm.adjudicator import build_adjudicator
from amane.llm.availability import Pause, TranslationGate
from amane.llm.claude_cli import ClaudeCliClient, CliAnswer
from amane.llm.failures import TranslationFailureKind as K
from amane.llm.failures import collect_failures, record_failure
from amane.llm.model_switch import ModelSwitch
from amane.llm.service_guard import BackendProbe, TranslationServiceGuard
from amane.llm.term_guard import protect
from amane.llm.translator import LLMTranslator
from amane.utils.refusal import is_translation_refusal

T, F = Language.ZH_CN, MetadataField.TITLE
TEXT = "新人デビューの記録です"


class _Cli:
    def __init__(self, answer: CliAnswer) -> None:
        self.answer = answer
        self.calls: list[tuple[str, str, str | None]] = []

    async def ask_answer(
        self, label: str, system: str, user: str, *, model: str | None = None, fallback_model: str | None = None
    ) -> CliAnswer:
        self.calls.append((system, user, model))
        return self.answer


def _subscription(cli: _Cli, fallback: str = "") -> Any:
    return build_translator(
        enabled=True,
        api_type=ApiType.CHAT,
        api_key=None,
        base_url="http://127.0.0.1:1/v1",
        model="sakura",
        rate_limit=100,
        fallback_model=fallback,
        cli_client=cast("ClaudeCliClient", cli),
        cli_model="claude-sonnet-latest",
    )


@pytest.mark.asyncio
async def test_q586_translation_can_go_through_the_subscription() -> None:
    """Q586② / A-03 (用户 12-27): 翻译可改走 Claude 订阅, 不发接口请求、不要接口密钥."""
    cli = _Cli(CliAnswer("新人出道记录", "claude-sonnet-9"))
    assert await _subscription(cli).translate(TEXT, T, F) == "新人出道记录"
    [(_, user, model)] = cli.calls
    assert TEXT in user
    assert model == "claude-sonnet-latest"


@pytest.mark.parametrize(
    ("failure", "kind"),
    [("超时", K.TIMEOUT), ("找不到 claude", K.UNREACHABLE)],
)
@pytest.mark.asyncio
async def test_q586_subscription_failures_are_recorded(failure: str, kind: K) -> None:
    from amane.llm.fallback import CLI_NOT_FOUND, CLI_TIMEOUT

    category = {"超时": CLI_TIMEOUT, "找不到 claude": CLI_NOT_FOUND}[failure]
    with collect_failures() as recorder:
        assert await _subscription(_Cli(CliAnswer(None, failure=category))).translate(TEXT, T, F) is None
    assert [f.kind for f in recorder.failures] == [kind]


def test_q586_hot_settings_select_the_subscription(monkeypatch: pytest.MonkeyPatch) -> None:
    built: list[object] = []
    cli = _Cli(CliAnswer("x"))
    monkeypatch.setattr("amane.app.runtime.build_cli_client", lambda config: built.append(config) or cli)
    hot = HotSettings()
    llm = hot.llm.model_copy(
        update={"enabled": True, "api_key": "k", "model": "sakura", "provider": "claude_cli", "cli_model": "haiku"}
    )
    translator = build_hot_translator(hot.model_copy(update={"llm": llm}), None, None)
    assert built
    assert isinstance(translator, LLMTranslator)
    assert translator.model_name_for(TEXT) == "haiku"
    built.clear()
    build_hot_translator(hot.model_copy(update={"llm": llm.model_copy(update={"provider": "api"})}), None, None)
    assert not built


def test_q515_inner_collector_does_not_swallow_the_task_count() -> None:
    """Q515: 不变量 ③, 里层收到的同时记给外层, 各记一次."""
    with collect_failures() as outer, collect_failures() as inner:
        record_failure(F, K.UNREACHABLE)
    assert (len(outer.failures), len(inner.failures)) == (1, 1)


def test_q602_a_name_kept_once_but_rewritten_elsewhere_is_found() -> None:
    """Q602 (台账例 NACR-838 「めあ→梅亚」): 名在一处保住、别处被改写, 按出现次数查出; 换成代词的不算."""
    rewritten_names = translation_check.rewritten_names
    source = "めあは帰った。教授の手はめあの腰へ。"
    rewritten = "めあ回家了。教授的手伸向了梅亚的腰间。"
    pronoun = "めあ回家了。教授的手伸向了她的腰间。"
    assert rewritten_names(rewritten, source, ["めあ"], stored=True) == ["めあ"]
    assert rewritten_names(pronoun, source, ["めあ"], stored=True) == []
    # 汉字名里的日文新字体被写成简体 (亜 -> 亚) 也算改写
    assert rewritten_names("亜紀来了。亚纪笑了。", "亜紀が来た。亜紀が笑った。", ["亜紀"]) == ["亜紀"]


@pytest.mark.asyncio
async def test_q437_cli_grouping_failure_is_recorded(monkeypatch: pytest.MonkeyPatch, tmp_path: Path) -> None:
    """Q437 G0809-15."""
    from amane.llm.facet_dedup import ClaudeCliFacetGrouper, DedupItem
    from amane.llm.fallback import CLI_TIMEOUT

    client = ClaudeCliClient(model="opus", workdir=str(tmp_path))

    async def answer(*args: object, **kwargs: object) -> CliAnswer:
        return CliAnswer(None, failure=CLI_TIMEOUT)

    monkeypatch.setattr(client, "ask_answer", answer)
    with collect_failures() as recorder:
        items = [DedupItem(name="甲", count=1), DedupItem(name="乙", count=1)]
        assert await ClaudeCliFacetGrouper(client).group(FacetKind.STUDIO, items, []) is None
    assert [f.kind for f in recorder.failures] == [K.TIMEOUT]


def test_content_filter_is_a_refusal() -> None:
    from amane.llm.fallback import FailureCause, classify_error

    assert classify_error(ContentFilterError("x")).cause is FailureCause.REFUSAL


@pytest.mark.parametrize("source", ["ア神山キメラ", "義母と過ごした忘れられない夏の日"])
@pytest.mark.asyncio
async def test_q480_echoed_japanese_is_a_failure_not_a_translation(source: str) -> None:
    """Q480: 不变量 ④."""

    def echo(_messages: list[ModelMessage], _info: AgentInfo) -> ModelResponse:
        return ModelResponse(parts=[TextPart(source)])

    translator = LLMTranslator(FunctionModel(echo, model_name="echo"), rate_limit=100)
    with collect_failures() as recorder:
        assert await translator.translate(source, T, F) is None
    assert [f.kind for f in recorder.failures] == [K.INVALID_OUTPUT]


@pytest.mark.asyncio
async def test_q539_refused_unmask_ruling_goes_to_the_backup(monkeypatch: pytest.MonkeyPatch, tmp_path: Path) -> None:
    """Q539: 不变量 ③, 主用拒答换备用型号, 作答型号记下."""
    asked: list[str] = []

    async def answer(
        self: ClaudeCliClient,
        label: str,
        system: str,
        user: str,
        *,
        model: str | None = None,
        fallback_model: str | None = None,
    ) -> CliAnswer:
        asked.append(model or "")
        if len(asked) == 1:
            return CliAnswer("I can't help with this one.", model)
        return CliAnswer('{"rulings": [{"id": 1, "scores": {"中": 0.1, "校": 0.9}}]}', model)

    monkeypatch.setattr(ClaudeCliClient, "ask_answer", answer)
    config = NfoImportConfig.model_validate(
        {"llm_enabled": True, "provider": "claude_cli", "model": "claude-opus-5-5", "cli_workdir": str(tmp_path)}
    )
    adjudicator = build_adjudicator(config, unmask_fallback="claude-sonnet-5-5")
    assert adjudicator is not None
    question = UnmaskQuestion(1, MetadataField.TITLE, 2, "●", "女子●生", ("中", "校"))
    got = await adjudicator.adjudicate_unmask("AB-1", "t", [question])
    assert asked == ["claude-opus-5-5", "claude-sonnet-5-5"]
    assert got is not None
    assert got[1].model == "claude-sonnet-5-5"


@pytest.mark.asyncio
async def test_q598_local_unmanaged_service_reopens_without_waiting_ten_minutes() -> None:
    """Q598 / E-15: 本机看得到模型在列表里就开闸."""

    class _Backend:
        listed = False

        async def probe(self) -> BackendProbe:
            return BackendProbe(
                active=True, local=True, managed=False, running=True, listed=self.listed, models_dir=None
            )

        async def start(self) -> bool:
            raise AssertionError

        restart = start

    backend, gate = _Backend(), TranslationGate()
    gate.supervised = True
    guard = TranslationServiceGuard(backend, gate, poll_seconds=30, clock=lambda: 0.0)
    gate.report(Pause.MODEL_MISSING)
    await guard.check()
    assert gate.reason is Pause.MODEL_MISSING
    backend.listed = True
    await guard.check()
    assert gate.reason is None


@pytest.mark.skipif(sys.platform != "win32", reason="Windows 专有: 经 PowerShell 起进程")
def test_q253_slow_powershell_gets_90_seconds(monkeypatch: pytest.MonkeyPatch, tmp_path: Path) -> None:
    """Q253 ④: 电脑忙时 PowerShell 超过 30 秒也不报成失败."""
    waited: list[float] = []

    def slow(*_args: object, **kwargs: float) -> subprocess.CompletedProcess[bytes]:
        waited.append(kwargs["timeout"])
        raise subprocess.TimeoutExpired("powershell", kwargs["timeout"])

    monkeypatch.setattr(service_process.subprocess, "run", slow)
    with pytest.raises(service_process.SpawnError):
        service_process.spawn_detached([sys.executable], env={}, log_path=tmp_path / "svc.log")
    assert waited
    assert waited[0] >= 90


def test_q437_long_english_translation_is_not_taken_for_a_refusal() -> None:
    """Q437 G0809-09."""
    body = " She met her husband's boss again at the inn and could not look away." * 20
    assert not is_translation_refusal("I can't believe it." + body)


@pytest.mark.asyncio
async def test_q466_dead_service_is_not_restarted_every_round() -> None:
    """Q466 G0809-18: 起不来要退避."""

    class _Dead:
        starts = 0

        async def probe(self) -> BackendProbe:
            return BackendProbe(active=True, local=True, managed=True, running=False, listed=None, models_dir=None)

        async def start(self) -> bool:
            self.starts += 1
            return False

        restart = start

    now = 0.0
    backend, gate = _Dead(), TranslationGate()
    gate.supervised = True
    guard = TranslationServiceGuard(backend, gate, poll_seconds=30, clock=lambda: now)
    gate.report(Pause.SERVICE_DOWN)
    for step in range(20):
        now = step * 30.0
        await guard.check()
    assert backend.starts <= 6


@pytest.mark.asyncio
async def test_q466_japanese_is_not_queued_behind_all_the_english() -> None:
    """Q466 G0809-19."""
    switch = ModelSwitch(idle_seconds=0.01)
    order: list[str] = []

    async def job(name: str, primary: bool, delay: float) -> None:
        await asyncio.sleep(delay)
        async with switch.use(primary):
            order.append(name)
            await asyncio.sleep(0.05)

    english = [job(f"E{i}", False, i * 0.02) for i in range(12)]
    await asyncio.wait_for(asyncio.gather(*english, job("J", True, 0.03)), timeout=30)
    assert order.index("J") <= 5


@pytest.mark.skipif(sys.platform != "win32", reason="Windows 专有: .cmd 包装")
def test_q466_cli_timeout_kills_what_the_cmd_wrapper_started(tmp_path: Path) -> None:
    """Q466 G0809-17: 超时 1 秒不等包装底下的进程自己退出."""
    sleeper = tmp_path / "sleeper.py"
    sleeper.write_text("import time\ntime.sleep(15)\n", encoding="utf-8")
    wrapper = tmp_path / "claude.cmd"
    wrapper.write_text(f'@echo off\r\n"{sys.executable}" "{sleeper}"\r\n', encoding="mbcs")
    client = ClaudeCliClient(model="opus", path=str(wrapper), workdir=str(tmp_path))
    begun = time.monotonic()
    outcome = client._run([str(wrapper)], "user", 1.0)
    assert outcome.error.startswith("timeout")
    assert time.monotonic() - begun < 12


@pytest.mark.asyncio
async def test_q570_adding_a_name_to_the_term_table_keeps_the_old_translation(tmp_path: Path) -> None:
    """Q570 / A-04: 只有原文变了缓存才失效; 换术语表不让旧译文失效."""
    source = "架空りんは先生の涼子と出会った。二人はそのまま旅行に出かけた。"
    asked: list[int] = []

    def respond(_messages: list[ModelMessage], _info: AgentInfo) -> ModelResponse:
        asked.append(1)
        return ModelResponse(parts=[TextPart("⟦T1⟧和老师涼子相遇了。两个人就这样出门旅行了。")])

    cache = TranslationCache(tmp_path / "t.db")
    translator = LLMTranslator(FunctionModel(respond), cache, rate_limit=1000)
    first = protect(source, ["架空りん"])
    await translator.translate(first.text, T, MetadataField.PLOT)
    after = protect(source, ["架空りん", "涼子"])
    again = await translator.translate(after.text, T, MetadataField.PLOT)
    await cache.close()
    assert len(asked) == 1
    assert after.restore(again or "") == "架空りん和老师涼子相遇了。两个人就这样出门旅行了。"

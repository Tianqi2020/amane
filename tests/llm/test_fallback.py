"""备用型号的核心: 哪些原因换备用, 备用是哪个型号, 重试像第一次问一样."""

import json
from collections.abc import Callable

import httpx2
import pytest
from pydantic_ai.direct import model_request
from pydantic_ai.messages import ModelRequest, ModelResponse, SystemPromptPart, TextPart, UserPromptPart
from pydantic_ai.models import Model

from amane import task_issues
from amane.enums import ApiType, MetadataField
from amane.handlers.protocol import TaskHandler, TaskResult
from amane.llm import build_model
from amane.llm.claude_cli import ClaudeCliClient
from amane.llm.failures import TranslationFailureKind, collect_failures, record_failure, record_success
from amane.llm.fallback import (
    Attempt,
    BackupPlan,
    Failure,
    FailureCause,
    FallbackEvent,
    ModelSightings,
    UnavailableModels,
    ask_with_backup,
    attempt_from_cli,
    attempt_from_response,
    classify_cli_failure,
    classify_error,
    cli_error_category,
    collect_fallbacks,
    concrete_model,
    is_local_service,
    plan_backup,
    record_call,
)
from amane.llm.offline import ModelCallSkipped

_ENDPOINT = "https://api.example"


def _reply(
    model: str, *, text: str = "OK", stop_reason: str = "end_turn", category: str | None = None
) -> httpx2.Response:
    body: dict[str, object] = {
        "id": "msg_1",
        "type": "message",
        "role": "assistant",
        "model": model,
        "content": [{"type": "text", "text": text}] if text else [],
        "stop_reason": stop_reason,
        "stop_sequence": None,
        "usage": {"input_tokens": 1, "output_tokens": 1},
    }
    if stop_reason == "refusal":
        body["stop_details"] = {"type": "refusal", "category": category, "explanation": "no"}
    return httpx2.Response(200, json=body)


def _error(status: int, kind: str, message: str = "x") -> httpx2.Response:
    return httpx2.Response(
        status, json={"type": "error", "error": {"type": kind, "message": message}}, headers={"x-should-retry": "false"}
    )


async def _request(model: Model, system: str = "sys", user: str = "usr") -> ModelResponse:
    messages = [ModelRequest(parts=[SystemPromptPart(system), UserPromptPart(user)])]
    return await model_request(model, messages, model_settings={"max_tokens": 64})


async def _call(handler: Callable[[httpx2.Request], httpx2.Response]) -> ModelResponse:
    async with httpx2.AsyncClient(transport=httpx2.MockTransport(handler)) as client:
        model = build_model(
            ApiType.ANTHROPIC, base_url=_ENDPOINT, api_key="k", model="claude-opus-5-6", http_client=client
        )
        return await _request(model)


# ── 触发分类 ──

_CLI_CASES = [
    ("超时", FailureCause.TIMEOUT, True),
    ("内容审核拦截", FailureCause.BLOCKED, True),
    ("空结果", FailureCause.EMPTY, True),
    ("型号不可用", FailureCause.MODEL_UNAVAILABLE, True),
    ("过载", FailureCause.OVERLOADED, True),
    ("CLI 退出码 1", FailureCause.CLI_ERROR, True),
    ("CLI 没有返回结果", FailureCause.CLI_ERROR, True),
    ("请求失败", FailureCause.CLI_ERROR, True),
    ("额度用尽", FailureCause.QUOTA, False),
    ("额度冷却中", FailureCause.QUOTA, False),
    ("接口限流", FailureCause.RATE_LIMITED, False),
    ("连不上接口", FailureCause.UNREACHABLE, False),
    ("登录或密钥被拒", FailureCause.AUTH, False),
    ("请求过大", FailureCause.TOO_LARGE, False),
    ("无法运行 claude", FailureCause.CLI_UNAVAILABLE, False),
    ("找不到 claude", FailureCause.CLI_UNAVAILABLE, False),
    ("离线重算不调用模型", FailureCause.OFFLINE, False),
]


@pytest.mark.parametrize(("category", "cause", "switches"), _CLI_CASES)
def test_cli_failure(category: str, cause: FailureCause, switches: bool) -> None:
    failure = classify_cli_failure(category)
    assert failure is not None
    assert (failure.cause, failure.label, failure.cause.switches) == (cause, category, switches)


def test_cli_success_is_not_a_failure() -> None:
    assert classify_cli_failure("") is None


@pytest.mark.parametrize(
    ("detail", "expected"),
    [
        ("There's an issue with the selected model (claude-x). It may not exist.", "型号不可用"),
        ('API Error: 404 {"type":"error","error":{"type":"not_found_error","message":"model: x"}}', "型号不可用"),
        ('API Error: 529 {"type":"error","error":{"type":"overloaded_error"}}', "过载"),
        ("API Error: 429 rate_limit_error", "接口限流"),
        ("Invalid API key · Please run /login", "登录或密钥被拒"),
        ("API Error: 401 authentication_error", "登录或密钥被拒"),
        ("API Error: 413 request_too_large", "请求过大"),
        ("API Error: Connection error.", "连不上接口"),
        ("API Error: 500 Internal server error", None),
        ("something else", None),
    ],
)
def test_cli_error_category(detail: str, expected: str | None) -> None:
    assert cli_error_category(detail) == expected


@pytest.mark.asyncio
@pytest.mark.parametrize(
    ("response", "cause", "label", "switches"),
    [
        (_error(404, "not_found_error"), FailureCause.MODEL_UNAVAILABLE, "接口返回 404", True),
        (_error(400, "invalid_request_error", "safeguards"), FailureCause.BLOCKED, "内容审核拦截", True),
        (_error(400, "invalid_request_error"), FailureCause.HTTP_ERROR, "接口返回 400", True),
        (_error(500, "api_error"), FailureCause.SERVER_ERROR, "接口返回 500", True),
        (_error(529, "overloaded_error"), FailureCause.OVERLOADED, "接口返回 529", True),
        (_error(429, "rate_limit_error"), FailureCause.RATE_LIMITED, "接口返回 429", False),
        (_error(401, "authentication_error"), FailureCause.AUTH, "接口返回 401", False),
        (_error(403, "permission_error"), FailureCause.AUTH, "接口返回 403", False),
        (_error(402, "billing_error"), FailureCause.QUOTA, "额度到顶", False),
        (_error(413, "request_too_large"), FailureCause.TOO_LARGE, "接口返回 413", False),
    ],
)
async def test_http_error(response: httpx2.Response, cause: FailureCause, label: str, switches: bool) -> None:
    with pytest.raises(Exception) as caught:
        await _call(lambda _: response)
    failure = classify_error(caught.value)
    assert (failure.cause, failure.label, failure.cause.switches) == (cause, label, switches)


@pytest.mark.parametrize(
    ("error", "cause"),
    [
        (TimeoutError("t"), FailureCause.TIMEOUT),
        (httpx2.ConnectError("c"), FailureCause.UNREACHABLE),
        (ModelCallSkipped(), FailureCause.OFFLINE),
        (ValueError("v"), FailureCause.OTHER),
    ],
)
def test_other_errors(error: Exception, cause: FailureCause) -> None:
    assert classify_error(error).cause is cause


@pytest.mark.asyncio
async def test_missing_model_on_local_service_waits_instead() -> None:
    with pytest.raises(Exception) as caught:
        await _call(lambda _: _error(404, "not_found_error"))
    failure = classify_error(caught.value, local_service=is_local_service("http://127.0.0.1:11434/v1"))
    assert (failure.cause, failure.cause.switches) == (FailureCause.LOCAL_MODEL_MISSING, False)
    assert not is_local_service("https://api.example/v1")


@pytest.mark.asyncio
@pytest.mark.parametrize(
    ("kwargs", "cause", "switches"),
    [
        ({"text": "", "stop_reason": "refusal"}, FailureCause.REFUSAL, True),
        ({"text": "", "stop_reason": "refusal", "category": "cyber"}, FailureCause.REFUSAL, True),
        (
            {"text": "", "stop_reason": "refusal", "category": "reasoning_extraction"},
            FailureCause.REASONING_EXTRACTION,
            False,
        ),
        ({"text": ""}, FailureCause.EMPTY, True),
        ({"text": "half", "stop_reason": "max_tokens"}, FailureCause.TRUNCATED, True),
    ],
)
async def test_finish_reason(kwargs: dict[str, str], cause: FailureCause, switches: bool) -> None:
    response = await _call(lambda _: _reply("claude-opus-5-6", **kwargs))
    attempt = attempt_from_response(response, lambda _: None)
    assert attempt.failure is not None
    assert (attempt.failure.cause, attempt.failure.cause.switches) == (cause, switches)
    assert attempt.failure.refusal_category == kwargs.get("category")


@pytest.mark.parametrize(
    "cause",
    [FailureCause.REFUSAL, FailureCause.UNPARSABLE, FailureCause.INCOMPLETE, FailureCause.BAD_TRANSLATION],
)
def test_task_check_decides_usability(cause: FailureCause) -> None:
    response = ModelResponse(parts=[TextPart("x")], model_name="m", finish_reason="stop")
    for attempt in (attempt_from_response(response, lambda _: cause), attempt_from_cli("x", "m", "", lambda _: cause)):
        assert attempt == Attempt("x", "m", Failure.of(cause))
        assert cause.switches


def test_usable_answer_and_undecided_do_not_switch() -> None:
    assert attempt_from_cli('{"choice": "undecided"}', "m", "", lambda _: None).failure is None


def test_only_refusals_and_missing_model_skip_the_same_model_retry() -> None:
    assert {c for c in FailureCause if c.immediate} == {
        FailureCause.REFUSAL,
        FailureCause.BLOCKED,
        FailureCause.MODEL_UNAVAILABLE,
    }


# ── 主用 → 备用: 像第一次问一样 ──


@pytest.mark.asyncio
async def test_backup_gets_exactly_the_same_single_turn_request() -> None:
    bodies: list[dict[str, object]] = []

    def server(request: httpx2.Request) -> httpx2.Response:
        body = json.loads(request.content)
        bodies.append(body)
        if body["model"] == "claude-opus-5-6":
            return _reply(body["model"], text="我不能协助", stop_reason="refusal")
        return _reply(body["model"], text="答复")

    async with httpx2.AsyncClient(transport=httpx2.MockTransport(server)) as client:

        def ask(name: str):
            model = build_model(ApiType.ANTHROPIC, base_url=_ENDPOINT, api_key="k", model=name, http_client=client)

            async def run(system: str, user: str) -> Attempt:
                return attempt_from_response(await _request(model, system, user))

            return run

        outcome = await ask_with_backup(
            "系统提示", "题面", primary=ask("claude-opus-5-6"), backup=ask("claude-opus-5-5")
        )

    assert outcome.primary.failure is not None and outcome.primary.failure.cause is FailureCause.REFUSAL
    assert outcome.answer == Attempt("答复", "claude-opus-5-5")
    first, second = bodies
    assert second == {**first, "model": "claude-opus-5-5"}
    assert len(second["messages"]) == 1  # type: ignore[arg-type]
    assert "我不能协助" not in json.dumps(second, ensure_ascii=False)


def test_cli_backup_command_differs_only_in_model() -> None:
    primary = ClaudeCliClient(model="claude-opus-5-6")._args("claude", "sys")
    backup = ClaudeCliClient(model="claude-opus-5-5")._args("claude", "sys")
    assert [b for a, b in zip(primary, backup, strict=True) if a != b] == ["claude-opus-5-5"]
    assert "--no-session-persistence" in backup
    assert not {"--resume", "--continue", "-c", "-r"} & set(backup)


def _fixed(failure: Failure | None, seen: list[tuple[str, str]]):
    async def run(system: str, user: str) -> Attempt:
        seen.append((system, user))
        return Attempt(None if failure else "ok", None, failure)

    return run


@pytest.mark.asyncio
@pytest.mark.parametrize("cause", list(FailureCause))
async def test_backup_is_asked_once_and_only_for_switching_causes(cause: FailureCause) -> None:
    primary: list[tuple[str, str]] = []
    backup: list[tuple[str, str]] = []
    outcome = await ask_with_backup(
        "s", "u", primary=_fixed(Failure.of(cause), primary), backup=_fixed(Failure.of(cause), backup)
    )
    assert primary == [("s", "u")]
    assert backup == ([("s", "u")] if cause.switches else [])
    assert (outcome.backup is not None) is cause.switches


@pytest.mark.asyncio
async def test_good_answer_and_no_backup_ask_only_once() -> None:
    backup: list[tuple[str, str]] = []
    assert (await ask_with_backup("s", "u", primary=_fixed(None, []), backup=_fixed(None, backup))).backup is None
    failed = _fixed(Failure.of(FailureCause.REFUSAL), [])
    assert (await ask_with_backup("s", "u", primary=failed)).backup is None
    assert backup == []


@pytest.mark.asyncio
async def test_unavailable_primary_is_skipped_for_a_while() -> None:
    now = [0.0]
    window = UnavailableModels(clock=lambda: now[0])
    gone = Failure(FailureCause.MODEL_UNAVAILABLE, "接口返回 404", 404)
    window.mark("m", Failure.of(FailureCause.TIMEOUT), 30)
    window.mark("n", gone, 0)
    assert window.failure("m") is None and window.failure("n") is None
    window.mark("m", gone, 30)
    primary: list[tuple[str, str]] = []
    outcome = await ask_with_backup(
        "s", "u", primary=_fixed(None, primary), backup=_fixed(None, []), skip=window.failure("m")
    )
    assert (primary, outcome.primary.failure, outcome.answer.text) == ([], gone, "ok")
    # 没有备用时照常问主用
    await ask_with_backup("s", "u", primary=_fixed(None, primary), skip=window.failure("m"))
    assert primary == [("s", "u")]
    now[0] = 30 * 60
    assert window.failure("m") is None


# ── 备用用哪个型号 ──


def _sightings(*noted: tuple[str, str]) -> ModelSightings:
    sightings = ModelSightings()
    for requested, answered in noted:
        sightings.note(requested, answered)
    return sightings


@pytest.mark.parametrize(
    ("primary", "fallback", "expected"),
    [
        ("claude-opus-latest", "auto", BackupPlan("claude-opus-previous", "claude-opus-5-5")),
        ("opus", "auto", BackupPlan("claude-opus-previous", "claude-opus-5-5")),
        ("claude-sonnet-latest", "auto", BackupPlan("claude-sonnet-previous", "claude-sonnet-5-5")),
        ("claude-opus-5-5", "auto", BackupPlan("claude-opus-previous", "claude-opus-5", "claude-opus-5-5")),
        ("claude-haiku-latest", "auto", BackupPlan("claude-haiku-previous", None)),
        ("sakura", "auto", None),
        ("", "auto", None),
        ("claude-opus-latest", "", None),
        ("claude-opus-latest", "claude-opus-previous", BackupPlan("claude-opus-previous", "claude-opus-5-5")),
        ("claude-opus-latest", "claude-sonnet-previous", BackupPlan("claude-sonnet-previous", "claude-sonnet-5-5")),
        ("claude-opus-5-5", "claude-opus-latest", BackupPlan("claude-opus-latest", "claude-opus-5-6")),
        ("claude-opus-latest", "claude-opus-5-5", BackupPlan("claude-opus-5-5", "claude-opus-5-5")),
        ("claude-opus-latest", "claude-opus-5-6", None),
        ("claude-opus-5-5", "claude-opus-5-5", None),
        ("claude-opus-latest", "claude-opus-latest", None),
        ("sakura", "qwen3", BackupPlan("qwen3", "qwen3")),
    ],
)
def test_plan_backup(primary: str, fallback: str, expected: BackupPlan | None) -> None:
    assert plan_backup(primary, fallback, ModelSightings()) == expected


def test_newer_release_than_the_table_moves_both_models() -> None:
    sightings = _sightings(("claude-opus-latest", "claude-opus-5-7"))
    assert sightings.current("opus") == "claude-opus-5-7"
    plan = plan_backup("claude-opus-latest", "auto", sightings)
    assert plan is not None and plan.model == "claude-opus-5-6"


def test_only_answers_to_latest_requests_say_what_latest_is() -> None:
    sightings = _sightings(("claude-opus-5-5", "claude-opus-5-5"), ("claude-opus-previous", "claude-opus-5-5"))
    sightings.note("claude-opus-latest", "claude-opus-5-5", via_fallback=True)
    sightings.note("claude-opus-latest", "claude-haiku-5-5")
    sightings.note("claude-opus-latest", None)
    assert sightings.current("opus") == "claude-opus-5-6"
    # 按「最新」问到什么就是什么 (本机 Claude Code 较旧时会比表里旧)
    sightings.note("claude-opus-latest", "claude-opus-5-5")
    assert sightings.current("opus") == "claude-opus-5-5"


def test_seed_only_raises_the_current_version() -> None:
    sightings = ModelSightings()
    sightings.seed("claude-opus-5-5")
    assert sightings.current("opus") == "claude-opus-5-6"
    sightings.seed("claude-opus-6")
    assert sightings.current("opus") == "claude-opus-6"
    assert concrete_model("claude-opus-previous", sightings) == "claude-opus-5-6"


# ── 记录 ──


def test_collector_counts_switched_and_rescued_calls() -> None:
    refused = Failure.of(FailureCause.REFUSAL)
    with collect_fallbacks() as recorder:
        record_call(FallbackEvent("genre", "tag", "a"))
        assert recorder.summary() == ""
        record_call(FallbackEvent("fields", "ABC-1", "a", failure=refused, backup="b"))
        record_call(FallbackEvent("fields", "ABC-2", "a", failure=refused, backup="b", backup_failure=refused))
    assert (len(recorder.events), recorder.switched, recorder.rescued) == (3, 2, 1)
    assert recorder.summary() == "改用备用型号 2 次（备用答出 1 次）"
    record_call(FallbackEvent("fields", "ABC-3", "a", failure=refused, backup="b"))
    assert len(recorder.events) == 3


@pytest.mark.asyncio
async def test_task_level_count_includes_calls_collected_by_the_handler() -> None:
    """处理器里自己再套一层收集器时, 任务级的计数照样数得到."""
    refused = Failure.of(FailureCause.REFUSAL)

    class Handler(TaskHandler[dict, dict]):
        async def handle(self, payload: dict) -> TaskResult[dict]:
            with collect_fallbacks() as own:
                record_call(FallbackEvent("translate:title", "ABC-1", "a", failure=refused, backup="b"))
            assert own.switched == 1
            return TaskResult(success=True)

    result = await task_issues.run_collecting(Handler(dict, dict), {})
    assert result.llm_fallbacks == "改用备用型号 1 次（备用答出 1 次）"


def test_inner_failure_collectors_also_count_for_the_outer_one_once() -> None:
    """(fork) 处理器自己开的翻译失败收集器在里面时, 任务级那层照样收到, 每层只记一次."""
    with collect_failures() as task_level:
        with collect_failures() as handler_level:
            record_failure(MetadataField.PLOT, TranslationFailureKind.UNREACHABLE)
            record_success(MetadataField.TITLE)
        record_failure(MetadataField.TITLE, TranslationFailureKind.TIMEOUT)
    assert [f.kind for f in handler_level.failures] == [TranslationFailureKind.UNREACHABLE]
    assert [f.kind for f in task_level.failures] == [TranslationFailureKind.UNREACHABLE, TranslationFailureKind.TIMEOUT]
    assert (handler_level.successes, task_level.successes) == (1, 1)


@pytest.mark.asyncio
async def test_task_level_sees_unreachable_recorded_inside_the_handlers_collector() -> None:
    """(fork, Q515) 刮削、简介翻译、名称中文版自己套着收集器, 任务级的「连不上」照样记到."""

    class Handler(TaskHandler[dict, dict]):
        async def handle(self, payload: dict) -> TaskResult[dict]:
            with collect_failures() as own:
                record_failure(MetadataField.PLOT, TranslationFailureKind.UNREACHABLE)
            assert len(own.failures) == 1
            return TaskResult(success=True)

    result = await task_issues.run_collecting(Handler(dict, dict), {})
    assert result.llm_unreachable

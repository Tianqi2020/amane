"""(fork, Q586 / 清单 A-03) 翻译走订阅: 把本机 Claude Code (``claude -p``) 包成翻译器能用的 ``Model``.

用户 12-27:「把这些本地模型的翻译也加上可以通过 Grok/Claude 的方式 (订阅而不是 API)」; 这里接的是 Claude.
翻译器的重试、拒答识别、备用型号、失败归类照旧: CLI 的失败类别在这里换成各层认得的异常.
"""

from pydantic_ai.exceptions import ContentFilterError, ModelHTTPError
from pydantic_ai.messages import ModelMessage, ModelRequest, ModelResponse, SystemPromptPart, TextPart, UserPromptPart
from pydantic_ai.models.function import AgentInfo, FunctionModel

from . import offline
from .claude_cli import ClaudeCliClient
from .fallback import FailureCause, classify_cli_failure

_STATUS: dict[FailureCause, int] = {
    FailureCause.QUOTA: 402,
    FailureCause.RATE_LIMITED: 429,
    FailureCause.OVERLOADED: 529,
    FailureCause.AUTH: 401,
    FailureCause.TOO_LARGE: 413,
    FailureCause.MODEL_UNAVAILABLE: 404,
    FailureCause.SERVER_ERROR: 500,
}


def _raise(failure: str, model: str) -> None:
    found = classify_cli_failure(failure)
    cause = found.cause if found is not None else FailureCause.CLI_ERROR
    if cause is FailureCause.BLOCKED or cause is FailureCause.REFUSAL:
        raise ContentFilterError(failure)
    if cause is FailureCause.TIMEOUT:
        raise TimeoutError(failure)
    if cause in (FailureCause.UNREACHABLE, FailureCause.CLI_UNAVAILABLE):
        raise ConnectionError(failure)
    if cause in _STATUS:
        raise ModelHTTPError(_STATUS[cause], model, failure)
    raise RuntimeError(failure)


def cli_translate_model(client: ClaudeCliClient, model: str) -> FunctionModel:
    """``model``: ``--model`` 的写法 (具体型号、``claude-<档>-latest`` 或别名)."""

    async def respond(messages: list[ModelMessage], _info: AgentInfo) -> ModelResponse:
        parts = [part for message in messages if isinstance(message, ModelRequest) for part in message.parts]
        system = "\n".join(p.content for p in parts if isinstance(p, SystemPromptPart))
        user = "\n".join(str(p.content) for p in parts if isinstance(p, UserPromptPart))
        offline.check("translate:cli")  # (fork) 离线重算的模型闸门
        answer = await client.ask_answer("translate", system, user, model=model)
        if answer.text is None:
            _raise(answer.failure, model)
        return ModelResponse(
            parts=[TextPart(answer.text or "")],
            model_name=answer.model or model,
            finish_reason="length" if answer.stop_reason == "max_tokens" else "stop",
        )

    return FunctionModel(respond, model_name=model)

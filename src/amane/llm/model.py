"""大模型构造: 翻译与助理 (agent) 共用同一套 provider 映射, 各自的凭据与配置仍分离."""

from urllib.parse import urlsplit

import httpx2
from pydantic_ai.models import Model
from pydantic_ai.models.anthropic import AnthropicModel
from pydantic_ai.profiles.openai import OpenAIModelProfile
from pydantic_ai.providers.anthropic import AnthropicProvider
from pydantic_ai.providers.openai import OpenAIProvider

from ..enums import ApiType
from ..utils.claude_models import latest_line, previous_line  # (fork)
from .latest_model import LatestClaudeModel, ModelCatalog, PreviousClaudeModel  # (fork)
from .timeout_retry import NoTimeoutRetryAnthropic, NoTimeoutRetryOpenAI  # (fork)
from .tolerant import TolerantChatModel, TolerantResponsesModel

_RESPONSES_PROFILE = OpenAIModelProfile(tool_addition_mode=None)
"""``additional_tools`` 是 OpenAI 自家 Responses 端点专有的追加通道: 兼容端点 (DeepSeek 等) 静默
丢弃它, 工具就此到不了模型. 工具面现已全量声明, 无追加产生者; 保留该 profile 是为了重新引入延迟
载入时不必依赖端点实现该通道."""


def _responses_profile(base_url: str) -> OpenAIModelProfile | None:
    """只在非自家端点关闭 ``additional_tools``; 自家端点保留该通道, 无需改写前缀缓存."""
    return None if urlsplit(base_url).hostname == "api.openai.com" else _RESPONSES_PROFILE


def build_model(
    api_type: ApiType,
    *,
    base_url: str,
    api_key: str | None,
    model: str,
    http_client: httpx2.AsyncClient | None = None,
    sdk_retries_timeouts: bool = True,
    catalog: ModelCatalog | None = None,
    previous_of: str | None = None,
) -> Model:
    """按 ``api_type`` 构造 ``Model``. ``base_url`` / ``api_key`` / ``model`` 原样交给 provider, 不做改写.

    ``http_client`` 决定传输客户端归属: 传入时 provider 用它构造 SDK 客户端 (翻译路径由此携带
    proxy 与超时, 生命周期归调用方); 不传时由 pydantic-ai 构造并托管默认客户端 (助理路径).
    不检查 ``api_key``: 为空时由 provider 回退环境变量.

    (fork) ``sdk_retries_timeouts`` 为假 (翻译路径, 需同时给 ``http_client`` 与 ``api_key``) 时超时不由 SDK 重试, 见 ``timeout_retry``.
    (fork) 下面两个只对 ``ApiType.ANTHROPIC``: ``catalog`` 让「最新」与「上一版」共用型号列表; ``previous_of`` 是
    ``claude-<档>-previous`` 要比它旧的那个型号 (主用写的是具体型号时), 不给时比该档最新版旧一版.
    """

    def openai_provider() -> OpenAIProvider:  # (fork)
        if sdk_retries_timeouts:
            return OpenAIProvider(base_url=base_url, api_key=api_key, http_client=http_client)
        return OpenAIProvider(
            openai_client=NoTimeoutRetryOpenAI(base_url=base_url, api_key=api_key, http_client=http_client)
        )

    match api_type:
        case ApiType.CHAT:
            return TolerantChatModel(model, provider=openai_provider())
        case ApiType.RESPONSE:
            return TolerantResponsesModel(
                model,
                provider=openai_provider(),
                profile=_responses_profile(base_url),
            )
        case ApiType.ANTHROPIC:
            if sdk_retries_timeouts:
                provider = AnthropicProvider(api_key=api_key, base_url=base_url, http_client=http_client)
            else:  # (fork)
                client = NoTimeoutRetryAnthropic(api_key=api_key, base_url=base_url, http_client=http_client)
                provider = AnthropicProvider(anthropic_client=client)
            if (line := latest_line(model)) is not None:  # (fork) claude-opus-latest 这类写法
                return LatestClaudeModel(line, provider, catalog)
            if (line := previous_line(model)) is not None:  # (fork) 备用型号的「上一版」
                return PreviousClaudeModel(line, provider, catalog, of=previous_of)
            return AnthropicModel(model, provider=provider)

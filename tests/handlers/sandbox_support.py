"""离线重算 (沙盒 / ``RECOMPUTE``) 测试的共用替身: 间谍仓库、不许联网的爬虫、不许下载的网络客户端、带计数的模型."""

from __future__ import annotations

from collections.abc import Iterable
from typing import Any

from pydantic_ai.messages import ModelMessage, ModelResponse, TextPart
from pydantic_ai.models.function import AgentInfo, FunctionModel

from amane.config import HotSettings
from amane.crawlers.models import MediaMetadata
from amane.enums import MetadataField
from amane.parsing import ContentType

READ_PREFIXES = ("get_", "list_", "has_", "count_", "find_", "load_")
READ_NAMES = {
    "actor_ids_by_name",
    "actor_ids_by_match_key",
    "actor_male_names",
    "actor_strong_links",
    "actor_entities_with_ambiguity",
    "actor_match_keys",
    "actor_match_entities",
    "approved_costar_names",
    "revoked_costar_names",
    "costar_identity_check",
    "copy_duration",
    "movie_compilations",
    "unresolved_rescue_failures",
    "live_metadata_ids",
    "tag_translated_names",
}


class SpyRepo:
    """包住真仓库: 记下被调用过的方法; 任何不在只读清单里的方法一被访问就失败 (与 ``SandboxRepo`` 的清单各写各的)."""

    def __init__(self, real: Any) -> None:
        self._real = real
        self.calls: list[str] = []

    def __getattr__(self, name: str) -> Any:
        attr = getattr(self._real, name)
        if name.startswith("_") or not callable(attr):
            return attr
        self.calls.append(name)
        if not name.startswith(READ_PREFIXES) and name not in READ_NAMES:
            raise AssertionError(f"沙盒里调用了会写库的仓库方法: {name}")
        return attr


class Site:
    """假爬虫: 数请求次数 (沙盒里必须为 0)."""

    def __init__(self, data: MediaMetadata) -> None:
        self.data = data
        self.fetch_calls = 0

    async def fetch(self, query: Any, options: Any = None) -> MediaMetadata | None:
        self.fetch_calls += 1
        return self.data


class Factory:
    def __init__(self, data: dict[str, MediaMetadata]) -> None:
        self.sites = {name: Site(meta) for name, meta in data.items()}

    async def get_crawlers(self, names: Iterable[str]) -> dict[str, Any]:
        return {name: self.sites[name] for name in names if name in self.sites}

    def total_fetches(self) -> int:
        return sum(site.fetch_calls for site in self.sites.values())


class ForbiddenClient:
    """任何网络 / 下载调用都失败."""

    def __getattr__(self, name: str) -> Any:
        raise AssertionError(f"沙盒里不许碰网络客户端: {name}")


class CountingModel:
    """记下被请求的次数的模型 (沙盒里必须为 0, 允许调模型时才有)."""

    def __init__(self, reply: str = "译文") -> None:
        self.calls = 0
        self.reply = reply

    def model(self) -> FunctionModel:
        def respond(messages: list[ModelMessage], info: AgentInfo) -> ModelResponse:
            self.calls += 1
            return ModelResponse(parts=[TextPart(self.reply)])

        return FunctionModel(respond)


def hot(routes: list[str]) -> HotSettings:
    cfg = HotSettings()
    cfg.llm.translate_fields = [MetadataField.TITLE, MetadataField.PLOT]  # 用例要翻标题
    cfg.scraping.content_routes = {ContentType.CENSORED: routes}
    return cfg

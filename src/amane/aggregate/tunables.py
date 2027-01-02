"""(fork) 纯函数模块里可在设置里调的数值 (清单 E-21).

运行时与重算子进程用 ``bind`` 挂上热配置, 每次现读; 没挂时 (单独调用纯函数) 用设置的默认值.

模块级可变全局 ``_source`` 是代码规范「禁止全局变量」的例外: 取数值的是一批纯函数, 逐层传热配置会改动它们全部的签名与调用方;
只有 ``bind`` 写它."""

from __future__ import annotations

from collections.abc import Callable
from functools import cache

from .. import live_setting
from ..config.manager import ActorScrapingConfig, HotSettings, LLMConfig, ScrapingConfig, UnmaskConfig

__all__ = ["actor_settings", "bind", "llm_settings", "scraping_settings", "unmask_settings"]

_source: Callable[[], HotSettings] | None = None


def bind(source: Callable[[], HotSettings] | None) -> None:
    global _source  # noqa: PLW0603 启动时绑定一次的设置来源, 聚合层的纯函数拿不到注入
    _source = source
    live_setting.bind(source)


@cache
def _default_actor() -> ActorScrapingConfig:
    return ActorScrapingConfig()


@cache
def _default_scraping() -> ScrapingConfig:
    return ScrapingConfig()


def actor_settings() -> ActorScrapingConfig:
    return _default_actor() if _source is None else _source().actor_scraping


def scraping_settings() -> ScrapingConfig:
    return _default_scraping() if _source is None else _source().scraping


@cache
def _default_llm() -> LLMConfig:
    return LLMConfig()


def llm_settings() -> LLMConfig:
    return _default_llm() if _source is None else _source().llm


@cache
def _default_unmask() -> UnmaskConfig:
    return UnmaskConfig()


def unmask_settings() -> UnmaskConfig:
    return _default_unmask() if _source is None else _source().unmask

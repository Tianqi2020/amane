"""(fork) 「能不能翻译」只有一处判定 (``LLMConfig.can_translate``): 订阅方式不需要接口密钥 (清单 A-03).

订阅设置 (``provider`` / ``cli_model``) 用子类给出, 各处的结果要跟着这一处走.
"""

from types import SimpleNamespace
from typing import Any

import pytest

from amane.api.routes.actors import translate_actor_overview
from amane.config import HotSettings
from amane.config.manager import LLMConfig
from amane.db.models import Actor
from amane.enums import Language, MetadataField
from amane.handlers.actor_overview_translate import overview_translate_followups
from amane.handlers.translation_rejudge import rejudge_translations
from amane.llm.local_service import LocalServiceManager
from amane.scheduler.auto_retranslate import plot_translation_configured


class _Subscription(LLMConfig):
    provider: str = "claude_cli"
    cli_model: str = "claude-sonnet-latest"


def _hot(llm: LLMConfig) -> HotSettings:
    hot = HotSettings()
    scraping = hot.scraping.model_copy(
        update={"field_language": {MetadataField.PLOT: Language.ZH_CN, MetadataField.TAGS: Language.ZH_CN}}
    )
    return hot.model_copy(update={"llm": llm, "scraping": scraping})


def _llm(**kw: Any) -> dict[str, Any]:
    return {"enabled": True, "api_key": None, "translate_fields": {MetadataField.PLOT, MetadataField.TAGS}, **kw}


_SUBSCRIPTION = _hot(_Subscription(**_llm()))
_NO_KEY = _hot(LLMConfig(**_llm()))
_KEY = _hot(LLMConfig(**_llm(api_key="k")))
_CASES = [(_SUBSCRIPTION, True), (_KEY, True), (_NO_KEY, False)]
_IDS = ["订阅", "接口有密钥", "接口无密钥"]


@pytest.mark.parametrize(("hot", "ready"), _CASES, ids=_IDS)
def test_followups_auto_retranslate_and_tag_glyphs(hot: HotSettings, ready: bool) -> None:
    assert bool(overview_translate_followups(1, "紹介文です", hot)) is ready
    assert plot_translation_configured(hot) is ready
    assert (hot.tag_glyph_target() is Language.ZH_CN) is ready


@pytest.mark.asyncio
@pytest.mark.parametrize(("hot", "ready"), _CASES, ids=_IDS)
async def test_translate_overview_route(hot: HotSettings, ready: bool) -> None:
    async def get_actor(_actor_id: int) -> Any:
        return Actor(name="a", overview="紹介文です")

    async def find_tasks(**_kw: Any) -> list[Any]:
        return []

    async def create_task(**_kw: Any) -> Any:
        raise RuntimeError("queued")

    repo: Any = SimpleNamespace(get_actor=get_actor, find_tasks=find_tasks, create_task=create_task)
    config: Any = SimpleNamespace(hot=hot)
    try:
        await translate_actor_overview(1, repo, config)
    except Exception as exc:
        got = str(exc)
    assert (got == "queued") is ready, got


@pytest.mark.asyncio
@pytest.mark.parametrize(("hot", "ready"), _CASES, ids=_IDS)
async def test_translation_rejudge_runs(hot: HotSettings, ready: bool) -> None:
    asked = 0

    async def has_live_metadata() -> bool:
        nonlocal asked
        asked += 1
        return False

    store: Any = SimpleNamespace()
    repo: Any = SimpleNamespace(has_live_metadata=has_live_metadata)
    calls: list[int] = []

    async def rerun_ids(_store: Any) -> set[str]:
        calls.append(1)
        return set()

    with pytest.MonkeyPatch.context() as patched:
        patched.setattr("amane.handlers.translation_rejudge.rerun_rule_ids", rerun_ids)
        await rejudge_translations(repo, store, hot)
    assert (len(calls) == 2) is ready  # 实体修复查一次; 能翻译时重判再查一次


@pytest.mark.asyncio
@pytest.mark.parametrize(("hot", "ready"), _CASES, ids=_IDS)
async def test_local_service_status_says_requests_are_sent(hot: HotSettings, ready: bool) -> None:
    llm = hot.llm.model_copy(update={"base_url": "https://example.test/v1"})
    config: Any = SimpleNamespace(hot=hot.model_copy(update={"llm": llm}))
    manager = LocalServiceManager(config, SimpleNamespace())  # type: ignore[arg-type]
    assert (await manager.status()).llm_enabled is ready

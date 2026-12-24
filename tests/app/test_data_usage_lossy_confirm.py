"""数据管理页清除: 含「清除后可能找不回」(lossy) 的条目须带 ``confirm_lossy``, 后端校验 (代理工具调接口同样受约束)."""

from __future__ import annotations

from pathlib import Path
from types import SimpleNamespace
from typing import Any, cast
from unittest.mock import AsyncMock

import pytest

from amane.app.data_usage import DataClearStatus, DataUsageRefusal, clear_data_usage
from amane.enums import Language, MetadataField
from amane.llm.cache import TranslationCache

LOSSY_KEY = "data_dir/translation_cache"


def _runtime(tmp_path: Path, cache: TranslationCache) -> Any:
    config = SimpleNamespace(cold=SimpleNamespace(data_dir=tmp_path, log_dir=tmp_path / "logs"))
    repo = SimpleNamespace(record_translation_clear=AsyncMock())  # 备份另在 tests/undo 里测
    return cast("Any", SimpleNamespace(running_task_count=0, translation_cache=cache, config=config, repo=repo))


@pytest.mark.asyncio
async def test_lossy_without_confirmation_is_refused_and_nothing_is_cleared(tmp_path: Path) -> None:
    cache = TranslationCache(tmp_path / "translations.db")
    await cache.put("Hello", Language.ZH_CN, MetadataField.TITLE, "sys", "你好", "m")
    with pytest.raises(DataUsageRefusal, match="confirm_lossy"):
        await clear_data_usage(_runtime(tmp_path, cache), [LOSSY_KEY])
    assert await cache.get("Hello", Language.ZH_CN, MetadataField.TITLE, "sys", "m") is not None  # 一条都没清
    await cache.close()


@pytest.mark.asyncio
async def test_lossy_with_confirmation_is_cleared(tmp_path: Path) -> None:
    cache = TranslationCache(tmp_path / "translations.db")
    await cache.put("Hello", Language.ZH_CN, MetadataField.TITLE, "sys", "你好", "m")
    response = await clear_data_usage(_runtime(tmp_path, cache), [LOSSY_KEY], confirm_lossy=True)
    assert [(r.key, r.status, r.removed) for r in response.results] == [(LOSSY_KEY, DataClearStatus.CLEARED, 1)]
    assert await cache.get("Hello", Language.ZH_CN, MetadataField.TITLE, "sys", "m") is None
    await cache.close()


@pytest.mark.asyncio
async def test_confirmation_does_not_unlock_protected_items(tmp_path: Path) -> None:
    cache = TranslationCache(tmp_path / "translations.db")
    with pytest.raises(DataUsageRefusal, match="不可清除"):
        await clear_data_usage(_runtime(tmp_path, cache), ["data_dir/database"], confirm_lossy=True)
    await cache.close()

"""译文缓存 v2: 键含模型、v1 库迁移不丢行、旧行按刮削来历标注模型、翻译留痕事件."""

from __future__ import annotations

import sqlite3
from pathlib import Path

import pytest
from pydantic_ai.messages import ModelMessage, ModelResponse, TextPart
from pydantic_ai.models.function import AgentInfo, FunctionModel

from amane.enums import Language, MetadataField
from amane.llm.cache import (
    BASIS_INFERRED,
    BASIS_REMEMBERED,
    BASIS_UNKNOWN,
    LEGACY_MODEL_KEY,
    CachedTranslation,
    TranslationCache,
)
from amane.llm.translation_log import ZHCONV_MODEL, translation_log
from amane.llm.translator import LLMTranslator

T, F = Language.ZH_CN, MetadataField.TITLE


def _tr(row: CachedTranslation | None) -> str:
    """缓存行的译文 (没有行时测试直接失败)."""
    assert row is not None
    return row.translation


def _make_v1(path: Path, rows: int = 3) -> None:
    conn = sqlite3.connect(path)
    conn.execute(
        "CREATE TABLE translations (text_hash TEXT NOT NULL, target TEXT NOT NULL, field TEXT NOT NULL,"
        " prompt_hash TEXT NOT NULL, translation TEXT NOT NULL, PRIMARY KEY (text_hash, target, field, prompt_hash))"
    )
    conn.executemany(
        "INSERT INTO translations VALUES (?, ?, ?, ?, ?)",
        [(f"h{i}", "zh_cn", "plot", "p", f"译文{i}") for i in range(rows)],
    )
    conn.commit()
    conn.close()


@pytest.mark.asyncio
async def test_v1_database_migrates_without_losing_rows_and_keeps_the_old_table(tmp_path: Path) -> None:
    path = tmp_path / "translations.db"
    _make_v1(path, rows=3)
    cache = TranslationCache(path)
    assert len(await cache.rows(MetadataField.PLOT)) == 3
    await cache.close()
    conn = sqlite3.connect(path)
    pk = [r[1] for r in conn.execute("PRAGMA table_info(translations)") if r[5]]
    assert pk == ["text_hash", "target", "field", "prompt_hash", "model"] or set(pk) == {
        "text_hash",
        "target",
        "field",
        "prompt_hash",
        "model",
    }
    assert conn.execute("PRAGMA user_version").fetchone()[0] == 2
    rows = conn.execute("SELECT model, model_basis, translated_at FROM translations").fetchall()
    assert rows == [("", BASIS_UNKNOWN, None)] * 3
    kept = [r[0] for r in conn.execute("SELECT name FROM sqlite_master WHERE name LIKE 'translations_v1_%'")]
    assert len(kept) == 1 and conn.execute(f'SELECT COUNT(*) FROM "{kept[0]}"').fetchone()[0] == 3
    conn.close()
    again = TranslationCache(path)  # 再打开不重复迁移
    assert len(await again.rows(MetadataField.PLOT)) == 3
    await again.close()


@pytest.mark.asyncio
async def test_hit_requires_the_same_model_and_other_models_keep_their_rows(tmp_path: Path) -> None:
    cache = TranslationCache(tmp_path / "t.db")
    at = await cache.put("Hello", T, F, "sys", "你好", "model-a")
    assert (hit := await cache.get("Hello", T, F, "sys", "model-a")) is not None
    assert (hit.translation, hit.model, hit.model_basis, hit.translated_at) == (
        "你好",
        "model-a",
        "observed",
        at.isoformat(),
    )
    assert await cache.get("Hello", T, F, "sys", "model-b") is None  # 换模型不命中
    await cache.put("Hello", T, F, "sys", "您好", "model-b", model_basis=BASIS_REMEMBERED, retry_strategy="retry")
    assert _tr(await cache.get("Hello", T, F, "sys", "model-a")) == "你好"  # 旧译文仍在
    assert _tr(await cache.get("Hello", T, F, "sys", "model-b")) == "您好"
    assert len(await cache.rows(F)) == 2
    assert await cache.has_output("您好", F) and await cache.has_output("你好", F)  # 不看模型
    await cache.close()


@pytest.mark.parametrize(
    ("models", "labelled_model", "labelled_rows", "expected_basis"),
    [
        pytest.param({"sakura-14b-v2"}, "sakura-14b-v2", 3, BASIS_INFERRED, id="唯一就标注"),
        pytest.param({"a", "b"}, "", 0, BASIS_UNKNOWN, id="不唯一保持 unknown"),
        pytest.param(set(), "", 0, BASIS_UNKNOWN, id="没有来历保持 unknown"),
    ],
)
@pytest.mark.asyncio
async def test_legacy_rows_are_labelled_only_when_the_model_is_unique(
    tmp_path: Path, models: set[str], labelled_model: str, labelled_rows: int, expected_basis: str
) -> None:
    path = tmp_path / "t.db"
    _make_v1(path)
    cache = TranslationCache(path)
    assert await cache.label_legacy_models(models) == labelled_rows
    rows = await cache.rows(MetadataField.PLOT)
    assert {r.model for r in rows} == {labelled_model}
    assert await cache.label_legacy_models({"later-model"}) == 0  # 只跑一次: 之后来历变了也不再标
    await cache.close()
    conn = sqlite3.connect(path)
    assert conn.execute("SELECT model_basis FROM translations").fetchall() == [(expected_basis,)] * 3
    assert conn.execute("SELECT COUNT(*) FROM meta WHERE key=?", (LEGACY_MODEL_KEY,)).fetchone()[0] == 1
    conn.close()


@pytest.mark.asyncio
async def test_labelling_does_not_create_a_missing_cache_file(tmp_path: Path) -> None:
    cache = TranslationCache(tmp_path / "missing.db")
    assert await cache.label_legacy_models({"m"}) == 0
    assert not (tmp_path / "missing.db").exists()


# ---------------------------------------------------------------- 留痕事件


def _model(reply: str | None, name: str = "events") -> FunctionModel:
    async def respond(messages: list[ModelMessage], info: AgentInfo) -> ModelResponse:
        return ModelResponse(parts=[TextPart(reply)] if reply else [])

    return FunctionModel(respond, model_name=name)


@pytest.mark.asyncio
async def test_events_cover_model_call_cache_hit_and_zhconv_but_not_failure(tmp_path: Path) -> None:
    cache = TranslationCache(tmp_path / "t.db")
    t = LLMTranslator(_model("你好世界"), cache, rate_limit=1000.0)
    with translation_log() as events:
        assert await t.translate("Hello world", T, F) == "你好世界"  # 调模型
        assert await t.translate("Hello world", T, F) == "你好世界"  # 缓存命中
        assert await t.translate("電腦", T, F) == "电脑"  # 简繁转换, 不调模型
        failing = LLMTranslator(_model(None), TranslationCache(tmp_path / "f.db"), rate_limit=1000.0)
        assert await failing.translate("Hello again", T, F) is None  # 失败
    assert [(e.model, e.cache_hit, e.output) for e in events] == [
        ("events", False, "你好世界"),
        ("events", True, "你好世界"),
        (ZHCONV_MODEL, False, "电脑"),
    ]
    first, second = events[0], events[1]
    assert first.input_sha256 == second.input_sha256 and first.prompt_sha256 == second.prompt_sha256
    assert first.model_basis == "observed" and first.translated_at is not None
    assert second.translated_at == first.translated_at
    await cache.close()


@pytest.mark.asyncio
async def test_no_events_are_collected_outside_the_context(tmp_path: Path) -> None:
    cache = TranslationCache(tmp_path / "t.db")
    t = LLMTranslator(_model("你好世界"), cache, rate_limit=1000.0)
    assert await t.translate("Hello world", T, F) == "你好世界"
    with translation_log() as events:
        pass
    assert events == []
    await cache.close()


@pytest.mark.asyncio
async def test_changing_the_model_or_prompt_keeps_using_the_cached_translation_until_the_text_changes(
    tmp_path: Path,
) -> None:
    """译文是否有效只看原文 + 目标语言: 模型、提示词都变了, 同一原文仍命中旧译文, 不调模型; 原文变了才调模型."""
    cache = TranslationCache(tmp_path / "t.db")
    await LLMTranslator(_model("旧模型译文", "old"), cache, rate_limit=1000.0).translate("Hello world", T, F)
    new_model = _model("新模型译文", "new")
    new = LLMTranslator(new_model, cache, system_prompt="换了一份提示词.", rate_limit=1000.0)
    with translation_log() as events:
        assert await new.translate("Hello world", T, F) == "旧模型译文"
    assert [e.cache_hit for e in events] == [True]
    assert {r.translation for r in await cache.rows(F)} == {"旧模型译文"}  # 没有新行 (没调模型)
    with translation_log() as events:
        assert await new.translate("Hello brave new world", T, F) == "新模型译文"  # 原文变了才翻译
    assert [e.cache_hit for e in events] == [False]
    assert {r.translation for r in await cache.rows(F)} == {"旧模型译文", "新模型译文"}
    await cache.close()


@pytest.mark.asyncio
async def test_candidates_are_newest_first_and_skip_unqualified_rows(tmp_path: Path) -> None:
    cache = TranslationCache(tmp_path / "t.db")
    await cache.put("Hello", T, F, "sys-a", "你好", "m1")
    await cache.put("Hello", T, F, "sys-b", "您好", "m2")
    assert [c.translation for c in await cache.candidates("Hello", T, F)] == ["您好", "你好"]
    # 最新的一条不合格 (含替换字符) 时取下一条合格的
    await cache.put("Hello", T, F, "sys-c", "坏\ufffd译文", "m3")
    t = LLMTranslator(_model("不该被调用", "x"), cache, rate_limit=1000.0)
    assert await t.translate("Hello", T, F) == "您好"
    await cache.close()


@pytest.mark.asyncio
async def test_migration_survives_a_leftover_half_built_table(tmp_path: Path) -> None:
    """上次升级被打断留下 ``translations_v2_new`` (甚至带半截行): 这次不报错, 照常升级且行不丢."""
    path = tmp_path / "translations.db"
    _make_v1(path, rows=3)
    conn = sqlite3.connect(path)
    conn.execute("CREATE TABLE translations_v2_new (text_hash TEXT)")
    conn.execute("INSERT INTO translations_v2_new VALUES ('half')")
    conn.commit()
    conn.close()
    cache = TranslationCache(path)
    assert len(await cache.rows(MetadataField.PLOT)) == 3
    await cache.close()
    conn = sqlite3.connect(path)
    names = {r[0] for r in conn.execute("SELECT name FROM sqlite_master WHERE type='table'")}
    conn.close()
    assert "translations_v2_new" not in names and any(n.startswith("translations_v1_") for n in names)


@pytest.mark.asyncio
async def test_failed_migration_rolls_back_as_a_whole(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    """搬行之后、改名之前出错: 整个升级回滚, 库仍是原来的 v1, 下次能再升级."""
    path = tmp_path / "translations.db"
    _make_v1(path, rows=2)

    async def boom(conn: object) -> None:
        raise RuntimeError("killed midway")

    monkeypatch.setattr(TranslationCache, "_recover_old_v2_tables", classmethod(lambda cls, conn: boom(conn)))
    cache = TranslationCache(path)
    with pytest.raises(RuntimeError, match="killed midway"):
        await cache.rows(MetadataField.PLOT)
    conn = sqlite3.connect(path)
    cols = {r[1] for r in conn.execute("PRAGMA table_info(translations)")}
    names = {r[0] for r in conn.execute("SELECT name FROM sqlite_master WHERE type='table'")}
    conn.close()
    assert cols == {"text_hash", "target", "field", "prompt_hash", "translation"}
    assert names == {"translations"}  # 没有残留的 v2_new / 备份表
    monkeypatch.undo()
    again = TranslationCache(path)
    assert len(await again.rows(MetadataField.PLOT)) == 2
    await again.close()


@pytest.mark.asyncio
async def test_old_v2_tables_renamed_by_older_code_are_recovered(tmp_path: Path) -> None:
    """正式版旧代码把 v2 表当「列对不上」改名成 ``translations_old_*`` 再切回来: v2 行并回当前表, 不整库重译."""
    path = tmp_path / "translations.db"
    cache = TranslationCache(path)
    await cache.put("Hello", T, F, "sys", "你好", "model-a")
    await cache.close()
    conn = sqlite3.connect(path)
    conn.execute("ALTER TABLE translations RENAME TO translations_old_20260101T000000Z")
    conn.execute(
        "CREATE TABLE translations (text_hash TEXT NOT NULL, target TEXT NOT NULL, field TEXT NOT NULL,"
        " prompt_hash TEXT NOT NULL, translation TEXT NOT NULL, PRIMARY KEY (text_hash, target, field, prompt_hash))"
    )
    conn.execute("PRAGMA user_version = 0")
    conn.commit()
    conn.close()
    again = TranslationCache(path)
    assert _tr(await again.get("Hello", T, F, "sys", "model-a")) == "你好"
    await again.close()
    conn = sqlite3.connect(path)
    names = {r[0] for r in conn.execute("SELECT name FROM sqlite_master WHERE type='table'")}
    conn.close()
    assert not any(n.startswith("translations_old_") for n in names)
    assert any(n.startswith("translations_recovered_") for n in names)

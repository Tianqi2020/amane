"""TAG_TRANSLATE_LEFTOVER: 只翻译库里含假名且译名表没有条目的标签, 译名写表并改库, 不重刮."""

from __future__ import annotations

from pathlib import Path
from typing import TYPE_CHECKING

import pytest

from amane.config import HotSettings
from amane.db.models import FacetKind, Metadata, MetadataTag, Tag, TagTranslation, TaskType
from amane.enums import Language, MetadataField
from amane.handlers import TagTranslateLeftoverHandler, TagTranslateLeftoverPayload
from amane.handlers.models import TagTranslateLeftoverStatus as Status
from amane.utils.language import tag_needs_translation

if TYPE_CHECKING:
    from amane.db.repository import Repository

pytestmark = pytest.mark.asyncio


class FakeTranslator:
    def __init__(self, table: dict[str, str | None], *, fail: set[str] | None = None) -> None:
        self.table = table
        self.fail = fail or set()
        self.calls: list[str] = []

    async def translate(
        self, text: str, target: Language, field: MetadataField, *, use_cache: bool = True
    ) -> str | None:
        assert field is MetadataField.TAGS
        if not tag_needs_translation(text, target):
            return None
        self.calls.append(text)
        if text in self.fail:
            raise RuntimeError("llm down")
        return self.table.get(text)


def _hot(*, llm: bool = True) -> HotSettings:
    return HotSettings.model_validate(
        {
            "llm": {"enabled": llm, "api_key": "k", "translate_fields": ["tags"]},
            "scraping": {"field_language": {"tags": "zh_cn"}},
        }
    )


async def _seed(repo: Repository, spec: dict[str, int]) -> None:
    async with repo._write_session() as session:
        serial = 0
        for name, films in spec.items():
            tag = Tag(name=name)
            session.add(tag)
            await session.flush()
            assert tag.id is not None
            for _ in range(films):
                serial += 1
                meta = Metadata(number=f"L-{serial}", tags=[name], raw={})
                session.add(meta)
                await session.flush()
                assert meta.id is not None
                session.add(MetadataTag(metadata_id=meta.id, tag_id=tag.id, position=0))
        await session.commit()


async def _names(repo: Repository) -> dict[str, int]:
    return {e.name: e.count for e in await repo.list_facet_dedup_entities(FacetKind.TAG)}


async def _rows(repo: Repository) -> dict[str, TagTranslation]:
    rows, _ = await repo.list_tag_translations(search=None, offset=0, limit=100)
    return {r.source: r for r in rows}


@pytest.fixture
def backups(monkeypatch: pytest.MonkeyPatch, tmp_path: Path) -> list[Path]:
    calls: list[Path] = []

    def fake(db_path: Path, **kwargs: object) -> Path:
        calls.append(db_path)
        return tmp_path / "x.bak"

    monkeypatch.setattr("amane.handlers.tag_translate_leftover.backup_sqlite_database", fake)
    return calls


async def test_only_kana_tags_missing_from_the_table_are_translated(repo: Repository, backups: list[Path]) -> None:
    await _seed(
        repo, {"中出し": 2, "お姉さん": 1, "已有": 1, "不倫": 1, "Drama": 1, "手動": 1, "ＶＲ": 1, "ツンデレ": 1}
    )
    async with repo._write_session() as session:
        session.add(TagTranslation(source="手動", source_key="手動", translated="手", target_lang=Language.ZH_CN))
        session.add(
            TagTranslation(
                source="ツンデレ", source_key="ツンデレ", translated="傲娇", target_lang=Language.ZH_CN, manual=True
            )
        )
        await session.commit()
    fake = FakeTranslator({"中出し": "中出", "お姉さん": "姐姐"})
    handler = TagTranslateLeftoverHandler(repo, _hot(), fake, data_dir=Path("data"))

    done = await handler.handle(TagTranslateLeftoverPayload())

    assert done.success and done.result is not None
    result = done.result
    assert sorted(fake.calls) == ["お姉さん", "中出し"]  # 表里已有的 (含 manual)、纯汉字、拉丁、VR 都不问
    assert result.candidates == 2 and result.translated == 2 and result.failed == 0
    assert result.tags_changed == 2 and result.metadata_affected == 3 and result.nfo_sync_tasks >= 1
    names = await _names(repo)
    assert names["中出"] == 2 and names["姐姐"] == 1 and "中出し" not in names and "お姉さん" not in names
    assert names["ツンデレ"] == 1  # manual 条目对应的标签不动 (属于补救任务)
    rows = await _rows(repo)
    assert rows["中出し"].translated == "中出" and rows["中出し"].manual is False
    assert rows["ツンデレ"].translated == "傲娇" and rows["ツンデレ"].manual is True
    assert len(backups) == 1
    assert {i.source: (i.translated, i.films) for i in result.items} == {"中出し": ("中出", 2), "お姉さん": ("姐姐", 1)}
    assert len(await repo.list_tasks(task_types=[TaskType.NFO_FIELD_SYNC])) >= 1


async def test_translation_colliding_with_existing_tag_merges(repo: Repository, backups: list[Path]) -> None:
    await _seed(repo, {"お姉さん": 2, "姐姐": 3})
    handler = TagTranslateLeftoverHandler(repo, _hot(), FakeTranslator({"お姉さん": "姐姐"}), data_dir=Path("data"))

    done = await handler.handle(TagTranslateLeftoverPayload())

    assert done.success and done.result is not None
    assert done.result.merged == 1 and done.result.items[0].merged is True
    assert await _names(repo) == {"姐姐": 5}


async def test_failure_and_kana_translations_are_left_alone(repo: Repository, backups: list[Path]) -> None:
    await _seed(repo, {"ツンデレ": 1, "ロリ": 1, "ギャル": 1})
    fake = FakeTranslator({"ロリ": "ロリ系", "ギャル": None}, fail={"ツンデレ"})
    handler = TagTranslateLeftoverHandler(repo, _hot(), fake, data_dir=Path("data"))

    done = await handler.handle(TagTranslateLeftoverPayload())

    assert done.success and done.result is not None
    result = done.result
    assert result.failed == 2 and result.skipped == 1 and result.translated == 0 and result.tags_changed == 0
    by_source = {i.source: i for i in result.items}
    assert by_source["ロリ"].status is Status.SKIPPED and by_source["ロリ"].reason == "译名仍含假名"
    assert by_source["ツンデレ"].status is Status.FAILED and by_source["ギャル"].status is Status.FAILED
    assert set(await _names(repo)) == {"ツンデレ", "ロリ", "ギャル"}
    assert await _rows(repo) == {}  # 没有可用译名就不写表
    assert backups == []  # 没有要改的就不备份


async def test_dry_run_changes_nothing(repo: Repository, backups: list[Path]) -> None:
    await _seed(repo, {"お姉さん": 2, "姐姐": 1})
    handler = TagTranslateLeftoverHandler(repo, _hot(), FakeTranslator({"お姉さん": "姐姐"}), data_dir=Path("data"))

    done = await handler.handle(TagTranslateLeftoverPayload(dry_run=True))

    assert done.success and done.result is not None
    result = done.result
    assert result.dry_run and result.translated == 1 and result.merged == 1 and result.tags_changed == 0
    assert result.items[0].status is Status.PLANNED and result.items[0].new_name == "姐姐"
    assert await _names(repo) == {"お姉さん": 2, "姐姐": 1}
    assert await _rows(repo) == {}
    assert backups == [] and result.backup is None
    assert await repo.list_tasks(task_types=[TaskType.NFO_FIELD_SYNC]) == []


async def test_backup_failure_aborts_before_any_change(repo: Repository, monkeypatch: pytest.MonkeyPatch) -> None:
    def boom(*args: object, **kwargs: object) -> Path:
        raise OSError("disk full")

    monkeypatch.setattr("amane.handlers.tag_translate_leftover.backup_sqlite_database", boom)
    await _seed(repo, {"お姉さん": 1})
    handler = TagTranslateLeftoverHandler(repo, _hot(), FakeTranslator({"お姉さん": "姐姐"}), data_dir=Path("data"))

    done = await handler.handle(TagTranslateLeftoverPayload())

    assert not done.success and done.error is not None and "备份" in done.error
    assert set(await _names(repo)) == {"お姉さん"} and await _rows(repo) == {}


async def test_unavailable_translator_or_disabled_tag_translation_fails(repo: Repository) -> None:
    await _seed(repo, {"お姉さん": 1})
    no_translator = await TagTranslateLeftoverHandler(repo, _hot(), None, data_dir=Path("data")).handle(
        TagTranslateLeftoverPayload()
    )
    assert not no_translator.success and no_translator.error is not None and "翻译器不可用" in no_translator.error
    off = HotSettings.model_validate({"scraping": {"field_language": {"tags": "zh_cn"}}})
    disabled = await TagTranslateLeftoverHandler(repo, off, FakeTranslator({}), data_dir=Path("data")).handle(
        TagTranslateLeftoverPayload()
    )
    assert not disabled.success and disabled.error is not None and "未开启" in disabled.error
    assert set(await _names(repo)) == {"お姉さん"}

"""TAG_TRANSLATE_LEFTOVER: 只翻译库里含假名且译名表没有条目的标签, 译名写表并改库, 不重刮."""

from __future__ import annotations

from collections.abc import Sequence
from pathlib import Path
from typing import TYPE_CHECKING, Any

import pytest
from sqlmodel import select

from amane.config import HotSettings
from amane.db.models import FacetKind, FacetRule, FacetRuleAction, Metadata, MetadataTag, Tag, TagTranslation, TaskType
from amane.db.repos import tag_translations
from amane.enums import Language, MetadataField
from amane.handlers import TagTranslateLeftoverHandler, TagTranslateLeftoverPayload
from amane.handlers.models import TagTranslateLeftoverStatus as Status
from amane.handlers.tag_translate_leftover import REASON_PROMO, noise_reason  # (fork)
from amane.lineage.guard import lineage_write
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
        self, text: str, target: Language, field: MetadataField, *, use_cache: bool = True, glossary: Sequence[str] = ()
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
        repo, {"ナカダシ": 2, "おねえちゃん": 1, "已有": 1, "不倫": 1, "Drama": 1, "手動": 1, "ＶＲ": 1, "ツンツン": 1}
    )
    async with repo._write_session() as session:
        session.add(TagTranslation(source="手動", source_key="手動", translated="手", target_lang=Language.ZH_CN))
        session.add(
            TagTranslation(
                source="ツンツン", source_key="ツンツン", translated="傲傲娇", target_lang=Language.ZH_CN, manual=True
            )
        )
        await session.commit()
    fake = FakeTranslator({"ナカダシ": "中间出", "おねえちゃん": "大姐头"})
    handler = TagTranslateLeftoverHandler(repo, _hot(), fake, data_dir=Path("data"))

    done = await handler.handle(TagTranslateLeftoverPayload())

    assert done.success and done.result is not None
    result = done.result
    assert sorted(fake.calls) == ["おねえちゃん", "ナカダシ"]  # 表里已有的 (含 manual)、纯汉字、拉丁、VR 都不问
    assert result.candidates == 2 and result.translated == 2 and result.failed == 0
    assert result.tags_changed == 2 and result.metadata_affected == 3 and result.nfo_sync_tasks >= 1
    names = await _names(repo)
    assert names["中间出"] == 2 and names["大姐头"] == 1 and "ナカダシ" not in names and "おねえちゃん" not in names
    assert names["ツンツン"] == 1  # manual 条目对应的标签不动 (属于补救任务)
    rows = await _rows(repo)
    assert rows["ナカダシ"].translated == "中间出" and rows["ナカダシ"].manual is False
    assert rows["ツンツン"].translated == "傲傲娇" and rows["ツンツン"].manual is True
    assert len(backups) == 1
    assert {i.source: (i.translated, i.films) for i in result.items} == {
        "ナカダシ": ("中间出", 2),
        "おねえちゃん": ("大姐头", 1),
    }
    assert len(await repo.list_tasks(task_types=[TaskType.NFO_FIELD_SYNC])) >= 1


async def test_translation_colliding_with_existing_tag_merges(repo: Repository, backups: list[Path]) -> None:
    await _seed(repo, {"おねえちゃん": 2, "大姐头": 3})
    handler = TagTranslateLeftoverHandler(
        repo, _hot(), FakeTranslator({"おねえちゃん": "大姐头"}), data_dir=Path("data")
    )

    done = await handler.handle(TagTranslateLeftoverPayload())

    assert done.success and done.result is not None
    assert done.result.merged == 1 and done.result.items[0].merged is True
    assert await _names(repo) == {"大姐头": 5}


async def test_failure_and_kana_translations_are_left_alone(repo: Repository, backups: list[Path]) -> None:
    await _seed(repo, {"ツンツン": 1, "ロリ": 1, "ガルル": 1})
    fake = FakeTranslator({"ロリ": "ミニ子", "ガルル": None}, fail={"ツンツン"})
    handler = TagTranslateLeftoverHandler(repo, _hot(), fake, data_dir=Path("data"))

    done = await handler.handle(TagTranslateLeftoverPayload())

    assert done.success and done.result is not None
    result = done.result
    assert result.failed == 3 and result.skipped == 0 and result.translated == 0 and result.tags_changed == 0
    by_source = {i.source: i for i in result.items}
    assert by_source["ロリ"].status is Status.FAILED  # 重问后译名仍含假名: 按没译好算失败
    assert by_source["ツンツン"].status is Status.FAILED and by_source["ガルル"].status is Status.FAILED
    assert set(await _names(repo)) == {"ツンツン", "ロリ", "ガルル"}
    assert await _rows(repo) == {}  # 没有可用译名就不写表
    assert backups == []  # 没有要改的就不备份


async def test_dry_run_changes_nothing(repo: Repository, backups: list[Path]) -> None:
    await _seed(repo, {"おねえちゃん": 2, "大姐头": 1})
    handler = TagTranslateLeftoverHandler(
        repo, _hot(), FakeTranslator({"おねえちゃん": "大姐头"}), data_dir=Path("data")
    )

    done = await handler.handle(TagTranslateLeftoverPayload(dry_run=True))

    assert done.success and done.result is not None
    result = done.result
    assert result.dry_run and result.translated == 1 and result.merged == 1 and result.tags_changed == 0
    assert result.items[0].status is Status.PLANNED and result.items[0].new_name == "大姐头"
    assert await _names(repo) == {"おねえちゃん": 2, "大姐头": 1}
    assert await _rows(repo) == {}
    assert backups == [] and result.backup is None
    assert await repo.list_tasks(task_types=[TaskType.NFO_FIELD_SYNC]) == []


async def test_backup_failure_aborts_before_any_change(repo: Repository, monkeypatch: pytest.MonkeyPatch) -> None:
    def boom(*args: object, **kwargs: object) -> Path:
        raise OSError("disk full")

    monkeypatch.setattr("amane.handlers.tag_translate_leftover.backup_sqlite_database", boom)
    await _seed(repo, {"おねえちゃん": 1})
    handler = TagTranslateLeftoverHandler(
        repo, _hot(), FakeTranslator({"おねえちゃん": "大姐头"}), data_dir=Path("data")
    )

    done = await handler.handle(TagTranslateLeftoverPayload())

    assert not done.success and done.error is not None and "备份" in done.error
    assert set(await _names(repo)) == {"おねえちゃん"} and await _rows(repo) == {}


async def test_unavailable_translator_or_disabled_tag_translation_fails(repo: Repository) -> None:
    await _seed(repo, {"おねえちゃん": 1})
    no_translator = await TagTranslateLeftoverHandler(repo, _hot(), None, data_dir=Path("data")).handle(
        TagTranslateLeftoverPayload()
    )
    assert not no_translator.success and no_translator.error is not None and "翻译器不可用" in no_translator.error
    off = HotSettings.model_validate(
        {"llm": {"translate_fields": ["plot"]}, "scraping": {"field_language": {"tags": "zh_cn"}}}
    )
    disabled = await TagTranslateLeftoverHandler(repo, off, FakeTranslator({}), data_dir=Path("data")).handle(
        TagTranslateLeftoverPayload()
    )
    assert not disabled.success and disabled.error is not None and "未开启" in disabled.error
    assert set(await _names(repo)) == {"おねえちゃん"}


async def _run(repo: Repository, fake: FakeTranslator, hot: HotSettings | None = None, *, dry_run: bool = False):  # type: ignore[no-untyped-def]
    handler = TagTranslateLeftoverHandler(repo, hot or _hot(), fake, data_dir=Path("data"))
    done = await handler.handle(TagTranslateLeftoverPayload(dry_run=dry_run))
    assert done.success and done.result is not None, done.error
    return done.result


async def test_two_sources_with_the_same_translation_end_up_as_one_tag(repo: Repository, backups: list[Path]) -> None:
    await _seed(repo, {"おねえちゃん": 2, "おねえさん": 1})
    result = await _run(repo, FakeTranslator({"おねえちゃん": "大姐头", "おねえさん": "大姐头"}))
    assert await _names(repo) == {"大姐头": 3}
    assert result.tags_changed == 2 and result.merged == 1


async def test_new_name_blocked_by_alias_or_block_rule_is_skipped(repo: Repository, backups: list[Path]) -> None:
    await _seed(repo, {"おねえちゃん": 1, "ツンツン": 1, "ロリ": 1})
    async with repo._write_session() as session:
        session.add(
            FacetRule(kind=FacetKind.TAG, source_name="大姐头", action=FacetRuleAction.ALIAS, target_name="大姐")
        )
        session.add(FacetRule(kind=FacetKind.TAG, source_name="傲傲娇", action=FacetRuleAction.BLOCK, target_name=None))
        await session.commit()
    result = await _run(repo, FakeTranslator({"おねえちゃん": "大姐头", "ツンツン": "傲傲娇", "ロリ": "小萝卜"}))
    by_source = {i.source: i for i in result.items}
    assert by_source["おねえちゃん"].status is Status.SKIPPED and "别名规则" in (by_source["おねえちゃん"].reason or "")
    assert by_source["ツンツン"].status is Status.SKIPPED and "屏蔽" in (by_source["ツンツン"].reason or "")
    assert set(await _names(repo)) == {"おねえちゃん", "ツンツン", "小萝卜"}


async def test_move_error_is_recorded_and_others_continue(
    repo: Repository, backups: list[Path], monkeypatch: pytest.MonkeyPatch
) -> None:
    await _seed(repo, {"おねえちゃん": 2, "ツンツン": 1})
    real = repo.move_library_tag

    async def flaky(old: str, new: str, **kwargs: Any):  # type: ignore[no-untyped-def]
        if old == "おねえちゃん":
            raise RuntimeError("db locked")
        return await real(old, new, **kwargs)

    monkeypatch.setattr(repo, "move_library_tag", flaky)
    result = await _run(repo, FakeTranslator({"おねえちゃん": "大姐头", "ツンツン": "傲傲娇"}))
    by_source = {i.source: i for i in result.items}
    assert by_source["おねえちゃん"].status is Status.FAILED and "db locked" in (by_source["おねえちゃん"].reason or "")
    assert by_source["ツンツン"].status is Status.CHANGED
    assert result.failed == 1 and set(await _names(repo)) == {"おねえちゃん", "傲傲娇"}
    assert "おねえちゃん" not in await _rows(repo)  # 改名没成功就不写表


async def test_table_write_error_rolls_back_the_rename(
    repo: Repository, backups: list[Path], monkeypatch: pytest.MonkeyPatch
) -> None:
    await _seed(repo, {"おねえちゃん": 2})

    async def boom(*args: object, **kwargs: object):  # type: ignore[no-untyped-def]
        raise RuntimeError("table locked")

    monkeypatch.setattr("amane.db.repos.tag_translations._add_translation", boom)
    result = await _run(repo, FakeTranslator({"おねえちゃん": "大姐头"}))
    assert result.items[0].status is Status.FAILED and "table locked" in (result.items[0].reason or "")
    assert result.nfo_sync_tasks == 0 and await _names(repo) == {"おねえちゃん": 2}  # 改库与写表同一事务, 重跑仍是候选


async def test_nfo_sync_off_submits_nothing_and_says_so(repo: Repository, backups: list[Path]) -> None:
    await _seed(repo, {"おねえちゃん": 2})
    hot = HotSettings.model_validate(
        {
            "llm": {"enabled": True, "api_key": "k", "translate_fields": ["tags"]},
            "scraping": {"field_language": {"tags": "zh_cn"}},
            "facet_dedup": {"sync_nfo": False},
        }
    )
    result = await _run(repo, FakeTranslator({"おねえちゃん": "大姐头"}), hot)
    assert result.nfo_sync_disabled and result.nfo_sync_tasks == 0 and result.tags_changed == 1
    assert await repo.list_tasks(task_types=[TaskType.NFO_FIELD_SYNC]) == []


async def test_traditional_translation_is_converted_to_target_glyphs(repo: Repository, backups: list[Path]) -> None:
    await _seed(repo, {"おねえちゃん": 1})
    await _run(repo, FakeTranslator({"おねえちゃん": "學園姐姐"}))
    assert await _names(repo) == {"学园姐姐": 1}
    assert (await _rows(repo))["おねえちゃん"].translated == "學園姐姐"  # 译名表存翻译器给的原样


async def test_film_with_kana_and_existing_chinese_tag_has_no_duplicate(repo: Repository, backups: list[Path]) -> None:
    await _seed(repo, {"おねえちゃん": 1, "大姐头": 1})
    async with repo._write_session() as session:
        kana = (await session.exec(select(Tag).where(Tag.name == "おねえちゃん"))).one()
        zh = (await session.exec(select(Tag).where(Tag.name == "大姐头"))).one()
        film = (await session.exec(select(MetadataTag).where(MetadataTag.tag_id == kana.id))).one()
        assert zh.id is not None
        session.add(MetadataTag(metadata_id=film.metadata_id, tag_id=zh.id, position=1))
        meta = await session.get(Metadata, film.metadata_id)
        assert meta is not None
        meta.tags = ["おねえちゃん", "大姐头"]
        session.add(meta)
        async with lineage_write("test"):
            await session.commit()
        film_id = film.metadata_id
    await _run(repo, FakeTranslator({"おねえちゃん": "大姐头"}))
    assert await _names(repo) == {"大姐头": 2}
    async with repo._session() as session:
        assert (await session.get(Metadata, film_id)).tags == ["大姐头"]  # type: ignore[union-attr]


async def test_promo_attribute_and_filmless_tags_are_not_translated(repo: Repository, backups: list[Path]) -> None:
    promo = ["MGSだけのおまけ映像", "★ハーモニー☆", "ハーモニー・4P", "キャンペーン対象"]
    await _seed(
        repo,
        {
            **dict.fromkeys(promo, 1),
            "50％OFFセール第7弾": 1,
            "ブルーレイ": 1,
            "フルハイビジョン": 1,
            "おねえちゃん": 1,
            "無影片": 0,
        },
    )
    fake = FakeTranslator({"おねえちゃん": "大姐头"})
    result = await _run(repo, fake)
    assert fake.calls == ["おねえちゃん"]
    reasons = {i.source: i.reason for i in result.items if i.status is Status.SKIPPED}
    assert {reasons[p] for p in promo} == {"疑似促销或拼接"}
    assert reasons["ブルーレイ"] == "属性类" and reasons["フルハイビジョン"] == "属性类"
    assert "無影片" not in reasons and result.candidates == 8
    assert "50％OFFセール第7弾" not in await _names(repo)  # 属性类按类别表丢弃, 不翻译


async def test_generated_tags_from_q49_are_not_translated(repo: Repository, backups: list[Path]) -> None:
    """旧 NFO 导入留下的生成型标签 (「名: 值」伪标签, 拼坏的, 按设置写法的文件属性) 由 NFO_TAG_REPAIR 丢弃, 不送翻译."""
    generated = ["片商: ソフト", "ハーモニー·4P", "分辨率:フルHD"]
    await _seed(repo, {**dict.fromkeys(generated, 1), "おねえちゃん": 1})
    fake = FakeTranslator({"おねえちゃん": "大姐头"})

    result = await _run(repo, fake)

    assert fake.calls == ["おねえちゃん"]
    reasons = {i.source: i.reason for i in result.items if i.status is Status.SKIPPED}
    assert all(name in reasons for name in generated)
    assert (await _names(repo))["片商: ソフト"] == 1


async def test_same_key_spellings_move_together_and_follow_the_existing_spelling(
    repo: Repository, backups: list[Path]
) -> None:
    await _seed(repo, {"ﾂﾝﾂﾝ": 1, "ツンツン": 2, "Ａ片": 1, "ゲーム": 1})
    result = await _run(repo, FakeTranslator({"ツンツン": "傲傲娇", "ﾂﾝﾂﾝ": "傲傲娇", "ゲーム": "A片"}))
    names = await _names(repo)
    assert names == {"傲傲娇": 3, "Ａ片": 2}  # 同键不同写法一起改; 新名并入库里已有的写法
    assert result.candidates == 2 and result.merged == 1


async def test_manual_table_rows_are_not_rewritten_by_following(repo: Repository) -> None:
    async with repo._write_session() as session:
        session.add(
            TagTranslation(source="姉", source_key="姉", translated="旧名", target_lang=Language.ZH_CN, manual=True)
        )
        session.add(TagTranslation(source="姐", source_key="姐", translated="旧名", target_lang=Language.ZH_CN))
        await session.commit()
    await repo.follow_tag_translation_rename("旧名", "新名", mark_manual=False, skip_manual=True)
    rows = await _rows(repo)
    assert rows["姉"].translated == "旧名" and rows["姉"].manual is True
    assert rows["姐"].translated == "新名" and rows["姐"].manual is False


async def test_defined_translation_name_is_not_a_leftover_to_rename(repo: Repository, backups: list[Path]) -> None:
    """表里某行的译名本身含假名 (手动设的定名): 它对应的库内标签属于补救任务, 这里记跳过."""
    await _seed(repo, {"おねえちゃん": 1})
    async with repo._write_session() as session:
        session.add(
            TagTranslation(
                source="姉", source_key="姉", translated="おねえちゃん", target_lang=Language.ZH_CN, manual=True
            )
        )
        await session.commit()
    result = await _run(repo, FakeTranslator({}))
    assert result.items[0].status is Status.SKIPPED and (await _rows(repo))["姉"].manual is True
    assert await _names(repo) == {"おねえちゃん": 1}


async def test_table_row_written_concurrently_with_another_translation_wins(
    repo: Repository, backups: list[Path], monkeypatch: pytest.MonkeyPatch
) -> None:
    await _seed(repo, {"おねえちゃん": 2})
    real = tag_translations._add_translation

    async def other(session: Any, source: str, translated: str, target: Language) -> TagTranslation:
        await real(session, source, "大姐", target)
        return await real(session, source, translated, target)

    monkeypatch.setattr(tag_translations, "_add_translation", other)
    result = await _run(repo, FakeTranslator({"おねえちゃん": "大姐头"}))
    assert await _names(repo) == {"大姐": 2}
    assert result.items[0].new_name == "大姐" and "已改到它" in (result.items[0].reason or "")


async def test_genre_table_decides_before_translation_and_never_syncs_nfo(
    repo: Repository, backups: list[Path]
) -> None:
    from amane.enums import GenreMappingAction, GenreMappingOrigin

    await repo.set_genre_mapping("ひみつ写法", GenreMappingAction.REVIEW, GenreMappingOrigin.LLM, reason="拿不准")
    await _seed(repo, {"チアガール": 2, "ハイビジョン": 1, "ひみつ写法": 1, "おねえちゃん": 1})
    fake = FakeTranslator({"チアガール": "啦啦队", "ハイビジョン": "高清", "おねえちゃん": "大姐头"})

    result = await _run(repo, fake)

    assert fake.calls == ["おねえちゃん"]  # 已映射 / 属性 / 待审的都不送翻译
    names = await _names(repo)
    assert "拉拉队" in names and "啦啦队" not in names  # 规范名, 不是翻译器的「啦啦队」
    assert "ハイビジョン" not in names and "高清" not in names
    assert names["ひみつ写法"] == 1 and names["大姐头"] == 1
    items = {i.source: i for i in result.items}
    assert items["ひみつ写法"].status is Status.SKIPPED and "待审" in (items["ひみつ写法"].reason or "")
    assert items["チアガール"].new_name == "拉拉队" and items["ハイビジョン"].status is Status.CHANGED
    rows = await _rows(repo)
    assert "チアガール" not in rows and "ハイビジョン" not in rows  # 规范名改动不写译名表
    # 只有真翻译的 (おねえちゃん) 会建 NFO 同步; 类别表收敛的改名不建.
    assert result.nfo_sync_tasks <= 1
    for task in await repo.list_tasks(task_types=[TaskType.NFO_FIELD_SYNC]):
        assert "拉拉队" not in str(task.payload) and "チアガール" not in str(task.payload)


def test_thanksgiving_sale_categories_are_noise() -> None:
    """(fork) 「○○感謝祭」是促销, 不送翻译; 单独的「感謝祭」「ファン感謝祭」与「ファン感謝・訪問」是类型."""
    for name in ("ネクストグループ感謝祭", "GW大感謝祭", "年末 感謝祭", "FANZA感謝祭"):
        assert noise_reason(name) == REASON_PROMO
    for name in ("感謝祭", " 感謝祭 ", "\u3000感謝祭", "ファン感謝祭", "ファン感謝・訪問"):
        assert noise_reason(name) is None

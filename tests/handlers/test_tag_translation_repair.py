"""TAG_TRANSLATION_REPAIR: 清译名表里不该有的自动译名, 标签改到目标字形, 同键合并, 重复执行不再改动."""

from __future__ import annotations

from typing import TYPE_CHECKING

import pytest
from sqlalchemy import text

from amane.config import HotSettings
from amane.db.models import FacetKind, FacetRule, FacetRuleAction, Metadata, MetadataTag, Tag, TagTranslation, TaskType
from amane.enums import Language
from amane.handlers import NfoFieldSyncPayload, TagTranslationRepairHandler, TagTranslationRepairPayload
from amane.utils.glyphs import to_target_glyphs

if TYPE_CHECKING:
    from amane.db.repository import Repository

pytestmark = pytest.mark.asyncio

# 日文写法 → 目标字形 (简体中文)
SAME_KEY = [
    ("不倫", "不伦"),
    ("時間停止", "时间停止"),
    ("学園", "学园"),
    ("痴漢", "痴汉"),
    ("奴隷", "奴隶"),
    ("調教", "调教"),
    ("妊婦", "妊妇"),
    ("総集編", "总集编"),
    ("顔射", "颜射"),
]
SHINJITAI = [
    ("単体作品", "单体作品"),
    ("実話", "实话"),
    ("売春", "卖春"),
    ("変態", "变态"),
    ("乗馬", "乘马"),
    ("薬物", "药物"),
    ("図書館", "图书馆"),
    ("応援", "应援"),
    ("歩行", "步行"),
]
WRONG_ROWS = [
    ("浮気", "婚外情"),
    ("寝取", "戴绿帽"),
    ("逆転", "反转"),
    ("拘束", "束缚"),
    ("露出", "暴露"),
    ("盗撮", "偷拍"),
    ("潜入", "渗透"),
    ("媚薬", "春药"),
    ("監禁", "囚禁"),
]


def _zh_hot() -> HotSettings:
    return HotSettings.model_validate(
        {
            "llm": {"enabled": True, "api_key": "k", "translate_fields": ["tags"]},
            "scraping": {"field_language": {"tags": "zh_cn"}},
        }
    )


async def _seed_tags(repo: Repository, spec: dict[str, int]) -> None:
    async with repo._write_session() as session:
        serial = 0
        for name, films in spec.items():
            tag = Tag(name=name)
            session.add(tag)
            await session.flush()
            assert tag.id is not None
            for _ in range(films):
                serial += 1
                meta = Metadata(number=f"R-{serial}", tags=[name])
                session.add(meta)
                await session.flush()
                assert meta.id is not None
                session.add(MetadataTag(metadata_id=meta.id, tag_id=tag.id, position=0))
        await session.commit()


async def _scalar(repo: Repository, sql: str) -> int:
    async with repo._session() as session:
        return int((await session.exec(text(sql))).scalar_one())  # type: ignore[call-overload]


async def _tag_names(repo: Repository) -> list[str]:
    return [i.name for i in await repo.list_facet_dedup_entities(FacetKind.TAG)]


async def test_repair_clears_the_ledger_checks_and_is_idempotent(repo: Repository) -> None:
    tags: dict[str, int] = {}
    for jp, zh in [*SAME_KEY[:9], *SHINJITAI]:
        tags[jp] = 3
        tags[zh] = 1
    for _, wrong in WRONG_ROWS:
        tags[wrong] = 2
    tags["中出し"] = 1
    tags["ＶＲ"] = 1
    await _seed_tags(repo, tags)
    async with repo._write_session() as session:
        for jp, zh in [*SAME_KEY, *SHINJITAI]:
            session.add(TagTranslation(source=jp, source_key=jp, translated=zh, target_lang=Language.ZH_CN))
        for source, wrong in WRONG_ROWS:
            session.add(TagTranslation(source=source, source_key=source, translated=wrong, target_lang=Language.ZH_CN))
        session.add(TagTranslation(source="中出し", source_key="中出し", translated="内射", target_lang=Language.ZH_CN))
        session.add(TagTranslation(source="Drama", source_key="drama", translated="剧情", target_lang=Language.ZH_CN))
        session.add(
            TagTranslation(source="手动", source_key="手动", translated="自定", target_lang=Language.ZH_CN, manual=True)
        )
        session.add(FacetRule(kind=FacetKind.TAG, source_name="不伦", action=FacetRuleAction.ALIAS, target_name="不倫"))
        session.add(FacetRule(kind=FacetKind.TAG, source_name="甲", action=FacetRuleAction.ALIAS, target_name="乙"))
        await session.commit()
    # 前置: 台账判据都不为 0.
    assert await _scalar(
        repo,
        "select count(*) from (select match_key from tags group by match_key having count(*) > 1)",
    )
    handler = TagTranslationRepairHandler(repo, _zh_hot())

    first = await handler.handle(TagTranslationRepairPayload())

    assert first.success and first.result is not None
    result = first.result
    assert result.translations_deleted == len(SAME_KEY) + len(SHINJITAI) + len(WRONG_ROWS)
    assert result.alias_rules_deleted == 1
    assert result.tags_changed > 0 and result.metadata_affected > 0 and result.nfo_sync_tasks >= 1
    assert result.ambiguous_skipped == 0
    names = await _tag_names(repo)
    for jp, zh in [*SAME_KEY, *SHINJITAI]:
        assert zh in names and jp not in names
    for source, wrong in WRONG_ROWS:
        assert wrong not in names and to_target_glyphs(source, Language.ZH_CN) in names
    assert "内射" in names and "中出し" not in names and "ＶＲ" in names
    # 台账判据: C23 同键组为 0, C24 自动译名里原文无假名无字母且被改写的为 0.
    assert (
        await _scalar(repo, "select count(*) from (select match_key from tags group by match_key having count(*) > 1)")
        == 0
    )
    assert (
        await _scalar(
            repo,
            "select count(*) from tag_translations where manual = 0 and source != translated "
            "and source not glob '*[ぁ-ヿ]*' and source not glob '*[A-Za-z]*'",
        )
        == 0
    )
    rules = await repo.list_facet_rules(FacetKind.TAG)
    assert not any(r.source_name == "不伦" and r.target_name == "不倫" for r in rules)
    assert any(r.source_name == "甲" for r in rules)
    # 影片上的标签跟着改.
    films, _ = await repo.list_metadata(limit=500)
    assert all(t in names for f in films for t in f.tags)
    syncs = [
        NfoFieldSyncPayload.model_validate(t.payload)
        for t in await repo.list_tasks(task_types=[TaskType.NFO_FIELD_SYNC])
    ]
    assert len(syncs) == result.nfo_sync_tasks

    second = await handler.handle(TagTranslationRepairPayload())

    assert second.result is not None
    assert (
        second.result.translations_deleted,
        second.result.alias_rules_deleted,
        second.result.tags_changed,
        second.result.metadata_affected,
        second.result.nfo_sync_tasks,
    ) == (0, 0, 0, 0, 0)
    assert await _tag_names(repo) == names


async def test_repair_refuses_when_tag_translation_is_off_or_not_chinese(repo: Repository) -> None:
    for hot in (
        HotSettings(),
        HotSettings.model_validate(
            {
                "llm": {"enabled": True, "api_key": "k", "translate_fields": ["tags"]},
                "scraping": {"field_language": {"tags": "jp"}},
            }
        ),
    ):
        result = await TagTranslationRepairHandler(repo, hot).handle(TagTranslationRepairPayload())
        assert result.success is False and result.error


async def test_repair_keeps_a_wrong_name_that_is_still_a_valid_translation(repo: Repository) -> None:
    """被删行的译名同时是别的 (含假名的) 原文的译名: 库里的标签不改回."""
    await _seed_tags(repo, {"业余": 2})
    async with repo._write_session() as session:
        session.add(TagTranslation(source="素人", source_key="素人", translated="业余", target_lang=Language.ZH_CN))
        session.add(TagTranslation(source="アマ", source_key="アマ", translated="业余", target_lang=Language.ZH_CN))
        await session.commit()

    result = await TagTranslationRepairHandler(repo, _zh_hot()).handle(TagTranslationRepairPayload())

    assert result.result is not None and result.result.translations_deleted == 1
    assert await _tag_names(repo) == ["业余"]


async def test_repair_reports_ambiguous_reverts_and_skips_them(repo: Repository) -> None:
    await _seed_tags(repo, {"同名": 2})
    async with repo._write_session() as session:
        session.add(TagTranslation(source="甲", source_key="甲", translated="同名", target_lang=Language.ZH_CN))
        session.add(TagTranslation(source="乙", source_key="乙", translated="同名", target_lang=Language.ZH_CN))
        await session.commit()

    result = await TagTranslationRepairHandler(repo, _zh_hot()).handle(TagTranslationRepairPayload())

    assert result.result is not None and result.result.ambiguous_skipped == 1
    assert await _tag_names(repo) == ["同名"]

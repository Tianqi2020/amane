"""TAG_TRANSLATION_REPAIR: 清译名表里不该有的自动译名, 标签改到目标字形, 同键合并, 重复执行不再改动."""

from __future__ import annotations

import sqlite3
from contextlib import closing
from pathlib import Path
from typing import TYPE_CHECKING, Any

import pytest
from sqlalchemy import text

from amane.config import HotSettings
from amane.db.models import (
    FacetKind,
    FacetRule,
    FacetRuleAction,
    FacetRuleOrigin,
    Metadata,
    MetadataTag,
    Tag,
    TagTranslation,
    TaskType,
)
from amane.db.sqlite_migrate import BackupSpaceError
from amane.enums import Language
from amane.handlers import NfoFieldSyncPayload, TagTranslationRepairHandler, TagTranslationRepairPayload
from amane.undo.capture import Recorder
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


async def _seed_tags(repo: Repository, spec: dict[str, int], raw: dict[str, list[str]] | None = None) -> None:
    """``spec`` 是标签 → 影片数; ``raw`` 是标签 → 这些影片的站点原始标签 (缺省没有刮削原文)."""
    async with repo._write_session() as session:
        serial = 0
        for name, films in spec.items():
            tag = Tag(name=name)
            session.add(tag)
            await session.flush()
            assert tag.id is not None
            for _ in range(films):
                serial += 1
                meta = Metadata(
                    number=f"R-{serial}",
                    tags=[name],
                    raw={"site": {"tags": raw[name]}} if raw and name in raw else {},
                )
                session.add(meta)
                await session.flush()
                assert meta.id is not None
                session.add(MetadataTag(metadata_id=meta.id, tag_id=tag.id, position=0))
        await session.commit()


def _auto_rule(source: str, target: str) -> FacetRule:
    """程序生成的标签别名规则 (不是用户手建的)."""
    return FacetRule(
        kind=FacetKind.TAG,
        source_name=source,
        action=FacetRuleAction.ALIAS,
        target_name=target,
        origin=FacetRuleOrigin.R18DEV,
    )


async def _scalar(repo: Repository, sql: str) -> int:
    async with repo._session() as session:
        return int((await session.exec(text(sql))).scalar_one())  # type: ignore[call-overload]


async def _tag_names(repo: Repository) -> list[str]:
    return [i.name for i in await repo.list_facet_dedup_entities(FacetKind.TAG)]


async def test_repair_clears_the_ledger_checks_and_is_idempotent(repo: Repository, tmp_path: Path) -> None:
    tags: dict[str, int] = {}
    for jp, zh in [*SAME_KEY[:9], *SHINJITAI]:
        tags[jp] = 3
        tags[zh] = 1
    for _, wrong in WRONG_ROWS:
        tags[wrong] = 2
    tags["中出し"] = 1
    tags["ＶＲ"] = 1
    await _seed_tags(repo, tags, {wrong: [source] for source, wrong in WRONG_ROWS})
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
        session.add(_auto_rule("不伦", "不倫"))
        session.add(FacetRule(kind=FacetKind.TAG, source_name="甲", action=FacetRuleAction.ALIAS, target_name="乙"))
        await session.commit()
    # 前置: 台账判据都不为 0.
    assert await _scalar(
        repo,
        "select count(*) from (select match_key from tags group by match_key having count(*) > 1)",
    )
    handler = TagTranslationRepairHandler(repo, _zh_hot(), data_dir=tmp_path)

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
    await _seed_tags(repo, {"同名": 2}, {"同名": ["甲", "乙"]})
    async with repo._write_session() as session:
        session.add(TagTranslation(source="甲", source_key="甲", translated="同名", target_lang=Language.ZH_CN))
        session.add(TagTranslation(source="乙", source_key="乙", translated="同名", target_lang=Language.ZH_CN))
        await session.commit()

    result = await TagTranslationRepairHandler(repo, _zh_hot()).handle(TagTranslationRepairPayload())

    assert result.result is not None and result.result.ambiguous_skipped == 2
    assert await _tag_names(repo) == ["同名"]


async def _add_rows(repo: Repository, rows: list[tuple[str, str]], *, lang: Language = Language.ZH_CN) -> None:
    async with repo._write_session() as session:
        for source, translated in rows:
            session.add(TagTranslation(source=source, source_key=source, translated=translated, target_lang=lang))
        await session.commit()


async def _film_tags(repo: Repository) -> dict[str, list[str]]:
    films, _ = await repo.list_metadata(limit=500)
    return {f.number: f.tags for f in films}


async def test_repair_reverts_per_film_and_leaves_genuine_tags_alone(repo: Repository) -> None:
    """表里 (爆乳 → 巨乳) 是误译: 只有原文是「爆乳」的片改回, 原文就是「巨乳」的片不动, 也不写别名规则."""
    async with repo._write_session() as session:
        for number, tags, raw in [
            *[(f"G-{i}", ["巨乳"], {"s": {"tags": ["巨乳"]}}) for i in range(5)],
            *[(f"W-{i}", ["巨乳"], {"s": {"tags": ["爆乳"]}}) for i in range(2)],
            ("N-0", ["巨乳"], {}),
        ]:
            session.add(Metadata(number=number, tags=tags, raw=raw))
        await session.commit()
    await repo.upsert_metadata("G-0", tags=["巨乳"])  # 建立标签实体与关联行
    for number in [f"G-{i}" for i in range(1, 5)] + ["W-0", "W-1", "N-0"]:
        await repo.upsert_metadata(number, tags=["巨乳"])
    await _add_rows(repo, [("爆乳", "巨乳")])

    result = await TagTranslationRepairHandler(repo, _zh_hot()).handle(TagTranslationRepairPayload())

    assert result.result is not None and result.result.films_reverted == 2
    assert result.result.unverifiable_skipped == 1
    tags = await _film_tags(repo)
    assert [tags[f"G-{i}"] for i in range(5)] == [["巨乳"]] * 5
    assert tags["W-0"] == tags["W-1"] == ["爆乳"] and tags["N-0"] == ["巨乳"]
    assert not [r for r in await repo.list_facet_rules(FacetKind.TAG) if r.source_name == "巨乳"]
    assert result.result.translations_deleted == 1


async def test_repair_judges_by_online_originals_only(repo: Repository) -> None:
    """旧 NFO 里的写法不算原文: 不能凭它认成正当标签, 也不能凭它改回 (Q571)."""
    async with repo._write_session() as session:
        for number, raw in [
            ("A-0", {"s": {"tags": ["爆乳"]}, "local_nfo": {"tags": ["巨乳"]}}),  # 在线原文说是误译: 改回
            ("B-0", {"local_nfo": {"tags": ["爆乳"]}}),  # 只有旧 NFO: 核不了, 不动
        ]:
            session.add(Metadata(number=number, tags=["巨乳"], raw=raw))
        await session.commit()
    for number in ("A-0", "B-0"):
        await repo.upsert_metadata(number, tags=["巨乳"])
    await _add_rows(repo, [("爆乳", "巨乳")])

    result = await TagTranslationRepairHandler(repo, _zh_hot()).handle(TagTranslationRepairPayload())

    assert result.result is not None
    assert (result.result.films_reverted, result.result.unverifiable_skipped) == (1, 1)
    tags = await _film_tags(repo)
    assert (tags["A-0"], tags["B-0"]) == (["爆乳"], ["巨乳"])


async def test_repair_skips_a_wrong_name_that_is_another_deleted_rows_source(repo: Repository) -> None:
    """译名同时是另一被删行的原文: 无法分辨哪些片被误译, 整条跳过并计数."""
    await _seed_tags(repo, {"拘束": 2}, {"拘束": ["緊縛"]})
    await _add_rows(repo, [("緊縛", "拘束"), ("拘束", "束缚")])

    result = await TagTranslationRepairHandler(repo, _zh_hot()).handle(TagTranslationRepairPayload())

    assert result.result is not None and result.result.ambiguous_skipped == 1
    assert await _tag_names(repo) == ["拘束"]


async def test_repair_survives_a_stale_alias_rule_and_clears_c23(repo: Repository, tmp_path: Path) -> None:
    """残留「时间停止 → 時間停止」规则: 不让改名被改回, 不因唯一约束崩, 同键组清零."""
    await _seed_tags(repo, {"時間停止": 3, "时间停止": 1})
    async with repo._write_session() as session:
        session.add(_auto_rule("时间停止", "時間停止"))
        await session.commit()

    result = await TagTranslationRepairHandler(repo, _zh_hot(), data_dir=tmp_path).handle(TagTranslationRepairPayload())

    assert result.success and result.result is not None and result.result.alias_rules_deleted == 1
    assert await _tag_names(repo) == ["时间停止"]
    assert (
        await _scalar(repo, "select count(*) from (select match_key from tags group by match_key having count(*) > 1)")
        == 0
    )


async def test_repair_skips_a_move_whose_new_name_is_aliased_away(repo: Repository) -> None:
    """新名是目标字形之间的别名来源 (规则保留): 改了也会被改回, 跳过并计数."""
    await _seed_tags(repo, {"ふぇち": 2})
    await _add_rows(repo, [("ふぇち", "恋物癖")])
    async with repo._write_session() as session:
        session.add(
            FacetRule(kind=FacetKind.TAG, source_name="恋物癖", action=FacetRuleAction.ALIAS, target_name="恋物")
        )
        await session.commit()

    result = await TagTranslationRepairHandler(repo, _zh_hot()).handle(TagTranslationRepairPayload())

    assert result.result is not None and result.result.rule_skipped == 1 and result.result.move_failed == 0
    assert await _tag_names(repo) == ["ふぇち"]


async def test_repair_counts_a_failed_move_and_continues(repo: Repository, monkeypatch: pytest.MonkeyPatch) -> None:
    await _seed_tags(repo, {"不倫": 1, "学園": 1})
    real = type(repo).move_library_tag

    async def flaky(self: Repository, old: str, new: str, **kwargs: Any):
        if old == "不倫":
            raise RuntimeError("boom")
        return await real(self, old, new, **kwargs)

    monkeypatch.setattr(type(repo), "move_library_tag", flaky)

    result = await TagTranslationRepairHandler(repo, _zh_hot()).handle(TagTranslationRepairPayload())

    assert result.success and result.result is not None and result.result.move_failed == 1
    assert sorted(await _tag_names(repo)) == sorted(["不倫", "学园"])


async def test_repair_keeps_translation_rows_when_it_fails_midway_and_finishes_on_rerun(
    repo: Repository, monkeypatch: pytest.MonkeyPatch
) -> None:
    await _seed_tags(repo, {"拘束": 2}, {"拘束": ["緊縛"]})
    await _seed_tags(repo, {"束缚": 0})
    await _add_rows(repo, [("緊縛", "拘束")])
    handler = TagTranslationRepairHandler(repo, _zh_hot())

    async def boom(self: Repository, ids: object) -> int:
        raise RuntimeError("down")

    with monkeypatch.context() as patch:
        patch.setattr(type(repo), "delete_tag_translations", boom)
        with pytest.raises(RuntimeError):
            await handler.handle(TagTranslationRepairPayload())
    assert await _scalar(repo, "select count(*) from tag_translations") == 1

    result = await handler.handle(TagTranslationRepairPayload())

    assert result.result is not None and result.result.translations_deleted == 1
    assert await _scalar(repo, "select count(*) from tag_translations") == 0


async def test_repair_normalizes_a_table_translation_to_the_target_glyph(repo: Repository) -> None:
    await _seed_tags(repo, {"ふぇち": 1})
    await _add_rows(repo, [("ふぇち", "戀物癖")])  # 手动之外的行里写了繁体: 目标是简体, 一次跑完

    first = await TagTranslationRepairHandler(repo, _zh_hot()).handle(TagTranslationRepairPayload())
    second = await TagTranslationRepairHandler(repo, _zh_hot()).handle(TagTranslationRepairPayload())

    assert await _tag_names(repo) == ["恋物癖"]
    assert first.result is not None and second.result is not None and second.result.tags_changed == 0


async def test_repair_does_not_rename_a_vr_tag_that_shares_the_key(repo: Repository) -> None:
    await _seed_tags(repo, {"VR専用": 2, "ＶＲ専用": 1})

    await TagTranslationRepairHandler(repo, _zh_hot()).handle(TagTranslationRepairPayload())

    assert "VR専用" in await _tag_names(repo)


async def test_repair_deletes_what_c24_flags_in_any_chinese_target(repo: Repository) -> None:
    """台账 C24 口径: manual 为假、原文没有假名 (平假名与片假名区) 也没有拉丁字母. 其它中文目标语言的行同样删."""
    await _add_rows(repo, [("浮気", "婚外情"), ("中出し", "内射"), ("Drama", "剧情")])
    await _add_rows(repo, [("寝取", "戴绿帽")], lang=Language.ZH_TW)
    await _add_rows(repo, [("素人", "amateur")], lang=Language.EN)

    result = await TagTranslationRepairHandler(repo, _zh_hot()).handle(TagTranslationRepairPayload())

    assert result.result is not None and result.result.translations_deleted == 2
    assert (
        await _scalar(
            repo,
            "select count(*) from tag_translations where manual = 0 and source != translated "
            "and source not glob '*[ぁ-ヿ]*' and source not glob '*[A-Za-z]*' and target_lang in ('ZH_CN','ZH_TW')",
        )
        == 0
    )


async def test_repair_keeps_halfwidth_katakana_rows(repo: Repository) -> None:
    """半角片假名原文是合法的假名行, 不删 (台账 C24 的正则不含它们, 但它们不是纯汉字)."""
    await _add_rows(repo, [("ﾊﾒ", "x"), ("浮気", "婚外情")])

    result = await TagTranslationRepairHandler(repo, _zh_hot()).handle(TagTranslationRepairPayload())

    assert result.result is not None and result.result.translations_deleted == 1
    assert await _scalar(repo, "select count(*) from tag_translations") == 1


async def _sync_payloads(repo: Repository) -> list[NfoFieldSyncPayload]:
    return [
        NfoFieldSyncPayload.model_validate(t.payload)
        for t in await repo.list_tasks(task_types=[TaskType.NFO_FIELD_SYNC])
    ]


async def test_repair_sync_payloads_pair_renames_with_the_films_they_changed(repo: Repository) -> None:
    """改回的片按 (旧名 → 新名) 成组, 只带实际改回的影片; 原文就是「巨乳」的片不在「巨乳 → 爆乳」载荷里."""
    async with repo._write_session() as session:
        for i in range(3):
            session.add(Metadata(number=f"G-{i}", tags=["巨乳"], raw={"s": {"tags": ["巨乳"]}}))
        for i in range(2):
            session.add(Metadata(number=f"W-{i}", tags=["巨乳"], raw={"s": {"tags": ["爆乳"]}}))
        await session.commit()
    for number in [f"G-{i}" for i in range(3)] + [f"W-{i}" for i in range(2)]:
        await repo.upsert_metadata(number, tags=["巨乳"])
    await _add_rows(repo, [("爆乳", "巨乳")])
    films, _ = await repo.list_metadata(limit=50)
    ids = {f.number: f.id for f in films}

    await TagTranslationRepairHandler(repo, _zh_hot()).handle(TagTranslationRepairPayload())

    payloads = await _sync_payloads(repo)
    pairs = [({(r.old, r.new) for r in p.renames}, set(p.metadata_ids)) for p in payloads]
    assert pairs == [({("巨乳", "爆乳")}, {ids["W-0"], ids["W-1"]})]


async def test_repair_sync_is_submitted_before_a_later_step_fails(
    repo: Repository, monkeypatch: pytest.MonkeyPatch
) -> None:
    await _seed_tags(repo, {"不倫": 2})
    await _add_rows(repo, [("浮気", "婚外情")])

    async def boom(self: Repository, ids: object) -> int:
        raise RuntimeError("down")

    monkeypatch.setattr(type(repo), "delete_tag_translations", boom)
    with pytest.raises(RuntimeError):
        await TagTranslationRepairHandler(repo, _zh_hot()).handle(TagTranslationRepairPayload())

    payloads = await _sync_payloads(repo)
    assert [{(r.old, r.new) for r in p.renames} for p in payloads] == [{("不倫", "不伦")}]
    assert len(payloads[0].metadata_ids) == 2


async def test_repair_adds_no_alias_rules_and_lists_the_deleted_ones(repo: Repository, tmp_path: Path) -> None:
    await _seed_tags(repo, {"不倫": 2, "ふぇち": 1, "学園": 1, "学园": 1})
    await _add_rows(repo, [("ふぇち", "恋物癖")])
    async with repo._write_session() as session:
        session.add(_auto_rule("不伦", "不倫"))
        session.add(FacetRule(kind=FacetKind.TAG, source_name="甲", action=FacetRuleAction.ALIAS, target_name="乙"))
        await session.commit()

    result = await TagTranslationRepairHandler(repo, _zh_hot(), data_dir=tmp_path).handle(TagTranslationRepairPayload())

    assert result.result is not None and result.result.deleted_alias_rules == ["不伦 → 不倫"]
    assert sorted(await _tag_names(repo)) == ["不伦", "学园", "恋物癖"]
    assert [(r.source_name, r.target_name) for r in await repo.list_facet_rules(FacetKind.TAG)] == [("甲", "乙")]


async def test_repair_merges_into_the_existing_target_glyph_writing(repo: Repository) -> None:
    """同键里已有目标字形的实体时并入它, 不另起一种写法 (已有的「人妻·主妇」保留, 不被改成「人妻・主妇」)."""
    await _seed_tags(repo, {"人妻・主婦": 2, "人妻·主妇": 1})

    await TagTranslationRepairHandler(repo, _zh_hot()).handle(TagTranslationRepairPayload())

    names = await _tag_names(repo)
    assert names == ["人妻·主妇"]


async def test_repair_never_renames_a_fullwidth_vr_spelling(repo: Repository) -> None:
    """保护口径做 NFKC: 全角「ＶＲ専用」在补救中不被动 (判定口径里它不是 VR)."""
    await _seed_tags(repo, {"ＶＲ専用": 2})

    await TagTranslationRepairHandler(repo, _zh_hot()).handle(TagTranslationRepairPayload())

    assert await _tag_names(repo) == ["ＶＲ専用"]


async def test_repair_keeps_only_the_translation_when_a_film_has_both(
    repo: Repository, monkeypatch: pytest.MonkeyPatch
) -> None:
    """台账 Q27: 同一部片里日文原词与译名表里它的中文译词并存时只留译词; 库里全局改名没成也一样."""
    await repo.upsert_metadata("A-1", tags=["フェラ", "口交", "巨乳"])
    await repo.upsert_metadata("A-2", tags=["ハーレム", "后宫"])
    await repo.upsert_metadata("B-1", tags=["フェラ"])
    await repo.upsert_metadata("C-1", tags=["口交", "后宫"])
    await _add_rows(repo, [("フェラ", "口交"), ("ハーレム", "后宫")])
    real = type(repo).move_library_tag

    async def flaky(self: Repository, old: str, new: str, **kwargs: Any):
        if old == "フェラ":
            raise RuntimeError("boom")
        return await real(self, old, new, **kwargs)

    monkeypatch.setattr(type(repo), "move_library_tag", flaky)

    first = await TagTranslationRepairHandler(repo, _zh_hot()).handle(TagTranslationRepairPayload())

    assert first.success and first.result is not None
    assert first.result.move_failed == 1 and first.result.films_deduped == 1
    tags = await _film_tags(repo)
    assert tags["A-1"] == ["口交", "巨乳"]
    assert tags["A-2"] == ["后宫"]  # 全局改名成功的那条, 同片重复随合并去掉, 不算在这一步里
    assert tags["B-1"] == ["フェラ"]  # 没有译词并存的片不动
    assert tags["C-1"] == ["口交", "后宫"]
    # 去重的影片进 NFO 同步, 且不写别名规则.
    syncs = [
        NfoFieldSyncPayload.model_validate(t.payload)
        for t in await repo.list_tasks(task_types=[TaskType.NFO_FIELD_SYNC])
    ]
    a1 = await repo.get_metadata_by_number("A-1")
    assert a1 is not None
    assert any(a1.id in p.metadata_ids and any(r.old == "フェラ" and r.new == "口交" for r in p.renames) for p in syncs)
    assert not [r for r in await repo.list_facet_rules(FacetKind.TAG) if r.source_name == "フェラ"]

    second = await TagTranslationRepairHandler(repo, _zh_hot()).handle(TagTranslationRepairPayload())

    assert second.result is not None and second.result.films_deduped == 0
    assert await _film_tags(repo) == tags


async def _rules(repo: Repository) -> list[tuple[str, str | None]]:
    return sorted((r.source_name, r.target_name) for r in await repo.list_facet_rules(FacetKind.TAG))


async def test_repair_never_deletes_rules_the_user_made(repo: Repository) -> None:
    """(fork) 手建规则即使指向非中文字形也保留, 只列在结果里; 没有要删的就不备份."""
    await _seed_tags(repo, {"不倫": 2})
    async with repo._write_session() as session:
        session.add(FacetRule(kind=FacetKind.TAG, source_name="不伦", action=FacetRuleAction.ALIAS, target_name="不倫"))
        await session.commit()

    result = await TagTranslationRepairHandler(repo, _zh_hot()).handle(TagTranslationRepairPayload())

    assert result.success and result.result is not None
    assert result.result.alias_rules_deleted == 0 and result.result.deleted_alias_rules == []
    assert result.result.kept_manual_alias_rules == ["不伦 → 不倫"]
    assert result.result.backup is None
    assert await _rules(repo) == [("不伦", "不倫")]
    assert await _tag_names(repo) == ["不倫"]  # 手建规则生效, 标签不改走
    assert result.result.rule_skipped == 1  # 留下的规则挡住改名, 是有意的


async def test_repair_backs_up_the_database_before_deleting_rules(repo: Repository, tmp_path: Path) -> None:
    async with repo._write_session() as session:
        session.add(_auto_rule("不伦", "不倫"))
        session.add(FacetRule(kind=FacetKind.TAG, source_name="学园", action=FacetRuleAction.ALIAS, target_name="学園"))
        await session.commit()

    handler = TagTranslationRepairHandler(repo, _zh_hot(), data_dir=tmp_path)
    result = await handler.handle(TagTranslationRepairPayload())

    assert result.success and result.result is not None and result.result.backup is not None
    assert result.result.deleted_alias_rules == ["不伦 → 不倫"]
    assert result.result.kept_manual_alias_rules == ["学园 → 学園"]
    assert await _rules(repo) == [("学园", "学園")]
    with closing(sqlite3.connect(result.result.backup)) as backup:
        saved = backup.execute("select source_name from facet_rules order by source_name").fetchall()
    assert sorted(row[0] for row in saved) == ["不伦", "学园"]
    # 修改记录里有这次删除, 放回后规则还在; 手建的那条不在记录里也没动过.
    [record] = [r for r in (await repo.list_undo_records())[0] if r.kind == "rule_delete"]
    await repo.restore_undo(record.id or 0)
    assert await _rules(repo) == [("不伦", "不倫"), ("学园", "学園")]


async def test_deleting_non_target_rules_never_touches_rules_the_user_made(repo: Repository) -> None:
    """(fork) db 层这一处自己就跳过手建规则; 没有可删的就不记撤销记录."""
    async with repo._write_session() as session:
        session.add(FacetRule(kind=FacetKind.TAG, source_name="不伦", action=FacetRuleAction.ALIAS, target_name="不倫"))
        await session.commit()

    assert await repo.delete_non_target_tag_alias_rules(Language.ZH_CN) == []

    assert await _rules(repo) == [("不伦", "不倫")]
    assert (await repo.list_undo_records())[0] == []


async def test_repair_changes_nothing_when_the_backup_cannot_be_made(repo: Repository) -> None:
    await _seed_tags(repo, {"不倫": 2})
    async with repo._write_session() as session:
        session.add(_auto_rule("不伦", "不倫"))
        await session.commit()

    result = await TagTranslationRepairHandler(repo, _zh_hot()).handle(TagTranslationRepairPayload())

    assert result.success is False and result.error
    assert await _rules(repo) == [("不伦", "不倫")]
    assert await _tag_names(repo) == ["不倫"]


async def test_repair_changes_nothing_when_the_backup_raises(
    repo: Repository, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    await _seed_tags(repo, {"不倫": 2})
    async with repo._write_session() as session:
        session.add(_auto_rule("不伦", "不倫"))
        await session.commit()

    def no_space(*_args: object, **_kwargs: object) -> Path:
        raise BackupSpaceError("硬盘剩余空间不够")

    monkeypatch.setattr("amane.handlers.tag_translation_repair.backup_sqlite_database", no_space)
    handler = TagTranslationRepairHandler(repo, _zh_hot(), data_dir=tmp_path)
    result = await handler.handle(TagTranslationRepairPayload())

    assert result.success is False and result.error
    assert await _rules(repo) == [("不伦", "不倫")]
    assert await _tag_names(repo) == ["不倫"]


async def _seed_auto_rules(repo: Repository, count: int) -> None:
    async with repo._write_session() as session:
        for i in range(count):
            rule = _auto_rule(f"时间停止{i}", f"時間停止{i}")
            rule.evidence = {"row": i}
            rule.source_key = f"key-{i}"
            session.add(rule)
        await session.commit()


async def _rule_rows(repo: Repository) -> list[tuple[Any, ...]]:
    return sorted(
        (r.id, r.source_name, r.target_name, r.origin, str(r.evidence), r.source_key, r.created_at)
        for r in await repo.list_facet_rules(FacetKind.TAG)
    )


async def test_deleted_rules_come_back_unchanged_as_one_batch(repo: Repository) -> None:
    """(fork) 超过 200 条分几条撤销记录、同一批次号, 整批放回后来路、依据、比对键原样."""
    await _seed_auto_rules(repo, 450)
    before = await _rule_rows(repo)

    assert len(await repo.delete_non_target_tag_alias_rules(Language.ZH_CN)) == 450
    assert await _rule_rows(repo) == []

    records = (await repo.list_undo_records())[0]
    assert len(records) == 3 and len({r.batch for r in records}) == 1
    batch = records[0].batch
    assert batch is not None
    await repo.restore_undo_batch(batch)
    assert await _rule_rows(repo) == before


async def test_a_failure_midway_leaves_rules_records_and_archives_alone(
    repo: Repository, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    await _seed_auto_rules(repo, 250)
    before = await _rule_rows(repo)
    original = Recorder.stage
    calls: list[int] = []

    async def fail_second(self: Recorder) -> object:
        calls.append(1)
        if len(calls) == 2:
            raise OSError("disk full")
        return await original(self)

    monkeypatch.setattr(Recorder, "stage", fail_second)
    with pytest.raises(OSError, match="disk full"):
        await repo.delete_non_target_tag_alias_rules(Language.ZH_CN)

    assert await _rule_rows(repo) == before
    assert (await repo.list_undo_records())[0] == []
    assert list((tmp_path / "archive").rglob("*.json.zst")) == []


async def test_rules_pointing_at_a_vr_spelling_are_never_deleted(repo: Repository) -> None:
    async with repo._write_session() as session:
        session.add(_auto_rule("VR专用", "VR専用"))
        await session.commit()

    assert await repo.list_non_target_tag_alias_rules(Language.ZH_CN) == []
    assert await repo.delete_non_target_tag_alias_rules(Language.ZH_CN) == []
    assert await _rules(repo) == [("VR专用", "VR専用")]

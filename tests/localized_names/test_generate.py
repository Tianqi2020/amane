"""NAME_LOCALIZE 与写 NFO 的副本: 规则段一次写库、机翻段分批、手动不被覆盖、第二层留痕、原名不变."""

from __future__ import annotations

import asyncio
import os
from collections.abc import Sequence
from datetime import UTC, datetime, timedelta
from pathlib import Path
from typing import TYPE_CHECKING

import pytest
import pytest_asyncio

from amane.config import HotSettings
from amane.db.localized_name_models import LocalizedName, LocalizedNameStatus, NameOrigin
from amane.db.models import FacetKind
from amane.db.repo_types import FacetRename
from amane.enums import ActorGender, Language, MetadataField, NameKind
from amane.handlers.models import NameLocalizePayload
from amane.handlers.name_localize import NameLocalizeHandler
from amane.lineage import append_only as ao
from amane.lineage import runtime as lineage_runtime
from amane.lineage.store import LOCALIZED_NAMES, LineageStore
from amane.llm.failures import TranslationFailureKind, record_failure
from amane.localized_names.auto import NameLocalizeAuto
from amane.localized_names.generate import decide
from amane.localized_names.nfo import nfo_actor_name, nfo_renames, nfo_view
from amane.localized_names.sources import MDCX_FILE, load_mdcx

if TYPE_CHECKING:
    from amane.db.repository import Repository

ZH = Language.ZH_CN
MDCX = '<a zh_cn="葵司" zh_tw="葵司" jp="葵つかさ" />\n<a zh_cn="凉森玲梦" zh_tw="涼森玲夢" jp="涼森れむ" />'
TITLE = "妻が寝取られた"


class FakeTranslator:
    model_name = "sakura-test"

    def __init__(self, table: dict[str, str]) -> None:
        self.table = table
        self.calls: list[tuple[str, MetadataField, bool]] = []

    def name_prompt(self, target: Language, field: MetadataField) -> str:
        return f"prompt-{field}"

    async def translate_name(
        self, text: str, target: Language, field: MetadataField, *, use_cache: bool = True
    ) -> str | None:
        self.calls.append((text, field, use_cache))
        return self.table.get(text)

    async def translate(
        self, text: str, target: Language, field: MetadataField, *, use_cache: bool = True, glossary: Sequence[str] = ()
    ) -> str | None:
        self.calls.append((text, field, use_cache))
        return self.table.get(text)


class FakeConfig:
    def __init__(self, hot: HotSettings) -> None:
        self.hot = hot


def _hot(**name_zh: object) -> HotSettings:
    return HotSettings.model_validate({"name_zh": {"enabled": True, **name_zh}})


@pytest_asyncio.fixture
async def lineage(tmp_path: Path):
    store = LineageStore(tmp_path / "lineage.db")
    lineage_runtime.set_store(store)
    yield store
    lineage_runtime.set_store(None)
    await store.close()


@pytest.fixture
def data_dir(tmp_path: Path) -> Path:
    path = tmp_path / "data"
    path.mkdir()
    (path / MDCX_FILE).write_text(MDCX, encoding="utf-8")
    return path


async def _seed(repo: Repository) -> None:
    await repo.upsert_metadata(
        "ABC-001",
        title=TITLE,
        actors=["葵つかさ", "三上悠亜", "あおいれな"],
        series="ナンパ連れ込みSEX",
        studio="ムーディーズ",
        publisher="BAZOOKA（バズーカ）",
    )
    await repo.upsert_metadata(
        "ABC-002", title="BEST 100", actors=["涼森れむ"], studio="MOODYZ", series="ナンパ連れ込みSEX"
    )


async def _wiki(repo: Repository, name: str, labels: dict[str, str]) -> None:
    actors, _ = await repo.list_facets(FacetKind.ACTOR)
    actor = await repo.get_actor(next(a.id for a in actors if a.name == name))
    assert actor is not None
    actor.raw = {**(actor.raw or {}), "wikipedia": {"name": name, "name_labels": labels}}
    await repo.save_actor(actor)


def _handler(
    repo: Repository, hot: HotSettings, translator: FakeTranslator | None, data_dir: Path
) -> NameLocalizeHandler:
    return NameLocalizeHandler(repo, hot, translator, None, data_dir=data_dir)


async def _values(repo: Repository, kind: NameKind) -> dict[str, tuple[str | None, NameOrigin, LocalizedNameStatus]]:
    return {name: (row.value, row.origin, row.status) for name, row in (await repo.localized_names(kind, ZH)).items()}


@pytest.mark.asyncio
async def test_rules_then_machine(repo: Repository, lineage: LineageStore, data_dir: Path) -> None:
    await _seed(repo)
    await _wiki(repo, "葵つかさ", {"ja": "葵つかさ", "zh": "葵司"})
    await _wiki(repo, "涼森れむ", {"ja": "別の名前", "zh": "凉森玲梦"})
    hot = _hot(translate_title=True)
    translator = FakeTranslator({"あおいれな": "葵玲奈", "ナンパ連れ込みSEX": "搭讪带回家SEX", TITLE: "妻子被夺走了"})

    rules = await _handler(repo, hot, translator, data_dir).handle(NameLocalizePayload())
    assert rules.success and rules.result is not None
    assert translator.calls == []
    actors = await _values(repo, NameKind.ACTOR)
    assert actors["葵つかさ"] == ("葵司", NameOrigin.RECOGNIZED, LocalizedNameStatus.OK)
    assert actors["三上悠亜"] == ("三上悠亚", NameOrigin.RULE, LocalizedNameStatus.OK)
    # 维基的日文标签不是这个展示名: 只剩 MDCx 一个来源, 不算公认.
    assert "涼森れむ" not in actors and "あおいれな" not in actors
    assert rules.result.kinds[NameKind.ACTOR].pending_machine == 2
    # 括号里有假名的厂牌名不按字形转 (括号多是所属公司), 留给机翻; 片商默认不机翻.
    assert "BAZOOKA（バズーカ）" not in await _values(repo, NameKind.PUBLISHER)
    assert rules.result.kinds[NameKind.PUBLISHER].pending_machine == 1
    assert rules.result.kinds[NameKind.STUDIO].pending_machine == 0

    machine = await _handler(repo, hot, translator, data_dir).handle(NameLocalizePayload(machine=True))
    assert machine.success and machine.result is not None
    actors = await _values(repo, NameKind.ACTOR)
    assert actors["あおいれな"] == ("葵玲奈", NameOrigin.MACHINE, LocalizedNameStatus.OK)
    # 没译文的记失败, 第二次跳过缓存重问.
    assert actors["涼森れむ"][2] is LocalizedNameStatus.FAILED
    assert ("涼森れむ", MetadataField.ACTORS, False) in translator.calls
    assert (await _values(repo, NameKind.TITLE))[TITLE] == ("妻子被夺走了", NameOrigin.MACHINE, LocalizedNameStatus.OK)
    assert machine.result.kinds[NameKind.ACTOR].machine_failed == 1

    # 已有成功的机翻不重翻; 原名没被改.
    translator.calls.clear()
    await _handler(repo, hot, translator, data_dir).handle(NameLocalizePayload(machine=True, retry_failed=False))
    assert translator.calls == []
    meta = await repo.get_metadata_by_number("ABC-001")
    assert meta is not None and meta.actors == ["葵つかさ", "三上悠亜", "あおいれな"] and meta.title == TITLE

    conn = await lineage.connection()
    history = await ao.history_rows(conn, LOCALIZED_NAMES, {"kind": "actor", "source_text": "葵つかさ"})
    assert [(r["value"], r["origin"], r["source"]) for r in history] == [("葵司", "recognized", "rules")]


@pytest.mark.asyncio
async def test_stale_rule_row_dropped(repo: Repository, lineage: LineageStore, data_dir: Path) -> None:
    """规则不再给值的字形行 (规则改过) 删掉并留痕; 公认的行不因这一轮缺来源而删."""
    await _seed(repo)
    stale = LocalizedName(
        kind=NameKind.PUBLISHER,
        source_key="",
        source_text="BAZOOKA（バズーカ）",
        target=ZH,
        value="BAZOOKA",
        origin=NameOrigin.RULE,
        status=LocalizedNameStatus.OK,
    )
    kept = LocalizedName(
        kind=NameKind.ACTOR,
        source_key="",
        source_text="涼森れむ",
        target=ZH,
        value="凉森玲梦",
        origin=NameOrigin.RECOGNIZED,
        status=LocalizedNameStatus.OK,
    )
    await repo.save_localized_names([stale, kept])
    result = await _handler(repo, _hot(), None, data_dir).handle(NameLocalizePayload())
    assert result.result is not None
    assert "BAZOOKA（バズーカ）" not in await _values(repo, NameKind.PUBLISHER)
    assert result.result.kinds[NameKind.PUBLISHER].pending_machine == 1
    assert (await _values(repo, NameKind.ACTOR))["涼森れむ"][1] is NameOrigin.RECOGNIZED
    conn = await lineage.connection()
    history = await ao.history_rows(conn, LOCALIZED_NAMES, {"kind": "publisher", "source_text": "BAZOOKA（バズーカ）"})
    assert [(r["status"], r["source"]) for r in history] == [("removed", "rules")]


@pytest.mark.asyncio
@pytest.mark.parametrize("table", [{"涼森れむ": "凉森铃梦"}, {}], ids=["machine_ok", "machine_failed"])
async def test_recognized_survives_missing_source(
    repo: Repository, lineage: LineageStore, data_dir: Path, table: dict[str, str]
) -> None:
    """公认来源这一轮缺席 (维基快照没有): 公认中文名不变, 不送机翻, 不被机翻结果覆盖或清空."""
    await _seed(repo)
    kept = LocalizedName(
        kind=NameKind.ACTOR,
        source_key="",
        source_text="涼森れむ",
        target=ZH,
        value="凉森玲梦",
        origin=NameOrigin.RECOGNIZED,
        status=LocalizedNameStatus.OK,
        evidence={"sources": {"mdcx": ["凉森玲梦"], "wiki": ["凉森玲梦"]}},
    )
    await repo.save_localized_names([kept])
    translator = FakeTranslator(table)
    result = await _handler(repo, _hot(), translator, data_dir).handle(
        NameLocalizePayload(kinds=[NameKind.ACTOR], machine=True)
    )
    assert result.success
    assert "涼森れむ" not in [text for text, _, _ in translator.calls]
    actors = await _values(repo, NameKind.ACTOR)
    assert actors["涼森れむ"] == ("凉森玲梦", NameOrigin.RECOGNIZED, LocalizedNameStatus.OK)
    conn = await lineage.connection()
    assert await ao.history_rows(conn, LOCALIZED_NAMES, {"kind": "actor", "source_text": "涼森れむ"}) == []


@pytest.mark.asyncio
@pytest.mark.parametrize("output", ["凉森铃梦", None], ids=["machine_ok", "machine_failed"])
async def test_manual_filled_during_machine_translation_stays(
    repo: Repository, lineage: LineageStore, data_dir: Path, output: str | None
) -> None:
    """机翻进行中用户手动填了中文名: 机翻落库时手动值保留, 也不记机翻的留痕."""
    await _seed(repo)

    class ManualMeanwhile(FakeTranslator):
        async def translate_name(
            self, text: str, target: Language, field: MetadataField, *, use_cache: bool = True
        ) -> str | None:
            await repo.save_localized_names([_named("涼森れむ", "手填名", NameOrigin.MANUAL)])
            return output

    await _handler(repo, _hot(), ManualMeanwhile({}), data_dir).handle(
        NameLocalizePayload(kinds=[NameKind.ACTOR], names=["涼森れむ"], machine=True)
    )
    actors = await _values(repo, NameKind.ACTOR)
    assert actors["涼森れむ"] == ("手填名", NameOrigin.MANUAL, LocalizedNameStatus.OK)
    conn = await lineage.connection()
    assert await ao.history_rows(conn, LOCALIZED_NAMES, {"kind": "actor", "source_text": "涼森れむ"}) == []


def _named(name: str, value: str, origin: NameOrigin) -> LocalizedName:
    return LocalizedName(kind=NameKind.ACTOR, source_key="", source_text=name, target=ZH, value=value, origin=origin)


@pytest.mark.asyncio
async def test_save_never_lets_a_lower_origin_overwrite(repo: Repository) -> None:
    """写入按来历等级比现值: 低的不盖高的, 同级与更高的照旧更新."""
    order = [NameOrigin.MACHINE, NameOrigin.RULE, NameOrigin.RECOGNIZED, NameOrigin.MANUAL]
    for i, held in enumerate(order):
        for j, incoming in enumerate(order):
            name = f"{held}-{incoming}"
            await repo.save_localized_names([_named(name, "旧", held)])
            changed = await repo.save_localized_names([_named(name, "新", incoming)])
            row = (await repo.localized_names(NameKind.ACTOR, ZH, [name]))[name]
            expected = ("新", incoming) if j >= i else ("旧", held)
            assert (row.value, row.origin) == expected, name
            assert len(changed) == (1 if j >= i else 0), name


@pytest.mark.asyncio
async def test_manual_filled_before_stale_row_cleanup_stays(
    repo: Repository, lineage: LineageStore, data_dir: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """规则段读过现值、还没删过期字形行时用户手动填了名字: 手动值保留, 也不记删除留痕."""
    await _seed(repo)
    name = "BAZOOKA（バズーカ）"

    def row(value: str, origin: NameOrigin) -> LocalizedName:
        return LocalizedName(
            kind=NameKind.PUBLISHER, source_key="", source_text=name, target=ZH, value=value, origin=origin
        )

    await repo.save_localized_names([row("BAZOOKA", NameOrigin.RULE)])
    original = repo.delete_localized_name

    async def manual_first(
        kind: NameKind, text: str, target: str, *, record: bool = True, up_to: NameOrigin | None = None
    ) -> LocalizedName | None:
        await repo.save_localized_names([row("手填名", NameOrigin.MANUAL)])
        return await original(kind, text, target, record=record, up_to=up_to)

    monkeypatch.setattr(repo, "delete_localized_name", manual_first)
    result = await _handler(repo, _hot(), None, data_dir).handle(NameLocalizePayload(kinds=[NameKind.PUBLISHER]))
    assert result.result is not None and result.result.kinds[NameKind.PUBLISHER].changed == 0
    values = await _values(repo, NameKind.PUBLISHER)
    assert values[name] == ("手填名", NameOrigin.MANUAL, LocalizedNameStatus.OK)
    conn = await lineage.connection()
    assert await ao.history_rows(conn, LOCALIZED_NAMES, {"kind": "publisher", "source_text": name}) == []


@pytest.mark.asyncio
async def test_manual_wins_and_survives_target_switch(repo: Repository, lineage: LineageStore, data_dir: Path) -> None:
    await _seed(repo)
    manual = LocalizedName(
        kind=NameKind.ACTOR,
        source_key="",
        source_text="三上悠亜",
        target=ZH,
        value="三上老师",
        origin=NameOrigin.MANUAL,
    )
    await repo.save_localized_names([manual])
    await _handler(repo, _hot(), None, data_dir).handle(NameLocalizePayload(kinds=[NameKind.ACTOR]))
    assert (await _values(repo, NameKind.ACTOR))["三上悠亜"] == ("三上老师", NameOrigin.MANUAL, LocalizedNameStatus.OK)
    await _handler(repo, _hot(target="zh_tw"), None, data_dir).handle(NameLocalizePayload(kinds=[NameKind.ACTOR]))
    tw = await repo.localized_names(NameKind.ACTOR, Language.ZH_TW)
    assert (tw["三上悠亜"].value, tw["三上悠亜"].origin) == ("三上老師", NameOrigin.MANUAL)


@pytest.mark.asyncio
async def test_disabled_and_no_translator(repo: Repository, data_dir: Path) -> None:
    await _seed(repo)
    off = await _handler(repo, HotSettings(), None, data_dir).handle(NameLocalizePayload(machine=True))
    assert (
        off.success
        and off.result is not None
        and off.result.note
        and not await repo.localized_names(NameKind.ACTOR, ZH)
    )
    no_llm = await _handler(repo, _hot(), None, data_dir).handle(NameLocalizePayload(machine=True))
    assert no_llm.result is not None and no_llm.result.note and "翻译器" in no_llm.result.note
    assert no_llm.result.kinds[NameKind.ACTOR].pending_machine >= 1


def test_payload_names_need_one_kind() -> None:
    with pytest.raises(ValueError, match="一个种类"):
        NameLocalizePayload(names=["a"])
    with pytest.raises(ValueError, match="一个种类"):
        NameLocalizePayload(names=["a"], kinds=[NameKind.ACTOR, NameKind.SERIES])
    # 片名的机翻由 translate_title 控制; 中文版只有简体 / 繁体.
    with pytest.raises(ValueError, match="machine_kinds"):
        _hot(machine_kinds=["title"])
    with pytest.raises(ValueError, match="target"):
        _hot(target="jp")


@pytest.mark.asyncio
async def test_nfo_view(repo: Repository, data_dir: Path) -> None:
    await _seed(repo)
    rows = [
        LocalizedName(
            kind=NameKind.ACTOR,
            source_key="",
            source_text="葵つかさ",
            target=ZH,
            value="葵司",
            origin=NameOrigin.RECOGNIZED,
        ),
        LocalizedName(
            kind=NameKind.ACTOR,
            source_key="",
            source_text="あおいれな",
            target=ZH,
            value="葵玲奈",
            origin=NameOrigin.MACHINE,
        ),
        LocalizedName(
            kind=NameKind.TITLE,
            source_key="",
            source_text=TITLE,
            target=ZH,
            value="妻子被夺走了",
            origin=NameOrigin.MACHINE,
        ),
        LocalizedName(
            kind=NameKind.SERIES,
            source_key="",
            source_text="ナンパ連れ込みSEX",
            target=ZH,
            value=None,
            origin=NameOrigin.MACHINE,
            status=LocalizedNameStatus.FAILED,
        ),
    ]
    await repo.save_localized_names(rows)
    meta = await repo.get_metadata_by_number("ABC-001")
    assert meta is not None
    genders = {"葵つかさ": ActorGender.FEMALE, "三上悠亜": ActorGender.FEMALE}

    same = await nfo_view(repo, _hot().name_zh, meta, genders)
    assert same.metadata is meta and same.original_title is None

    reliable = await nfo_view(repo, _hot(nfo_actors="zh_reliable", nfo_title="zh_reliable").name_zh, meta, genders)
    assert reliable.metadata.actors == ["葵司", "三上悠亜", "あおいれな"]
    assert reliable.metadata.title == TITLE and reliable.original_title is None
    assert reliable.actor_genders == {"葵司": ActorGender.FEMALE, "三上悠亜": ActorGender.FEMALE}

    anything = await nfo_view(
        repo, _hot(nfo_actors="zh_any", nfo_title="zh_any", nfo_series="zh_any").name_zh, meta, genders
    )
    assert anything.metadata.actors == ["葵司", "三上悠亜", "葵玲奈"]
    assert (anything.metadata.title, anything.original_title) == ("妻子被夺走了", TITLE)
    assert anything.metadata.series == "ナンパ連れ込みSEX"  # 机翻失败退回原名
    # 副本与库里那一行无关.
    assert meta.title == TITLE and meta.actors[0] == "葵つかさ"

    cfg = _hot(nfo_actors="zh_reliable").name_zh
    assert await nfo_actor_name(repo, cfg, "葵つかさ") == "葵司"
    assert await nfo_actor_name(repo, cfg, "あおいれな") is None
    assert await nfo_actor_name(repo, _hot().name_zh, "葵つかさ") is None

    rows2 = [
        LocalizedName(
            kind=NameKind.STUDIO,
            source_key="",
            source_text="ムーディーズ",
            target=ZH,
            value="穆迪",
            origin=NameOrigin.MANUAL,
        ),
        LocalizedName(
            kind=NameKind.PUBLISHER,
            source_key="",
            source_text="BAZOOKA（バズーカ）",
            target=ZH,
            value="BAZOOKA",
            origin=NameOrigin.RULE,
        ),
    ]
    await repo.save_localized_names(rows2)
    makers = await nfo_view(repo, _hot(nfo_studio="zh_reliable", nfo_publisher="zh_reliable").name_zh, meta, genders)
    assert (makers.metadata.studio, makers.metadata.publisher) == ("穆迪", "BAZOOKA")
    assert (
        await nfo_view(repo, _hot(nfo_studio="zh_reliable").name_zh, meta, genders)
    ).metadata.publisher == "BAZOOKA（バズーカ）"

    renames = [
        FacetRename(kind=FacetKind.ACTOR, old="葵つかさ", new="あおいれな"),
        FacetRename(kind=FacetKind.TAG, old="a", new="b"),
    ]
    mapped = await nfo_renames(repo, _hot(nfo_actors="zh_any").name_zh, renames)
    assert [(r.old, r.new) for r in mapped] == [("葵司", "葵玲奈"), ("a", "b")]


@pytest.mark.asyncio
async def test_search_finds_chinese(repo: Repository) -> None:
    await _seed(repo)
    await repo.save_localized_names(
        [
            LocalizedName(
                kind=NameKind.TITLE,
                source_key="",
                source_text=TITLE,
                target=ZH,
                value="妻子被夺走了",
                origin=NameOrigin.MACHINE,
            ),
            LocalizedName(
                kind=NameKind.ACTOR,
                source_key="",
                source_text="葵つかさ",
                target=ZH,
                value="葵司",
                origin=NameOrigin.RECOGNIZED,
            ),
            LocalizedName(
                kind=NameKind.STUDIO,
                source_key="",
                source_text="ムーディーズ",
                target=ZH,
                value="穆迪",
                origin=NameOrigin.MANUAL,
            ),
        ]
    )
    films = await repo.list_metadata(keyword="夺走")
    assert [m.number for m in films[0]] == ["ABC-001"]
    actors, _ = await repo.list_facets(FacetKind.ACTOR, search="葵司")
    assert [a.name for a in actors] == ["葵つかさ"]
    studios, _ = await repo.list_facets(FacetKind.STUDIO, search="穆迪")
    assert [s.name for s in studios] == ["ムーディーズ"]


@pytest.mark.asyncio
async def test_auto_queues_rules_then_machine(repo: Repository) -> None:
    await _seed(repo)
    auto = NameLocalizeAuto(repo, FakeConfig(_hot()))  # type: ignore[arg-type]
    assert await auto.has_missing()
    first = await auto.tick()
    assert first is not None
    task = await repo.get_task(first)
    assert task is not None and task.payload.get("machine") is False
    # 同类任务在排队: 不重复排.
    assert await auto.tick() is None
    off = NameLocalizeAuto(repo, FakeConfig(HotSettings()))  # type: ignore[arg-type]
    assert await off.tick() is None


@pytest.mark.asyncio
async def test_auto_machine_follows_cron(repo: Repository) -> None:
    auto = NameLocalizeAuto(repo, FakeConfig(_hot(cron="0 1 * * *")))  # type: ignore[arg-type]
    start = datetime(2026, 12, 20, 12, 0, tzinfo=UTC)
    assert await auto.tick(start) is None  # 第一次只算下一个时刻; 库里没有名字, 不排规则段
    assert await auto.tick(start + timedelta(hours=1)) is None
    due = await auto.tick(start + timedelta(days=1))
    assert due is not None
    task = await repo.get_task(due)
    assert task is not None and task.payload.get("machine") is True


@pytest.mark.asyncio
@pytest.mark.parametrize(("minutes", "stopped"), [(10, True), (60, False)])
async def test_machine_minutes_limit(repo: Repository, data_dir: Path, minutes: int, stopped: bool) -> None:
    await _seed(repo)
    ticks = iter(range(0, 100_000, 400))
    translator = FakeTranslator({"あおいれな": "葵玲奈", "涼森れむ": "凉森玲梦"})
    handler = NameLocalizeHandler(
        repo,
        _hot(machine_minutes=minutes, machine_kinds=["actor"]),
        translator,
        None,
        data_dir=data_dir,
        clock=lambda: next(ticks),
    )
    got = await handler.handle(NameLocalizePayload(kinds=[NameKind.ACTOR], machine=True))
    assert got.result is not None and got.result.stopped_early is stopped
    assert (got.result.kinds[NameKind.ACTOR].pending_machine > 0) is stopped


class SlowTranslator(FakeTranslator):
    """每次请求让出事件循环几轮, 记下同时在途的最大请求数."""

    def __init__(self, table: dict[str, str]) -> None:
        super().__init__(table)
        self.in_flight = 0
        self.peak = 0

    async def translate_name(
        self, text: str, target: Language, field: MetadataField, *, use_cache: bool = True
    ) -> str | None:
        self.in_flight += 1
        self.peak = max(self.peak, self.in_flight)
        for _ in range(3):
            await asyncio.sleep(0)
        self.in_flight -= 1
        return await super().translate_name(text, target, field, use_cache=use_cache)


@pytest.mark.asyncio
@pytest.mark.parametrize(("concurrency", "peak"), [(1, 1), (3, 3), (64, 5)])
async def test_machine_runs_concurrently(repo: Repository, data_dir: Path, concurrency: int, peak: int) -> None:
    """机翻按 llm.max_concurrency 路同时请求 (不多于待翻条数), 每条都写库."""
    names = ["あいうえお", "かきくけこ", "さしすせそ", "たちつてと", "なにぬねの"]
    await repo.upsert_metadata("ABC-010", title="X", actors=names)
    translator = SlowTranslator({n: f"译{i}" for i, n in enumerate(names)})
    hot = HotSettings.model_validate(
        {"name_zh": {"enabled": True, "machine_kinds": ["actor"]}, "llm": {"max_concurrency": concurrency}}
    )
    got = await _handler(repo, hot, translator, data_dir).handle(
        NameLocalizePayload(kinds=[NameKind.ACTOR], machine=True)
    )
    assert got.result is not None and got.result.kinds[NameKind.ACTOR].machine_ok == len(names)
    assert translator.peak == peak
    assert {v[0] for v in (await _values(repo, NameKind.ACTOR)).values()} == {f"译{i}" for i in range(len(names))}


class FakeWeb:
    def __init__(self, text: str | None) -> None:
        self.text = text
        self.urls: list[str] = []

    async def get_text(self, url: str) -> str:
        self.urls.append(url)
        if self.text is None:
            raise RuntimeError("offline")
        return self.text


@pytest.mark.asyncio
async def test_load_mdcx_refresh(tmp_path: Path) -> None:
    web = FakeWeb(MDCX)
    first = await load_mdcx(tmp_path, web, "https://example.invalid/a.xml", ZH, now=1_000_000)  # type: ignore[arg-type]
    assert first is not None and first.by_jp["葵つかさ"] == ["葵司"] and web.urls == ["https://example.invalid/a.xml"]
    # 7 天内直接用本地文件.
    path = tmp_path / MDCX_FILE
    os.utime(path, (1_000_000, 1_000_000))
    assert await load_mdcx(tmp_path, web, "https://example.invalid/b.xml", ZH, now=1_000_100) is not None  # type: ignore[arg-type]
    assert web.urls == ["https://example.invalid/a.xml"]
    # 过期后下载失败 / 下到空表: 沿用旧文件.
    for broken in (FakeWeb(None), FakeWeb("<html>gone</html>")):
        kept = await load_mdcx(tmp_path, broken, "https://example.invalid/c.xml", ZH, now=1_000_000 + 8 * 86400)  # type: ignore[arg-type]
        assert kept is not None and kept.by_jp["葵つかさ"] == ["葵司"] and broken.urls
    assert await load_mdcx(tmp_path / "none", FakeWeb(None), "https://example.invalid/d.xml", ZH) is None  # type: ignore[arg-type]


@pytest.mark.asyncio
async def test_machine_failure_records_why_not_empty(repo: Repository, data_dir: Path) -> None:
    """(fork) 超时就记超时, 不记成「empty」."""

    class Timeouts(FakeTranslator):
        async def translate_name(
            self, text: str, target: Language, field: MetadataField, *, use_cache: bool = True
        ) -> str | None:
            record_failure(field, TranslationFailureKind.TIMEOUT)
            return None

    await repo.upsert_metadata("ABC-009", series="ナンパ連れ込みSEX")
    result = await _handler(repo, _hot(), Timeouts({}), data_dir).handle(NameLocalizePayload(machine=True))

    assert result.result is not None and result.result.failures == ["ナンパ連れ込みSEX: timeout"]
    row = (await repo.localized_names(NameKind.SERIES, ZH))["ナンパ連れ込みSEX"]
    assert row.evidence["error"] == "timeout"


def test_q399_recognized_row_is_neither_dropped_nor_machine_translated() -> None:
    """Q399: 公认来源这一轮缺席时, 已有公认行不删、不送机翻."""
    existing = LocalizedName(
        kind=NameKind.ACTOR,
        source_key="",
        source_text="あおい",
        target=ZH,
        value="葵",
        origin=NameOrigin.RECOGNIZED,
        status=LocalizedNameStatus.OK,
    )
    decision = decide(NameKind.ACTOR, "あおい", ZH, existing=existing, recognized=None, machine_allowed=True)
    assert decision.draft is None and not decision.needs_machine and not decision.drop

"""影片简介翻译的人名保护 (Q139): 演员名换占位符送翻译, 译后还原; 改了名字重试一次, 仍不合格保留原文 / 库里已有的中文简介.

片商 / 系列名不做占位符, 只进提示词参考表 (``glossary``).
"""

from __future__ import annotations

from collections.abc import Sequence
from typing import TYPE_CHECKING, Any, cast

import pytest

from amane.aggregate import AggregatedMetadata
from amane.config import HotSettings
from amane.crawlers.models import FilmActor
from amane.db.models import Actor
from amane.enums import ActorGender, Language, MetadataField
from amane.handlers import ScrapeHandler
from amane.handlers.scrape import _kana_residue
from amane.handlers.translate_terms import film_terms, split_parenthetical
from amane.llm import offline
from amane.llm.failures import TranslationFailureKind, collect_failures, record_failure
from amane.llm.term_guard import protect

if TYPE_CHECKING:
    from amane.db.repository import Repository
    from amane.media import ResourceStore

PLOT = "木下ひまりは春陽モカと共演。マドンナ作品。"


class Replay:
    def __init__(self, outputs: list[str]) -> None:
        self.outputs = outputs
        self.calls: list[tuple[str, bool]] = []
        self.glossaries: list[list[str]] = []

    async def translate(
        self,
        text: str,
        target: Language,
        field: MetadataField,
        *,
        use_cache: bool = True,
        glossary: Sequence[str] = (),
    ) -> str:
        self.calls.append((text, use_cache))
        self.glossaries.append(list(glossary))
        return self.outputs[min(len(self.calls), len(self.outputs)) - 1]


def _hot() -> HotSettings:
    hot = HotSettings()
    hot.scraping.field_language = {MetadataField.PLOT: Language.ZH_CN}
    hot.llm.translate_fields = [MetadataField.PLOT]
    return hot


def _meta(plot: str = PLOT) -> AggregatedMetadata:
    return AggregatedMetadata(
        number="XVSR-807",
        plot=plot,
        studio="マドンナ",
        actors=[FilmActor(name="木下ひまり"), FilmActor(name="春陽モカ")],
    )


def _handler(repo: Repository, resource_store: ResourceStore) -> ScrapeHandler:
    return ScrapeHandler(repo=repo, factory=None, resource_store=resource_store, pipeline_config=_hot())  # type: ignore[arg-type]


async def _run(
    repo: Repository, resource_store: ResourceStore, translator: Replay, *, existing_plot: str | None = None
) -> tuple[AggregatedMetadata, list[str], list]:
    hot = _hot()
    meta = _meta()
    with collect_failures() as recorder:
        failed = await _handler(repo, resource_store)._translate_metadata(
            meta, hot.scraping.field_language, True, translator=translator, hot=hot, existing_plot=existing_plot
        )
    return meta, failed, recorder.failures


@pytest.mark.asyncio
async def test_plot_names_protected_and_restored_studio_goes_to_glossary(
    repo: Repository, resource_store: ResourceStore
) -> None:
    translator = Replay(["⟦T1⟧与⟦T2⟧共演。Madonna作品。"])

    meta, failed, _ = await _run(repo, resource_store, translator)

    sent = translator.calls[0][0]
    assert "木下ひまり" not in sent and "春陽モカ" not in sent
    assert "マドンナ" in sent  # 片商不做占位符
    assert translator.glossaries == [["マドンナ"]]
    assert meta.plot == "木下ひまり与春陽モカ共演。Madonna作品。" and failed == []


@pytest.mark.asyncio
async def test_plot_altered_names_retry_without_cache_then_ok(repo: Repository, resource_store: ResourceStore) -> None:
    translator = Replay(["木下阳葵与春阳茉香共演。Madonna作品。", "⟦T1⟧与⟦T2⟧共演。Madonna作品。"])

    meta, failed, _ = await _run(repo, resource_store, translator)

    assert [use_cache for _, use_cache in translator.calls] == [True, False]
    assert meta.plot == "木下ひまり与春陽モカ共演。Madonna作品。" and failed == []


@pytest.mark.asyncio
@pytest.mark.parametrize(
    ("retry", "stored"),
    [
        ("⟦T1⟧与⟦T2⟧满身大汗地共演。", "木下ひまり与春陽モカ满身大汗地共演。"),
        ("⟦T1⟧、⟦T2⟧汗だく共演。", "木下ひまり与春陽モカ汗だく共演。"),  # 重译没有更少: 留首译
        ("木下阳葵满身大汗地共演。", "木下ひまり与春陽モカ汗だく共演。"),  # 重译改坏了人名
    ],
)
async def test_a_short_untranslated_word_is_asked_once_more_but_is_not_a_failure(
    repo: Repository, resource_store: ResourceStore, retry: str, stored: str
) -> None:
    translator = Replay(["⟦T1⟧与⟦T2⟧汗だく共演。", retry])

    meta, failed, _ = await _run(repo, resource_store, translator)

    assert [use_cache for _, use_cache in translator.calls] == [True, False]
    assert (meta.plot, failed) == (stored, [])


@pytest.mark.asyncio
async def test_plot_altered_names_twice_keeps_original_and_flags(
    repo: Repository, resource_store: ResourceStore
) -> None:
    translator = Replay(["木下阳葵与春阳茉香共演。Madonna作品。"])

    meta, failed, failures = await _run(repo, resource_store, translator)

    assert meta.plot == PLOT  # 没有旧中文简介: 保留原文, 记翻译失败
    assert failed == [str(MetadataField.PLOT)]
    assert failures[-1].kind is TranslationFailureKind.NAMES_ALTERED
    assert len(translator.calls) == 2


@pytest.mark.asyncio
async def test_plot_altered_names_keeps_existing_chinese_plot(repo: Repository, resource_store: ResourceStore) -> None:
    translator = Replay(["木下阳葵与春阳茉香共演。"])

    meta, failed, _ = await _run(repo, resource_store, translator, existing_plot="库里已有的中文简介。")

    # 不用日文原文覆盖; 但仍记进失败字段 (不静默保留)
    assert meta.plot == "库里已有的中文简介。" and failed == [str(MetadataField.PLOT)]
    # 旧简介不是中文 (仍是日文) 时不算数
    meta, failed, _ = await _run(repo, resource_store, Replay(["木下阳葵"]), existing_plot="日本語の簡介です。")
    assert meta.plot == PLOT and failed == [str(MetadataField.PLOT)]


@pytest.mark.parametrize(
    "kind",
    [None, TranslationFailureKind.TIMEOUT, TranslationFailureKind.UNREACHABLE, TranslationFailureKind.INVALID_OUTPUT],
    ids=["没记原因", "超时", "连不上", "译文不合格"],
)
@pytest.mark.asyncio
async def test_plot_failure_keeps_the_existing_chinese_plot(
    repo: Repository, resource_store: ResourceStore, kind: TranslationFailureKind | None
) -> None:
    """(fork) 不管因为什么没拿到译文 (请求与别的任务合并时没有失败记录), 都不用日文原文换掉库里的中文简介; 仍记翻译失败."""

    class Down:
        async def translate(self, *a: object, **k: object) -> None:
            if kind is not None:
                record_failure(MetadataField.PLOT, kind)
            return

    hot = _hot()
    meta = _meta()
    with collect_failures() as recorder:
        failed = await _handler(repo, resource_store)._translate_metadata(
            meta, hot.scraping.field_language, True, translator=Down(), hot=hot, existing_plot="库里已有的中文简介。"
        )
    assert meta.plot == "库里已有的中文简介。" and recorder.plot_kept
    assert failed == [str(MetadataField.PLOT)]


@pytest.mark.asyncio
async def test_plot_with_kana_only_inside_names_sends_original_and_still_verifies(
    repo: Repository, resource_store: ResourceStore
) -> None:
    """假名只出现在名字里: 占位符化后会被当成中文跳过翻译, 此时送原文, 只靠译后核对把关."""
    hot = _hot()
    handler = _handler(repo, resource_store)
    plot = "木下ひまり是OL。"
    ok = Replay(["木下ひまり是上班族。"])
    meta = AggregatedMetadata(number="X-1", plot=plot, actors=[FilmActor(name="木下ひまり")])
    terms = (["木下ひまり"], [], [])

    out = await handler._translate_plot(ok, meta, hot.scraping.field_language, True, terms)

    assert ok.calls[0][0] == plot  # 送的是原文, 不是占位符文本
    assert out == ("木下ひまり是上班族。", False)
    bad = Replay(["木下阳葵是上班族。"])
    with collect_failures() as recorder:
        out = await handler._translate_plot(bad, meta, hot.scraping.field_language, True, terms)
    assert out == (None, True) and len(bad.calls) == 2
    assert recorder.failures[-1].kind is TranslationFailureKind.NAMES_ALTERED


@pytest.mark.asyncio
async def test_plot_containing_placeholder_brackets_is_checked_not_substituted(
    repo: Repository, resource_store: ResourceStore
) -> None:
    hot = _hot()
    plot = "原文带⟦T1⟧符号。木下ひまりは女優。"
    meta = AggregatedMetadata(number="X-3", plot=plot, actors=[FilmActor(name="木下ひまり")])
    ok = Replay(["原文带⟦T1⟧符号。木下ひまり是女优。"])
    out = await _handler(repo, resource_store)._translate_plot(
        ok, meta, hot.scraping.field_language, True, (["木下ひまり"], [], [])
    )
    assert ok.calls[0][0] == plot and out[1] is False and out[0] is not None
    bad = Replay(["原文带符号。木下阳葵是女优。"])
    out = await _handler(repo, resource_store)._translate_plot(
        bad, meta, hot.scraping.field_language, True, (["木下ひまり"], [], [])
    )
    assert out == (None, True)


def test_split_parenthetical_name() -> None:
    assert split_parenthetical("木下ひまり（花沢ひまり）") == ("木下ひまり", "花沢ひまり")
    assert split_parenthetical("木下ひまり (花沢ひまり)") == ("木下ひまり", "花沢ひまり")
    assert split_parenthetical("木下ひまり") == ("木下ひまり", None)


def test_film_terms_use_global_alias_rules_and_org_glossary() -> None:
    required, optional, glossary = film_terms(
        ["木下ひまり（花沢ひまり）", "春陽モカ"],
        ["監督太郎"],
        ["りさ", "ニック", "あおい", "田中"],  # 2 字假名、3 字内纯片假名别名不参与; 2 个汉字的可以
        ["マドンナ", "未出现"],
        "木下ひまりとうっかりさんのマドンナ作品。",
    )
    assert required == ["木下ひまり", "春陽モカ", "監督太郎"]
    assert optional == ["花沢ひまり", "あおい", "田中"]
    assert glossary == ["マドンナ"]


@pytest.mark.asyncio
async def test_plot_terms_split_parenthetical_actor_names(repo: Repository, resource_store: ResourceStore) -> None:
    meta = AggregatedMetadata(
        number="X-2", plot=PLOT, studio="マドンナ", actors=[FilmActor(name="木下ひまり（花沢ひまり）")]
    )
    required, optional, glossary = await _handler(repo, resource_store)._plot_terms(meta)
    assert required == ["木下ひまり"] and optional == ["花沢ひまり"] and glossary == ["マドンナ"]


@pytest.mark.parametrize(
    ("owners", "gender", "expected"),
    [
        (["佐藤愛瑠"], ActorGender.FEMALE, ["ここな", "中森心々奈"]),
        (["佐藤愛瑠"], ActorGender.MALE, ["中森心々奈"]),  # 同名的男演员, 不是她
        (["佐藤愛瑠", "別人の花子"], ActorGender.FEMALE, ["中森心々奈"]),  # 共用艺名认不出是谁
        ([], ActorGender.UNKNOWN, ["中森心々奈"]),
    ],
)
@pytest.mark.asyncio
async def test_plot_terms_find_the_actor_by_a_former_name(
    repo: Repository, resource_store: ResourceStore, owners: list[str], gender: ActorGender, expected: list[str]
) -> None:
    """站点署名是旧艺名: 按别名找到库里的演员, 她的读音别名才认得出简介里单独写的名."""
    for owner in owners:
        async with repo._write_session() as session:
            actor = Actor(name=owner)
            session.add(actor)
            await session.commit()
            await session.refresh(actor)
        assert actor.id is not None
        for alias in ("中森心々奈", "中森ここな"):
            await repo.add_actor_alias(actor.id, alias)
    signed = FilmActor(name="中森心々奈", gender=gender)
    meta = AggregatedMetadata(number="X-3", plot="「ここな」は駅で待つ。", actors=[signed])
    required, _, _ = await _handler(repo, resource_store)._plot_terms(meta)
    assert required == expected


ARISU = ("鈴木ありす", ["Alice", "ありす", "すずきありす"])
RUNA = ("月乃ルナ", ["Alice", "ありす", "美幸ありす"])
MIKA = ("水野美香", ["Alice", "みか"])
MOKA = ("モカ", ["Alice", "もか"])


@pytest.mark.parametrize(
    ("people", "plot", "expected"),
    [
        ((ARISU, RUNA), "美少女・鈴木ありすチャンが来た。", {"鈴木ありす"}),  # 另一位的名「ありす」嵌在里面
        ((MIKA, MOKA), "友人の桃花（モカ）は駅にいる。", {"モカ"}),  # 展示名只有 2 个字
        ((MIKA, RUNA), "「ルナ」は駅で待つ。", {"ルナ"}),  # 只写名
        ((ARISU, RUNA), "鈴木ありすと月乃ルナの共演。", set()),  # 两位都写了
        ((ARISU, RUNA), "「ありす」は駅で待つ。", set()),  # 两位都有的别名, 定不下
        ((MIKA, MOKA), "Aliceは駅で待つ。", set()),  # 只有共用的署名
        ((MIKA, MOKA), "", set()),
    ],
)
@pytest.mark.asyncio
async def test_plot_terms_tell_a_shared_signature_by_the_plot(
    repo: Repository,
    resource_store: ResourceStore,
    people: tuple[tuple[str, list[str]], ...],
    plot: str,
    expected: set[str],
) -> None:
    """几位演员共用一个罗马字署名: 简介里写着谁独有的名字就是谁, 定不下的一位也不取."""
    for name, aliases in people:
        async with repo._write_session() as session:
            actor = Actor(name=name)
            session.add(actor)
            await session.commit()
            await session.refresh(actor)
        assert actor.id is not None
        for alias in aliases:
            await repo.add_actor_alias(actor.id, alias)
    signed = FilmActor(name="Alice", gender=ActorGender.FEMALE)
    meta = AggregatedMetadata(number="X-4", plot=plot, actors=[signed])
    required, optional, _ = await _handler(repo, resource_store)._plot_terms(meta)
    assert set(protect(plot, required, optional).terms) == expected | ({"Alice"} if "Alice" in plot else set())


@pytest.mark.asyncio
async def test_review_page_translation_builds_terms_from_the_number(
    repo: Repository, resource_store: ResourceStore
) -> None:
    """审核页「翻译此取值」只有一段简介文字: 按番号取出本片的演员和片商再建术语表."""
    await repo.upsert_metadata(number="REV-001", actors=["木下ひまり"], studio="マドンナ")
    hot = _hot()
    translator = Replay(["⟦T1⟧是Madonna的演员。"])
    handler = ScrapeHandler(
        repo=repo,
        factory=cast("Any", None),
        resource_store=resource_store,
        pipeline_config=hot,
        translator=translator,
    )

    value, failed = await handler.translate_value(MetadataField.PLOT, "木下ひまりはマドンナの女優。", "REV-001")

    assert "木下ひまり" not in translator.calls[0][0] and "⟦T1⟧" in translator.calls[0][0]
    assert translator.glossaries == [["マドンナ"]]
    assert (value, failed) == ("木下ひまり是Madonna的演员。", False)


@pytest.mark.asyncio
async def test_plot_existing_plot_with_names_still_counts_as_chinese(
    repo: Repository, resource_store: ResourceStore
) -> None:
    """旧简介里夹着假名人名 (木下ひまり) 也算中文: 先去掉本片人名再判语言."""
    old = "木下ひまり饰演的OL与春陽モカ相遇。"
    meta, failed, _ = await _run(repo, resource_store, Replay(["木下阳葵"]), existing_plot=old)
    assert meta.plot == old and failed == [str(MetadataField.PLOT)]


@pytest.mark.asyncio
async def test_plot_repetitive_existing_plot_not_kept(repo: Repository, resource_store: ResourceStore) -> None:
    """同一句循环重复的坏译文不当作可保留的旧简介."""
    loop = "她走进了房间并坐了下来。" * 5
    meta, failed, _ = await _run(repo, resource_store, Replay(["木下阳葵"]), existing_plot=loop)
    assert meta.plot == PLOT and failed == [str(MetadataField.PLOT)]


@pytest.mark.asyncio
async def test_fill_credits_includes_sibling_entries_actors(repo: Repository, resource_store: ResourceStore) -> None:
    """审核页翻译单个取值: 演员取主条目与同号副条目的并集."""
    await repo.upsert_metadata("SIB-1", actors=["木下ひまり"])
    await repo.upsert_metadata("SIB-1", variant="uc", actors=["春陽モカ", "木下ひまり"])
    meta = AggregatedMetadata(number="SIB-1", plot="x")

    await _handler(repo, resource_store)._fill_credits(meta)

    assert [a.name for a in meta.actors] == ["木下ひまり", "春陽モカ"]


@pytest.mark.asyncio
@pytest.mark.parametrize(
    ("field_sources", "raw", "barred", "kept"),
    [
        ({"plot": "siteA"}, {"siteA": {"plot": "x"}}, (), True),
        ({"plot": "siteA"}, {"siteA": {"plot": "x"}}, ("siteA",), False),  # 这次判定里来源站被排除
        ({"plot": "siteA"}, {"siteA": {"plot": "x", "_identity": {"state": "excluded", "at": "t"}}}, (), False),
        ({"plot": "siteA"}, {"siteA": {"plot": "x", "_identity": {"state": "disputed", "at": "t"}}}, (), True),
        ({"plot": "manual"}, {"siteA": {"plot": "x", "_identity": {"state": "excluded", "at": "t"}}}, ("siteA",), True),
    ],
    ids=["accepted", "barred-now", "excluded-before", "disputed-keeps", "manual"],
)
async def test_existing_plot_is_kept_only_when_its_source_is_not_barred(
    repo: Repository,
    resource_store: ResourceStore,
    field_sources: dict[str, str],
    raw: dict[str, dict[str, Any]],
    barred: tuple[str, ...],
    kept: bool,
) -> None:
    """旧简介的来源站被排除 / 存疑 (这次或以前), 旧简介可能是另一部片的, 不能当「已有的中文简介」保留."""
    await repo.upsert_metadata("PLT-001", plot="旧的中文简介", field_sources=field_sources, raw=raw)

    got = await _handler(repo, resource_store)._existing_plot("PLT-001", "", barred=barred)

    assert (got == "旧的中文简介") is kept


# --- 译文残留一段没译的日文 (Q129) ---


@pytest.mark.asyncio
async def test_plot_with_untranslated_segment_retries_without_cache(
    repo: Repository, resource_store: ResourceStore
) -> None:
    """译文里去掉人名后还有 4 个以上连续假名 (START-253「【成人式マジックはあります】」): 跳过缓存重译一次."""
    translator = Replay(["【成人式マジックはあります】⟦T1⟧与⟦T2⟧共演。", "【成人礼魔法】⟦T1⟧与⟦T2⟧共演。"])

    meta, failed, _ = await _run(repo, resource_store, translator)

    assert [use_cache for _, use_cache in translator.calls] == [True, False]
    assert meta.plot == "【成人礼魔法】木下ひまり与春陽モカ共演。" and failed == []


@pytest.mark.asyncio
async def test_plot_untranslated_segment_retry_altering_names_keeps_first(
    repo: Repository, resource_store: ResourceStore
) -> None:
    """重译把人名改坏了: 用第一次的译文 (只残留一段日文), 不当翻译失败、不退回原文."""
    translator = Replay(["【成人式マジックはあります】⟦T1⟧与⟦T2⟧共演。", "【成人礼魔法】木下阳葵与春阳茉香共演。"])

    meta, failed, _ = await _run(repo, resource_store, translator)

    assert meta.plot == "【成人式マジックはあります】木下ひまり与春陽モカ共演。" and failed == []
    assert len(translator.calls) == 2


@pytest.mark.asyncio
@pytest.mark.parametrize(
    ("actors", "plot", "output", "expected"),
    [
        # 带演员名 (占位符那条路).
        (
            [FilmActor(name="木下ひまり"), FilmActor(name="春陽モカ")],
            PLOT,
            "【成人式マジックはあります】⟦T1⟧与⟦T2⟧共演。",
            "【成人式マジックはあります】木下ひまり与春陽モカ共演。",
        ),
        # 不带演员名 (直接翻译那条路).
        (
            [],
            "二人が共演するマドンナ作品。",
            "【成人式マジックはあります】两人共演。",
            "【成人式マジックはあります】两人共演。",
        ),
    ],
)
async def test_offline_gate_without_calls_does_not_retry_an_untranslated_segment(
    repo: Repository,
    resource_store: ResourceStore,
    actors: list[FilmActor],
    plot: str,
    output: str,
    expected: str,
) -> None:
    """离线采用 (闸门不放行): 缓存里的译文残留一段日文也不跳过缓存重译 (重译要调模型, 会被拦成「需要模型」),
    直接按这份判定, 与调模型的那次重算写回缓存的结果一致."""
    hot = _hot()
    meta = AggregatedMetadata(number="XVSR-807", plot=plot, studio="マドンナ", actors=actors)
    translator = Replay([output, "不应重译"])

    with offline.offline_gate(offline.OfflineGate()) as gate:
        failed = await _handler(repo, resource_store)._translate_metadata(
            meta, hot.scraping.field_language, True, translator=translator, hot=hot
        )

    assert [use_cache for _, use_cache in translator.calls] == [True]
    assert meta.plot == expected and failed == [] and gate.needs_model == []


@pytest.mark.asyncio
async def test_plot_kana_names_do_not_trigger_retry(repo: Repository, resource_store: ResourceStore) -> None:
    """译文里的假名只是演员名: 不重译."""
    translator = Replay(["⟦T1⟧与⟦T2⟧共演。Madonna作品。"])

    await _run(repo, resource_store, translator)

    assert len(translator.calls) == 1


@pytest.mark.parametrize(
    ("text", "expected"),
    [
        # 真漏译: 保持报出 (START-253)
        ("【成人式マジックはあります】两人", ["マジックはあります"]),
        ("あ" * 3 + "いうえお", ["あああいうえお"]),
        ("カーーー", ["カーーー"]),
        # 只由长音符组成的分隔线不是日文 (SONE-544)
        ("结束了！！\nーーーーーーーーーーーーーーーーーーーーー\n从小一起", []),
        ("ーーーー", []),
        # 汉字名后括号里的假名注音 (MIDV-695)
        ("堀田真央（ほったまお）在MOODYZ出道", []),
        ("堀田真央(ほったまお)在MOODYZ出道", []),
        ("堀田・真央（ほった・まお）登场", []),
        # 括号里不是纯假名 / 前面不是汉字名: 照常报出
        ("她说（マジックはあります）", ["マジックはあります"]),
        ("堀田真央（マジックはあります。ね）", ["マジックはあります"]),
        # 不足 3 个假名
        ("みれ担", []),
        ("", []),
    ],
)
def test_kana_residue(text: str, expected: list[str]) -> None:
    assert _kana_residue(text, ((), (), ())) == expected


# --- 译不好就保留: 只有专有名词、两次译文都保留原样才算 (F30) ---

KEEP_PLOT = (
    "木下ひまりは深夜番組「ヴェルフィーネクロニカ」に出演し、ヴェルフィーネクロニカのゲストと奇抜な企画に挑戦した。"
)
KEEP_OUT = "⟦T1⟧在深夜的综艺节目「ヴェルフィーネクロニカ」中出场，和嘉宾一起挑战了各种离奇的企划。"


async def _run_keep(
    repo: Repository, resource_store: ResourceStore, translator: Replay, plot: str = KEEP_PLOT
) -> tuple[str, list[str], list[str]]:
    hot = _hot()
    meta = AggregatedMetadata(number="X-2", plot=plot, actors=[FilmActor(name="木下ひまり")])
    kept: list[str] = []
    failed = await _handler(repo, resource_store)._translate_metadata(
        meta, hot.scraping.field_language, True, translator=translator, hot=hot, kept_terms_out=kept
    )
    return meta.plot or "", failed, kept


@pytest.mark.asyncio
async def test_quoted_title_kept_when_both_translations_keep_it(
    repo: Repository, resource_store: ResourceStore
) -> None:
    """节目名两次都没译: 重译一次后确认保留, 收进留痕; 简介照常写入、不算翻译失败."""
    translator = Replay([KEEP_OUT, KEEP_OUT])

    plot_out, failed, kept = await _run_keep(repo, resource_store, translator)

    assert [use_cache for _, use_cache in translator.calls] == [True, False]
    assert plot_out == KEEP_OUT.replace("⟦T1⟧", "木下ひまり") and failed == []
    assert kept == ["ヴェルフィーネクロニカ"]


@pytest.mark.asyncio
async def test_retry_that_translates_the_term_is_adopted(repo: Repository, resource_store: ResourceStore) -> None:
    """重译把词译成了中文: 采用译文, 不留痕 (能译好就译)."""
    translator = Replay([KEEP_OUT, "⟦T1⟧在深夜的超级综艺节目中出场，和嘉宾一起挑战了各种离奇的企划。"])

    plot_out, _, kept = await _run_keep(repo, resource_store, translator)

    assert "超级综艺" in plot_out and "ウルトラ" not in plot_out and kept == []


@pytest.mark.asyncio
async def test_retry_with_other_chinese_rendering_is_adopted(repo: Repository, resource_store: ResourceStore) -> None:
    """重译换成了另一种中文写法 (哪怕与第一次的译法不同): 仍采用译文, 不因译法不一致回退."""
    translator = Replay([KEEP_OUT, "⟦T1⟧在深夜的「乌尔特拉超级秀」中出场，和嘉宾一起挑战了各种离奇的企划。"])

    plot_out, _, kept = await _run_keep(repo, resource_store, translator)

    assert "乌尔特拉超级秀" in plot_out and kept == []


@pytest.mark.asyncio
async def test_whole_sentence_left_untranslated_is_not_kept(repo: Repository, resource_store: ResourceStore) -> None:
    """整句漏译 (带谓语): 重译后仍有就不算保留, 不留痕."""
    leaked = "【成人式マジックはあります】⟦T1⟧在深夜的综艺节目中出场，和嘉宾一起挑战了各种离奇的企划与游戏。"
    plot = "【成人式マジックはあります】木下ひまりは深夜番組に出演し、ゲストと一緒に様々な奇抜な企画に挑戦した。"
    translator = Replay([leaked, leaked])

    plot_out, _, kept = await _run_keep(repo, resource_store, translator, plot)

    assert len(translator.calls) == 2 and kept == []
    assert "マジックはあります" in plot_out  # 照现有逻辑: 译文照写, 只记 warning


@pytest.mark.parametrize(
    ("plot", "leaked"),
    [
        # 常用外来语
        (
            "彼女は「マッサージ」を提供し、ゲストと一緒に様々な奇抜な企画に挑戦した。",
            "她提供「マッサージ」，和嘉宾一起挑战了各种离奇的企划。",
        ),
        # 助词 / 动词活用的碎片
        (
            "彼女は全裸でおねだりをして、ゲストと一緒に様々な奇抜な企画に挑戦した。",
            "她全裸でおねだり，和嘉宾一起挑战了各种离奇的企划与游戏。",
        ),
        (
            "彼女は激しくイク瞬間を見せ、ゲストと一緒に様々な奇抜な企画に挑戦した。",
            "她激しくイク瞬间，和嘉宾一起挑战了各种离奇的企划与游戏。",
        ),
    ],
)
@pytest.mark.asyncio
async def test_common_words_and_fragments_are_not_kept(
    repo: Repository, resource_store: ResourceStore, plot: str, leaked: str
) -> None:
    translator = Replay([leaked, leaked])

    _, _, kept = await _run_keep(repo, resource_store, translator, plot)

    assert kept == []


@pytest.mark.asyncio
async def test_term_missing_from_a_successful_retry_is_not_kept(
    repo: Repository, resource_store: ResourceStore
) -> None:
    """重译成功返回、但译文里没有这个词 (且漏译更多, 回退用首译): 两次译文里不是都原样出现, 不算保留."""
    retry = "【成人式マジックはあります】⟦T1⟧在深夜的综艺节目中出场，和嘉宾一起挑战了各种离奇的企划与游戏。"
    translator = Replay([KEEP_OUT, retry])

    plot_out, _, kept = await _run_keep(repo, resource_store, translator)

    assert plot_out == KEEP_OUT.replace("⟦T1⟧", "木下ひまり")  # 首译 (重译漏译更多)
    assert kept == []


@pytest.mark.asyncio
async def test_retry_with_more_failed_segments_falls_back_to_first(
    repo: Repository, resource_store: ResourceStore
) -> None:
    """重译的漏译残留段比首译多: 用首译 (只看能客观判定的指标)."""
    first = "【成人式マジックはあります】⟦T1⟧在深夜的综艺节目中出场，和嘉宾一起挑战了各种离奇的企划与游戏。"
    retry = "【成人式マジックはあります】⟦T1⟧在深夜出场，ありがとうございました，和嘉宾一起挑战了各种离奇的企划与游戏。"
    translator = Replay([first, retry])

    plot_out, _, _ = await _run_keep(repo, resource_store, translator)

    assert plot_out == first.replace("⟦T1⟧", "木下ひまり")


@pytest.mark.asyncio
async def test_retry_with_fewer_or_equal_failed_segments_is_adopted(
    repo: Repository, resource_store: ResourceStore
) -> None:
    first = "【成人式マジックはあります】⟦T1⟧在深夜的综艺节目中出场，和嘉宾一起挑战了各种离奇的企划与游戏。"
    retry = "【成人式魔法】⟦T1⟧在深夜的综艺节目中出场，和嘉宾一起挑战了各种离奇的企划与游戏。"
    translator = Replay([first, retry])

    plot_out, _, _ = await _run_keep(repo, resource_store, translator)

    assert plot_out == retry.replace("⟦T1⟧", "木下ひまり")


@pytest.mark.asyncio
async def test_kept_term_removed_by_promo_cleanup_is_not_recorded(
    repo: Repository, resource_store: ResourceStore
) -> None:
    """译文被套话清理清空 (词随之消失): 不记保留, 简介保留原文并计入翻译失败."""
    promo = "点击这里查看「ヴェルフィーネクロニカ」原作（从12月1日开始分发）"
    plot = "「ヴェルフィーネクロニカ」を配信中。ヴェルフィーネクロニカのゲストと様々な奇抜な企画に挑戦した。"
    hot = _hot()
    meta = AggregatedMetadata(number="X-3", plot=plot)
    kept: list[str] = []
    failed = await _handler(repo, resource_store)._translate_metadata(
        meta, hot.scraping.field_language, True, translator=Replay([promo, promo]), hot=hot, kept_terms_out=kept
    )

    assert kept == [] and meta.plot == plot and failed == [str(MetadataField.PLOT)]


@pytest.mark.asyncio
async def test_kept_term_inside_stripped_promo_is_not_recorded(repo: Repository, resource_store: ResourceStore) -> None:
    """套话清理只删掉带词的那一句、简介其余部分留下: 词不在落库的简介里, 不记保留."""
    out = "她在深夜的节目里挑战了各种离奇的企划。点击这里查看「ヴェルフィーネクロニカ」原作（从12月1日开始分发）"
    plot = "彼女は深夜番組で奇抜な企画に挑戦した。「ヴェルフィーネクロニカ」を配信中。ヴェルフィーネクロニカ限定。"
    hot = _hot()
    meta = AggregatedMetadata(number="X-4", plot=plot)
    kept: list[str] = []
    await _handler(repo, resource_store)._translate_metadata(
        meta, hot.scraping.field_language, True, translator=Replay([out, out]), hot=hot, kept_terms_out=kept
    )

    assert "ヴェルフィーネクロニカ" not in (meta.plot or "") and kept == []


class FirstOnly(Replay):
    """首译正常返回, 重译请求失败 (返回 ``None``)."""

    async def translate(self, text: str, *a: object, **k: object) -> str | None:  # type: ignore[override]
        self.calls.append((text, bool(k.get("use_cache", True))))
        return self.outputs[0] if len(self.calls) == 1 else None


@pytest.mark.asyncio
async def test_failed_retry_keeps_first_translation_without_keep_note(
    repo: Repository, resource_store: ResourceStore
) -> None:
    """重译请求失败 (有人名占位符的路径): 用好的首译, 不退回日文原文、不算翻译失败; 没有第二份译文, 不算保留."""
    translator = FirstOnly([KEEP_OUT])

    plot_out, failed, kept = await _run_keep(repo, resource_store, translator)

    assert len(translator.calls) == 2
    assert plot_out == KEEP_OUT.replace("⟦T1⟧", "木下ひまり") and failed == []
    assert kept == []


@pytest.mark.asyncio
async def test_failed_retry_without_names_keeps_first_without_keep_note(
    repo: Repository, resource_store: ResourceStore
) -> None:
    """重译请求失败 (没有人名、直接送原文的路径): 同样用首译, 不算保留."""
    plot = "深夜番組「ヴェルフィーネクロニカ」に出演し、ヴェルフィーネクロニカのゲストと奇抜な企画に挑戦した。"
    out = "在深夜的综艺节目「ヴェルフィーネクロニカ」中出场，和嘉宾一起挑战了各种离奇的企划。"
    hot = _hot()
    meta = AggregatedMetadata(number="X-5", plot=plot)
    kept: list[str] = []
    translator = FirstOnly([out])
    failed = await _handler(repo, resource_store)._translate_metadata(
        meta, hot.scraping.field_language, True, translator=translator, hot=hot, kept_terms_out=kept
    )

    assert len(translator.calls) == 2 and meta.plot == out and failed == [] and kept == []


@pytest.mark.asyncio
async def test_retry_altering_names_falls_back_without_keep_note(
    repo: Repository, resource_store: ResourceStore
) -> None:
    """重译改坏了人名 (降级用首译): 第二份译文不合格, 不算保留."""
    altered = "木下阳葵在深夜的综艺节目「ヴェルフィーネクロニカ」中出场，和嘉宾一起挑战了各种离奇的企划。"
    translator = Replay([KEEP_OUT, altered])

    plot_out, failed, kept = await _run_keep(repo, resource_store, translator)

    assert plot_out == KEEP_OUT.replace("⟦T1⟧", "木下ひまり") and failed == []
    assert kept == []


@pytest.mark.parametrize(
    ("word", "plot_tail"),
    [
        # 含常见词根的复合外来语, 哪怕括起来、原文里出现两次 (第 2 轮复审 H1)
        ("ファミリーレストラン", "ファミリーレストランで働く日々。"),
        ("ガールズバー", "ガールズバーで働く日々。"),
        # 词根表里没有的常见长词: 只出现一次
        ("コミュニケーション", "毎日が楽しい。"),
        ("ボランティア", "毎日が楽しい。"),
    ],
)
@pytest.mark.asyncio
async def test_common_long_loanwords_kept_by_model_are_not_marked_kept(
    repo: Repository, resource_store: ResourceStore, word: str, plot_tail: str
) -> None:
    plot = f"木下ひまりは「{word}」で、ゲストと一緒に様々な奇抜な企画に挑戦した。{plot_tail}"
    out = f"⟦T1⟧在「{word}」里，和嘉宾一起挑战了各种离奇的企划，每天都过得很开心。"
    translator = Replay([out, out])

    plot_out, _, kept = await _run_keep(repo, resource_store, translator, plot)

    assert len(translator.calls) == 2 and word in plot_out
    assert kept == []


class Recaching(Replay):
    """记下写回缓存的译文 (``TranslationCacheWriter``)."""

    def __init__(self, outputs: list[str]) -> None:
        super().__init__(outputs)
        self.remembered: list[tuple[str, str, list[str]]] = []

    async def remember(
        self, text: str, target: Language, field: MetadataField, translation: str, *, glossary: Sequence[str] = ()
    ) -> None:
        self.remembered.append((text, translation, list(glossary)))


@pytest.mark.asyncio
async def test_worse_retry_falls_back_and_first_goes_back_to_cache(
    repo: Repository, resource_store: ResourceStore
) -> None:
    """重译更差而回退用首译时, 把首译 (模型原样输出, 含占位符) 写回缓存, 盖掉重译回写的那份."""
    first = "【成人式マジックはあります】⟦T1⟧在深夜的综艺节目中出场，和嘉宾一起挑战了各种离奇的企划与游戏。"
    retry = "【成人式マジックはあります】⟦T1⟧在深夜出场，ありがとうございました，和嘉宾一起挑战了各种离奇的企划与游戏。"
    translator = Recaching([first, retry])

    plot_out, _, _ = await _run_keep(repo, resource_store, translator)

    assert plot_out == first.replace("⟦T1⟧", "木下ひまり")
    assert [(text, out) for text, out, _ in translator.remembered] == [(translator.calls[0][0], first)]


@pytest.mark.asyncio
async def test_names_altering_retry_falls_back_and_first_goes_back_to_cache(
    repo: Repository, resource_store: ResourceStore
) -> None:
    altered = "木下阳葵在深夜的综艺节目「ヴェルフィーネクロニカ」中出场，和嘉宾一起挑战了各种离奇的企划。"
    translator = Recaching([KEEP_OUT, altered])

    await _run_keep(repo, resource_store, translator)

    assert [out for _, out, _ in translator.remembered] == [KEEP_OUT]


@pytest.mark.asyncio
async def test_worse_retry_without_names_puts_first_back_to_cache(
    repo: Repository, resource_store: ResourceStore
) -> None:
    plot = "【成人式マジックはあります】深夜番組に出演し、ゲストと一緒に様々な奇抜な企画に挑戦した。"
    first = "【成人式マジックはあります】在深夜的综艺节目中出场，和嘉宾一起挑战了各种离奇的企划与游戏。"
    retry = "【成人式マジックはあります】在深夜出场，ありがとうございました，和嘉宾一起挑战了各种离奇的企划与游戏。"
    hot = _hot()
    meta = AggregatedMetadata(number="X-6", plot=plot)
    translator = Recaching([first, retry])
    await _handler(repo, resource_store)._translate_metadata(
        meta, hot.scraping.field_language, True, translator=translator, hot=hot
    )

    assert meta.plot == first and [(t, o) for t, o, _ in translator.remembered] == [(plot, first)]


@pytest.mark.asyncio
async def test_adopted_retry_is_not_overwritten_in_cache(repo: Repository, resource_store: ResourceStore) -> None:
    first = "【成人式マジックはあります】⟦T1⟧在深夜的综艺节目中出场，和嘉宾一起挑战了各种离奇的企划与游戏。"
    retry = "【成人式魔法】⟦T1⟧在深夜的综艺节目中出场，和嘉宾一起挑战了各种离奇的企划与游戏。"
    translator = Recaching([first, retry])

    plot_out, _, _ = await _run_keep(repo, resource_store, translator)

    assert plot_out == retry.replace("⟦T1⟧", "木下ひまり") and translator.remembered == []


@pytest.mark.asyncio
async def test_retry_with_fewer_but_longer_failed_segments_falls_back(
    repo: Repository, resource_store: ResourceStore
) -> None:
    """「更差」按漏译假名总数算, 不按段数: 首译两个短词漏译, 重译一整句漏译, 用首译."""
    first = "⟦T1⟧说ありがとう，在深夜的综艺节目中出场，和嘉宾一起挑战了各种离奇的企划，ごめんなさい。"
    retry = "⟦T1⟧在深夜的综艺节目中出场，おねがいしますよろしくおねがいします，和嘉宾一起挑战了各种离奇的企划。"
    translator = Replay([first, retry])

    plot_out, _, _ = await _run_keep(repo, resource_store, translator)

    assert plot_out == first.replace("⟦T1⟧", "木下ひまり")


@pytest.mark.asyncio
async def test_translated_plot_without_residue_is_untouched(repo: Repository, resource_store: ResourceStore) -> None:
    translator = Replay(["⟦T1⟧在深夜的综艺节目中出场，和嘉宾一起挑战了各种离奇的企划。"])

    plot_out, failed, kept = await _run_keep(repo, resource_store, translator)

    assert len(translator.calls) == 1 and failed == [] and kept == []
    assert plot_out.startswith("木下ひまり在深夜")


SERIES = "素人ホイホイえろきゅん"
SERIES_PLOT = f"{SERIES}レーベルDVD第2弾。木下ひまりが登場。"


def _series_meta() -> AggregatedMetadata:
    return AggregatedMetadata(number="HERK-002", plot=SERIES_PLOT, series=SERIES, actors=[FilmActor(name="木下ひまり")])


async def _run_series(
    repo: Repository, resource_store: ResourceStore, translator: Replay
) -> tuple[AggregatedMetadata, list[str]]:
    hot = _hot()
    meta = _series_meta()
    failed = await _handler(repo, resource_store)._translate_metadata(
        meta, hot.scraping.field_language, True, translator=translator, hot=hot
    )
    return meta, failed


@pytest.mark.asyncio
async def test_plot_paraphrased_series_name_retries_without_cache_and_keeps_the_name(
    repo: Repository, resource_store: ResourceStore
) -> None:
    """(fork) 译文把片名式的系列名意译了: 跳过缓存重译一次, 重译留着原样的系列名就用重译."""
    translator = Replay(["素人诱惑美少年标签DVD第2弹。⟦T1⟧登场。", f"{SERIES}厂牌DVD第2弹。⟦T1⟧登场。"])

    meta, failed = await _run_series(repo, resource_store, translator)

    assert [use_cache for _, use_cache in translator.calls] == [True, False]
    assert meta.plot == f"{SERIES}厂牌DVD第2弹。木下ひまり登场。" and failed == []


@pytest.mark.asyncio
async def test_plot_paraphrased_series_name_twice_keeps_the_better_translation_and_warns(
    repo: Repository, resource_store: ResourceStore
) -> None:
    """两次都丢了系列名: 不把整段简介退回日文, 用译文并记 warning (丢得少的优先: 这里首译留着, 重译没有)."""
    translator = Replay([f"{SERIES}标签DVD第2弹。⟦T1⟧登场。（另有别名）", "素人诱惑美少年标签DVD第2弹。⟦T1⟧登场。"])
    meta, failed = await _run_series(repo, resource_store, translator)
    assert meta.plot is not None and SERIES in meta.plot and failed == []

"""原文没变时, 简介译文的选择: 等级不高于库里已有译文的缓存译文不覆盖它; 本片演员的名 (不带姓) 当不译词; 原文里还有没还原的打码字时离线不采用缓存译文."""

from __future__ import annotations

import hashlib
from collections.abc import AsyncGenerator
from pathlib import Path
from typing import TYPE_CHECKING

import pytest
import pytest_asyncio

from amane.aggregate import AggregatedMetadata
from amane.aggregate.unmask import FieldUnmask
from amane.config import HotSettings
from amane.crawlers.models import FilmActor
from amane.enums import Language, MetadataField
from amane.handlers import ScrapeHandler
from amane.handlers.translate_terms import film_terms, given_name_tokens, own_given_names
from amane.llm import LLMTranslator, TranslationCache, offline
from amane.llm.cache import BASIS_INFERRED, BASIS_OBSERVED, basis_rank
from amane.llm.term_guard import protect
from amane.llm.translator import PriorTranslation, prior_translations
from tests.handlers.sandbox_support import CountingModel

if TYPE_CHECKING:
    from amane.db.repository import Repository
    from amane.media import ResourceStore

PLOT = "彼女『さり』と出かける。駅前で待ち合わせて、夕方まで過ごした。"
STORED = "与她『さり』一起出门。在车站前碰头, 一直待到傍晚。"
CACHED = "与她『⟦T1⟧』一起出门, 在车站前碰头, 一直待到傍晚。"
CACHED_RESTORED = "与她『さり』一起出门, 在车站前碰头, 一直待到傍晚。"
SYSTEM = "x"


def _hot() -> HotSettings:
    hot = HotSettings()
    hot.scraping.field_language = {MetadataField.PLOT: Language.ZH_CN}
    hot.llm.translate_fields = [MetadataField.PLOT]
    return hot


def _meta(plot: str = PLOT, actor: str = "香坂紗梨") -> AggregatedMetadata:
    return AggregatedMetadata(number="TST-001", plot=plot, actors=[FilmActor(name=actor)])


class _Actor:
    id = 1
    name = "香坂紗梨"


def _handler(repo: Repository, resource_store: ResourceStore) -> ScrapeHandler:
    """库里查本片演员别名的两个方法换成固定答复: 香坂紗梨有读音别名「こうさかさり」."""

    async def actors(_names: object) -> list[_Actor]:
        return [_Actor()]

    async def aliases(_ids: object) -> dict[int, list[str]]:
        return {1: ["こうさかさり"]}

    repo.get_actors_by_names = actors  # type: ignore[method-assign,assignment]
    repo.get_actor_aliases_map = aliases  # type: ignore[method-assign,assignment]
    return ScrapeHandler(repo=repo, factory=None, resource_store=resource_store, pipeline_config=_hot())  # type: ignore[arg-type]


@pytest_asyncio.fixture
async def cache(tmp_path: Path) -> AsyncGenerator[TranslationCache]:
    cache = TranslationCache(tmp_path / "trans.db")
    yield cache
    await cache.close()


def _sent(plot: str = PLOT) -> str:
    """送翻译的写法: 本片演员名 (含单独写出的名「さり」) 换成占位符."""
    required, optional, _ = film_terms(["香坂紗梨"], [], ["こうさかさり"], [], plot)
    return protect(plot, required, optional).text


async def _seed(cache: TranslationCache, text: str, translation: str, basis: str) -> None:
    await cache.put(text, Language.ZH_CN, MetadataField.PLOT, SYSTEM, translation, "m", model_basis=basis)


async def _run(
    repo: Repository,
    resource_store: ResourceStore,
    translator: LLMTranslator,
    *,
    plot: str = PLOT,
    actor: str = "香坂紗梨",
    prior_plots: tuple[str, ...] = (PLOT,),
    source_plot: str | None = PLOT,
    plot_records: dict[str, PriorTranslation] | None = None,
    existing_plot: str | None = STORED,
    plot_source: str | None = "official",
    voided_plots: tuple[str, ...] = (),
    retried: int = 0,
) -> tuple[AggregatedMetadata, list[str]]:
    hot = _hot()
    meta = _meta(plot, actor)
    failed = await _handler(repo, resource_store)._translate_metadata(
        meta,
        hot.scraping.field_language,
        True,
        translator=translator,
        hot=hot,
        existing_plot=existing_plot,
        plot_has_record=True,
        plot_source=plot_source,
        prior_plots=prior_plots,
        source_plot=source_plot,
        plot_records=plot_records,
        voided_plots=voided_plots,
        retried=retried,
    )
    return meta, failed


def test_basis_rank_orders_observed_over_inferred() -> None:
    assert basis_rank(BASIS_OBSERVED) > basis_rank(BASIS_INFERRED) == basis_rank(None) == basis_rank("whatever")


def test_given_name_token_is_a_tail_of_an_own_name() -> None:
    assert given_name_tokens(["香坂紗梨", "こうさかさり"], PLOT) == ["さり"]
    assert given_name_tokens(["香坂紗梨"], PLOT) == []  # 漢字の名の尾ではない
    # 他の語の一部 (前後が字) は名として扱わない
    assert given_name_tokens(["こうさかさり"], "あさりの味噌汁。") == []


def test_given_name_token_splits_at_script_boundaries_and_drops_particles() -> None:
    # 片假名名后接平假名助词: 在文字类型交界处切开
    assert given_name_tokens(["香坂サリ"], "サリは駅で待つ。") == ["サリ"]
    # 平假名名后接平假名助词 / 称呼: 去掉助词再看
    assert given_name_tokens(["星野はるか"], "はるかは駅で待つ。") == ["はるか"]
    assert given_name_tokens(["星野はるか"], "「はるかちゃん」と呼ぶ。") == ["はるか"]
    # 前面是汉字 (姓的一部分 / 别的词): 不算单独写出的名
    assert given_name_tokens(["星野はるか"], "星野はるかは駅で待つ。") == []
    # 不是演员写法结尾的假名词照旧不收
    assert given_name_tokens(["星野はるか"], "みかんは甘い。") == []
    # 别名里混着称呼: 结尾是普通词, 不是名
    assert given_name_tokens(["個撮ナンパ#…黒ギャル"], "素敵!ギャルが来た。") == []


def test_given_name_token_drops_a_leading_particle() -> None:
    """GVH-435 型: 「元モデルのひかるの」整串是平假名, 演员读音别名「こんのひかる」以「のひかる」结尾; 名是「ひかる」(「紺野ひかる」里前面是汉字)."""
    names = ["紺野ひかる", "こんのひかる"]
    assert given_name_tokens(names, "元モデルのひかるの美脚。") == ["ひかる"]


@pytest.mark.parametrize(
    ("alias", "text", "expected"),
    [
        ("めるちゃん", "このビデオはちゃんと約束を守って撮影した。", []),  # 「ちゃんと」这个词, 不是别名的结尾
        ("ちーちゃん", "大好きなちゃんねる。", []),
    ],
)
def test_honorific_at_the_end_of_an_alias_is_not_a_given_name(alias: str, text: str, expected: list[str]) -> None:
    assert given_name_tokens([alias], text) == expected
    # 名本身以「の」开头: 「のぞみ」在「希崎のぞみ」里前面是汉字, 胜过去掉「の」的「ぞみ」
    assert given_name_tokens(["希崎のぞみ", "きさきのぞみ"], "モデルのぞみは笑う。") == ["のぞみ"]


@pytest.mark.parametrize(
    ("name", "text", "expected"),
    [
        ("武田エレナ", "配属されたレナは笑う。", []),  # 从「エレナ」中间切开的不是名
        ("エレナ", "配属されたレナは笑う。", []),
        ("武田エレナ", "配属されたエレナは笑う。", ["エレナ"]),
        ("たけだれな", "「れな」と呼ぶ。", ["れな"]),
    ],
)
def test_given_name_token_does_not_cut_a_name_in_half(name: str, text: str, expected: list[str]) -> None:
    assert given_name_tokens([name], text) == expected


@pytest.mark.parametrize(
    ("names", "text", "expected"),
    [
        (["木下ひまり"], "久々に会ったひまりは笑う。", ["ひまり"]),
        (["木下 ひまり"], "優しいひまりからは返事がない。", ["ひまり"]),
        (["月野ゆりーな"], "妻ゆりーなは笑う。", ["ゆりーな"]),
        (["茜麻衣子", "あかねまいこ"], "恥じらいのまいこちゃん。", ["まいこ"]),
        (["茜麻衣子", "あかねまいこ"], "恥じらいのまいこは笑う。", []),  # 只有读音可依, 又没跟着称呼
        (["森ゆず"], "お嬢様系のゆずちゃん。", ["ゆず"]),
        (["もりゆず"], "お嬢様系のゆずちゃん。", []),
        (["星ともかちゃん"], "嫁のともかと暮らす。", ["ともか"]),
        (["桃ちゃん"], "隣のみれいちゃんは笑う。", []),
        (["あいなきらり"], "そんなきらりちゃんは笑う。", ["きらり"]),  # 不把前面的「な」吞进来
        (["綾野かな", "あやのかな"], "嫁のかなさんは笑う。", ["かな"]),
        (["あおいれな"], "可愛いれなさんは笑う。", []),  # 只有读音可依, 分不清是不是「可愛い」的「い」
        (["あおいれな"], "今回はあおいれなさんと、可愛いれなさん。", []),  # 写的是整个读音, 不取尾巴
        (["すずねきょうか"], "三年生のきょうかちゃん。", ["きょうか"]),
        (["あかねまいこ"], "担任のまいこ先生。", ["まいこ"]),
        (["丘えりな", "えり"], "妻・えりなに会う。", ["えりな"]),  # 短别名不把长的名切断
        (["木下ひまり"], "木下ひまりは笑う。", []),  # 只跟着姓出现: 整名自己会保护
        (["橋みつき"], "腕にしがみつき、ささやかに笑う。", []),
        ([], "優しいひまり。", []),
        (["木下ひまり"], "", []),
    ],
)
def test_own_given_names(names: list[str], text: str, expected: list[str]) -> None:
    assert own_given_names(names, text) == expected


def test_film_terms_leaves_out_a_maker_listed_as_director() -> None:
    """来源把片商名填进导演栏: 不当人名保护, 照片商名换写; 真导演照旧."""
    assert film_terms(["香坂紗梨"], ["溜池ゴロー", "山田一郎"], [], [], PLOT)[0] == ["香坂紗梨", "山田一郎"]


def test_film_terms_marks_the_given_name_required() -> None:
    required, optional, _ = film_terms(["香坂紗梨"], [], ["こうさかさり"], [], PLOT)
    assert required == ["さり", "香坂紗梨"]
    assert optional == ["こうさかさり"]  # 長い読みは従来どおり可省略の別名


@pytest.mark.asyncio
async def test_lower_or_equal_rank_cache_does_not_overwrite_existing_translation(
    repo: Repository, resource_store: ResourceStore, cache: TranslationCache
) -> None:
    model = CountingModel("不应调用")
    translator = LLMTranslator(model.model(), cache, rate_limit=1000)
    await _seed(cache, _sent(), CACHED, BASIS_INFERRED)

    meta, failed = await _run(repo, resource_store, translator)

    assert meta.plot == STORED and failed == [] and model.calls == 0


@pytest.mark.asyncio
async def test_kept_existing_translation_is_cleaned_of_promo_boilerplate(
    repo: Repository, resource_store: ResourceStore, cache: TranslationCache
) -> None:
    """沿用库里的译文时同样去掉宣传套话: 清理规则改过后, 旧译文里还留着的年龄声明不能因为「原文没变」留下."""
    model = CountingModel("不应调用")
    translator = LLMTranslator(model.model(), cache, rate_limit=1000)
    await _seed(cache, _sent(), CACHED, BASIS_INFERRED)

    meta, failed = await _run(
        repo, resource_store, translator, existing_plot=f"{STORED}\n\n※本作品中没有未满18岁的演员。"
    )

    assert meta.plot == STORED and failed == [] and model.calls == 0


@pytest.mark.asyncio
@pytest.mark.parametrize(
    ("record_time", "expected"),
    [
        # 缓存里同级的译文比库里译文的记录新 (库里译文之后这份原文又译过, 如调模型的离线重算写回的): 照旧采用,
        # 重算 (缓存里没有、重译) 与之后的采用结论一样.
        ("2020-01-01T00:00:00+00:00", CACHED_RESTORED),
        # 记录更新或时间不详: 同级不覆盖.
        ("2999-01-01T00:00:00+00:00", STORED),
        (None, STORED),
        ("不是时间", STORED),
    ],
)
async def test_equal_rank_cache_newer_than_the_stored_record_is_adopted(
    repo: Repository,
    resource_store: ResourceStore,
    cache: TranslationCache,
    record_time: str | None,
    expected: str,
) -> None:
    model = CountingModel("不应调用")
    translator = LLMTranslator(model.model(), cache, rate_limit=1000)
    await _seed(cache, _sent(), CACHED, BASIS_OBSERVED)
    prior = {("plot", "other"): PriorTranslation(STORED, "m", record_time, BASIS_OBSERVED)}
    from amane.handlers.scrape import _plot_records

    with prior_translations(prior):
        meta, _ = await _run(repo, resource_store, translator, plot_records=_plot_records(prior))

    assert meta.plot == expected and model.calls == 0


@pytest.mark.asyncio
async def test_higher_rank_cache_still_replaces_existing_translation(
    repo: Repository, resource_store: ResourceStore, cache: TranslationCache
) -> None:
    translator = LLMTranslator(CountingModel("x").model(), cache, rate_limit=1000)
    await _seed(cache, _sent(), CACHED, BASIS_OBSERVED)

    meta, _ = await _run(repo, resource_store, translator)

    assert meta.plot == CACHED_RESTORED


@pytest.mark.asyncio
async def test_changed_original_does_not_keep_existing_translation(
    repo: Repository, resource_store: ResourceStore, cache: TranslationCache
) -> None:
    translator = LLMTranslator(CountingModel("x").model(), cache, rate_limit=1000)
    await _seed(cache, _sent(), CACHED, BASIS_INFERRED)

    meta, _ = await _run(repo, resource_store, translator, source_plot="以前の原文。")

    assert meta.plot == CACHED_RESTORED


@pytest.mark.asyncio
async def test_existing_translation_from_old_nfo_is_never_kept(
    repo: Repository, resource_store: ResourceStore, cache: TranslationCache
) -> None:
    translator = LLMTranslator(CountingModel("x").model(), cache, rate_limit=1000)
    await _seed(cache, _sent(), CACHED, BASIS_INFERRED)

    meta, _ = await _run(repo, resource_store, translator, plot_source="local_nfo")

    assert meta.plot == CACHED_RESTORED


@pytest.mark.asyncio
async def test_existing_translation_missing_a_required_name_is_not_kept(
    repo: Repository, resource_store: ResourceStore, cache: TranslationCache
) -> None:
    translator = LLMTranslator(CountingModel("x").model(), cache, rate_limit=1000)
    await _seed(cache, _sent(), CACHED, BASIS_INFERRED)

    meta, _ = await _run(
        repo, resource_store, translator, existing_plot="与她『私通』一起出门。在车站前碰头, 一直待到傍晚。"
    )

    assert meta.plot == CACHED_RESTORED


@pytest.mark.asyncio
async def test_second_layer_record_rank_decides_against_inferred_cache(
    repo: Repository, resource_store: ResourceStore, cache: TranslationCache
) -> None:
    """库里译文有真实调用的记录 (observed), 缓存里只有推断来历的旧行: 保留库里的; 第二层没有记录 (最低档) 时同级也保留."""
    translator = LLMTranslator(CountingModel("x").model(), cache, rate_limit=1000)
    await _seed(cache, _sent(), CACHED, BASIS_INFERRED)
    prior = {("plot", "other"): PriorTranslation(STORED, "m", None, BASIS_OBSERVED)}
    from amane.handlers.scrape import _existing_plot_rank, _plot_records

    records = _plot_records(prior)
    assert _existing_plot_rank(records, STORED, "current") == basis_rank(BASIS_OBSERVED)
    assert _existing_plot_rank({}, STORED, "current") == basis_rank(None)
    with prior_translations(prior):
        meta, _ = await _run(repo, resource_store, translator, plot_records=records)
    assert meta.plot == STORED


def test_existing_rank_only_counts_records_that_describe_the_stored_plot() -> None:
    """别的原文 / 别的译文的记录等级不算: 只认输出就是库里简介、或输入就是当前原文的那条."""
    from amane.handlers.scrape import _existing_plot_rank

    unrelated = {"old-input": PriorTranslation("另一份旧译文。", "m", None, BASIS_OBSERVED)}
    assert _existing_plot_rank(unrelated, STORED, "current") == basis_rank(None)
    same_input = {"current": PriorTranslation("不同的输出。", "m", None, BASIS_OBSERVED)}
    assert _existing_plot_rank(same_input, STORED, "current") == basis_rank(BASIS_OBSERVED)
    placeholder = {"x": PriorTranslation("与她『⟦T1⟧』。", "m", None, BASIS_OBSERVED)}
    assert _existing_plot_rank(
        placeholder, "与她『さり』。", "current", lambda t: t.replace("⟦T1⟧", "さり")
    ) == basis_rank(BASIS_OBSERVED)


@pytest.mark.asyncio
async def test_unchanged_original_is_judged_by_the_source_site_not_other_snapshots(
    repo: Repository, resource_store: ResourceStore, cache: TranslationCache
) -> None:
    """库里简介来源站的原文变了: 别的站 (或旧 NFO) 快照里仍有同样的原文也不算「原文没变」, 不保留库里的译文."""
    translator = LLMTranslator(CountingModel("x").model(), cache, rate_limit=1000)
    await _seed(cache, _sent(), CACHED, BASIS_INFERRED)

    meta, _ = await _run(repo, resource_store, translator, prior_plots=(PLOT,), source_plot="来源站的另一份原文。")

    assert meta.plot == CACHED_RESTORED


@pytest.mark.asyncio
async def test_second_layer_record_of_the_current_input_counts_as_unchanged(
    repo: Repository, resource_store: ResourceStore, cache: TranslationCache
) -> None:
    """来源站快照里没有原文 (说不清), 但第二层记着当前原文 (送翻译写法的哈希) 译过: 算原文没变."""
    import hashlib

    translator = LLMTranslator(CountingModel("x").model(), cache, rate_limit=1000)
    await _seed(cache, _sent(), CACHED, BASIS_INFERRED)
    digest = hashlib.sha256(_sent().strip().encode("utf-8")).hexdigest()
    records = {digest: PriorTranslation(STORED, "m", None, BASIS_OBSERVED)}

    with prior_translations({("plot", digest): records[digest]}):
        meta, _ = await _run(repo, resource_store, translator, source_plot=None, plot_records=records)

    assert meta.plot == STORED


def test_prior_and_source_plots_ignore_the_old_nfo() -> None:
    from types import SimpleNamespace

    from amane.handlers.scrape import _prior_plots, _source_had_boilerplate, _source_plot

    prior = SimpleNamespace(
        raw={"local_nfo": {"plot": "旧 NFO 的简介。"}, "dmm": {"plot": "原文。"}},
        field_sources={"plot": "dmm"},
    )
    assert _prior_plots(prior) == ["原文。"]  # type: ignore[arg-type]
    assert _source_plot(prior) == "原文。"  # type: ignore[arg-type]
    nfo = SimpleNamespace(raw=prior.raw, field_sources={"plot": "local_nfo"})
    assert _source_plot(nfo) is None  # type: ignore[arg-type]
    # 来源站快照里有宣传套话: 库里的译文可能是按没去套话的原文译的, 不能凭去完套话后相同就算「原文没变」.
    boxed = SimpleNamespace(raw={"dmm": {"plot": "原文。\n特集\n某某ストアはこちら！"}}, field_sources={"plot": "dmm"})
    assert _source_plot(boxed) is None  # type: ignore[arg-type]
    # 旧译文行可能是按带套话的原文译的: 两种写法都列出; 库里的译文也就不能当基线.
    assert _prior_plots(boxed) == ["原文。\n特集\n某某ストアはこちら！", "原文。"]  # type: ignore[arg-type]
    assert _source_had_boilerplate(boxed)  # type: ignore[arg-type]
    assert not _source_had_boilerplate(prior)  # type: ignore[arg-type]
    assert not _source_had_boilerplate(nfo)  # type: ignore[arg-type]
    assert not _source_had_boilerplate(None)


@pytest.mark.asyncio
@pytest.mark.parametrize(
    ("unmask_blocked", "expected_needs_model"),
    [
        # 这次打码还原被离线闸门拦下: 在线会先还原再译, 带打码的旧译文不采用, 记「需要模型」.
        (True, True),
        # (fork) 打码还原没被拦 (沿用留存的答复 / 不问模型): 在线也只会得到同样带打码的原文与这份译文, 离线照样采用, 两边一致.
        (False, False),
    ],
)
async def test_offline_cached_translation_that_still_carries_the_mask(
    repo: Repository,
    resource_store: ResourceStore,
    cache: TranslationCache,
    unmask_blocked: bool,
    expected_needs_model: bool,
) -> None:
    masked = "友人の●●と出かける。駅前で待ち合わせた。"
    cached = "与朋友的●●一起出门。在车站前碰头。"
    translator = LLMTranslator(CountingModel("x").model(), cache, rate_limit=1000)
    await _seed(cache, masked, cached, BASIS_INFERRED)
    gate = offline.OfflineGate()
    if unmask_blocked:
        gate.note("adjudicate:unmask")

    with offline.offline_gate(gate):
        meta, failed = await _run(
            repo,
            resource_store,
            translator,
            plot=masked,
            prior_plots=(masked,),
            source_plot=masked,
            existing_plot=None,
            plot_source=None,
        )

    if expected_needs_model:
        assert meta.plot == masked and failed == [str(MetadataField.PLOT)]
        assert f"translate:{MetadataField.PLOT}" in gate.needs_model
    else:
        assert meta.plot == cached and failed == []
        assert gate.needs_model == []


@pytest.mark.asyncio
async def test_offline_cached_translation_without_the_mask_is_adopted(
    repo: Repository, resource_store: ResourceStore, cache: TranslationCache
) -> None:
    masked = "友人の●●と出かける。駅前で待ち合わせた。"
    translator = LLMTranslator(CountingModel("x").model(), cache, rate_limit=1000)
    await _seed(cache, masked, "与朋友的孩子一起出门。在车站前碰头。", BASIS_INFERRED)

    with offline.offline_gate(offline.OfflineGate()) as gate:
        meta, failed = await _run(
            repo,
            resource_store,
            translator,
            plot=masked,
            prior_plots=(masked,),
            source_plot=masked,
            existing_plot=None,
            plot_source=None,
        )

    assert meta.plot == "与朋友的孩子一起出门。在车站前碰头。" and failed == [] and gate.needs_model == []


@pytest.mark.asyncio
async def test_stored_translation_minus_boilerplate_is_adopted_without_the_model(
    repo: Repository, resource_store: ResourceStore, cache: TranslationCache
) -> None:
    """(fork) 译文缓存键因原文去套话而失效、库里译文只是结尾带套话 (KNMB-015 / FTHTD-066): 去套话是确定性的处理, 直接采用, 不调模型 (离线也不算「需要模型」);
    去完是空的才走翻译."""
    model = CountingModel("不应调用")
    translator = LLMTranslator(model.model(), cache, rate_limit=1000)

    meta, failed = await _run(
        repo,
        resource_store,
        translator,
        existing_plot=f"{STORED}\n\n※本作品中所有出演者均年满18岁。",
        plot_source="dmm",
    )
    assert meta.plot == STORED and failed == [] and model.calls == 0

    # 来自旧 NFO 的库内译文不顶替 (旧 NFO 不是可信来源), 照旧走翻译
    model = CountingModel(CACHED_RESTORED)
    translator = LLMTranslator(model.model(), cache, rate_limit=1000)
    meta, _ = await _run(
        repo,
        resource_store,
        translator,
        existing_plot=f"{STORED}\n\n※本作品中所有出演者均年满18岁。",
        plot_source="local_nfo",
    )
    assert model.calls >= 1


OLD_PLOT = PLOT.replace("駅前", "駅裏")
"""(fork) 打码还原改正前的写法."""


def _old_record() -> dict[str, PriorTranslation]:
    """库里译文的记录: 送翻译的是改正前的文本."""
    sha = hashlib.sha256(_sent(OLD_PLOT).encode("utf-8")).hexdigest()
    return {sha: PriorTranslation(STORED, "m", None, BASIS_INFERRED)}


@pytest.mark.asyncio
@pytest.mark.parametrize(("voided", "expected"), [((), STORED), ((OLD_PLOT,), CACHED_RESTORED)])
async def test_translation_of_a_voided_restore_is_not_kept(
    repo: Repository,
    resource_store: ResourceStore,
    cache: TranslationCache,
    voided: tuple[str, ...],
    expected: str,
) -> None:
    translator = LLMTranslator(CountingModel("x").model(), cache, rate_limit=1000)
    await _seed(cache, _sent(), CACHED, BASIS_INFERRED)
    meta, failed = await _run(repo, resource_store, translator, plot_records=_old_record(), voided_plots=voided)
    assert meta.plot == expected and failed == []


@pytest.mark.asyncio
async def test_voided_plots_include_the_current_unmask_record(
    repo: Repository, resource_store: ResourceStore, cache: TranslationCache
) -> None:
    """翻译在写还原记录之前: 规则刚改过的第一次采用, 旧还原结果还是现行记录."""
    stored = await repo.upsert_metadata(number="TST-001", plot=STORED)
    assert stored.id is not None
    record = FieldUnmask(field=MetadataField.PLOT, original=PLOT, restored=OLD_PLOT, spans=[])
    await repo.record_unmask(stored.id, [record])
    voided = await _handler(repo, resource_store)._voided_plots(stored)
    assert voided == [OLD_PLOT]

    translator = LLMTranslator(CountingModel("x").model(), cache, rate_limit=1000)
    await _seed(cache, _sent(), CACHED, BASIS_INFERRED)
    meta, failed = await _run(repo, resource_store, translator, plot_records=_old_record(), voided_plots=tuple(voided))
    assert meta.plot == CACHED_RESTORED and failed == []


@pytest.mark.asyncio
@pytest.mark.parametrize(("voided", "compared"), [((), STORED), ((OLD_PLOT,), None)])
async def test_retry_does_not_weigh_the_voided_translation(
    repo: Repository,
    resource_store: ResourceStore,
    cache: TranslationCache,
    monkeypatch: pytest.MonkeyPatch,
    voided: tuple[str, ...],
    compared: str | None,
) -> None:
    """排队重试时作废文本的旧译不参加比较, 否则会被选回并记成现在这份文本的译文."""
    seen: list[str | None] = []

    async def weigh(
        _self: ScrapeHandler,
        _translator: object,
        _plot: str,
        translated: str,
        existing: str | None,
        *_: object,
        **__: object,
    ) -> str:
        seen.append(existing)
        return translated

    monkeypatch.setattr(ScrapeHandler, "_weigh_translation", weigh)
    translator = LLMTranslator(CountingModel(CACHED).model(), cache, rate_limit=1000)
    meta, _ = await _run(repo, resource_store, translator, plot_records=_old_record(), voided_plots=voided, retried=1)
    assert seen == [compared] and meta.plot == CACHED_RESTORED


@pytest.mark.asyncio
async def test_offline_without_a_new_translation_reports_needs_model(
    repo: Repository, resource_store: ResourceStore, cache: TranslationCache
) -> None:
    translator = LLMTranslator(CountingModel("x").model(), cache, rate_limit=1000)
    with offline.offline_gate(offline.OfflineGate()) as gate:
        meta, failed = await _run(
            repo, resource_store, translator, plot_records=_old_record(), voided_plots=(OLD_PLOT,)
        )
    # 不沿用作废的旧译: 这一步留原文、记「需要模型」, 库里的中文由 ``handle`` 保住 (见 test_offline_adopt_fixes)
    assert meta.plot == PLOT and failed == [str(MetadataField.PLOT)]
    assert f"translate:{MetadataField.PLOT}" in gate.needs_model


@pytest.mark.asyncio
@pytest.mark.parametrize(
    ("existing", "recorded", "kept"),
    [
        (STORED, PLOT, True),
        ("与她『さり』一起出门。在车站前碰头, 一直待到 25 点。", PLOT, False),  # 译后检查不过: 照旧重译
        (STORED, "別の原文。", False),  # 记录是另一份原文的 (原文变了): 照旧重译
    ],
)
async def test_term_table_growth_does_not_retranslate(
    repo: Repository,
    resource_store: ResourceStore,
    cache: TranslationCache,
    existing: str,
    recorded: str,
    kept: bool,
) -> None:
    """(fork, A-04) 术语表多了名字, 送翻译的写法变了、缓存查不到: 原文没变、旧译文过得了检查就保留."""
    model = CountingModel("与她『⟦T1⟧』一起出门, 在车站前碰头, 一直待到傍晚。")
    translator = LLMTranslator(model.model(), cache, rate_limit=1000)
    key = hashlib.sha256(recorded.encode("utf-8")).hexdigest()  # 旧术语表没换占位符时的写法
    record = PriorTranslation(output=CACHED_RESTORED, model="m", basis=BASIS_OBSERVED, translated_at=None)

    meta, _ = await _run(repo, resource_store, translator, existing_plot=existing, plot_records={key: record})

    assert (model.calls == 0 and meta.plot == existing) is kept


@pytest.mark.asyncio
@pytest.mark.parametrize(
    ("actor", "plot", "sent_before", "existing", "kept"),
    [
        # 两处名字译文都保住: 按以前的写法认出记录, 保留
        (
            "りん",
            "町田がりんを襲い、りんは泣いた。",
            "町田がりんを襲い、⟦T1⟧は泣いた。",
            "町田袭击了りん, りん哭了。",
            True,
        ),
        ("ゆり", "名前はゆり。", "名前はゆり。", "她名叫百合。", False),  # 现在查得出名丢了: 重译
    ],
)
async def test_name_after_kanji_and_particle_keeps_only_translations_that_kept_it(
    repo: Repository,
    resource_store: ResourceStore,
    cache: TranslationCache,
    actor: str,
    plot: str,
    sent_before: str,
    existing: str,
    kept: bool,
) -> None:
    """(fork, A-04) 汉字加助词后的名现在换占位符, 按以前的写法记的记录走整条保留路径."""
    model = CountingModel("她名叫⟦T1⟧。")
    translator = LLMTranslator(model.model(), cache, rate_limit=1000)
    key = hashlib.sha256(sent_before.encode("utf-8")).hexdigest()
    record = PriorTranslation(output=existing, model="m", basis=BASIS_OBSERVED, translated_at=None)

    meta, _ = await _run(
        repo,
        resource_store,
        translator,
        plot=plot,
        actor=actor,
        prior_plots=(plot,),
        source_plot=plot,
        existing_plot=existing,
        plot_records={key: record},
    )

    assert (model.calls == 0 and meta.plot == existing) is kept


@pytest.mark.asyncio
@pytest.mark.parametrize(
    ("existing", "source_plot", "kept"),
    [
        (CACHED_RESTORED, PLOT, True),
        (STORED, PLOT, False),  # (fork, Q570) 缓存按原文命中, 用缓存那份 (与术语表没变时一样); 存量由一次性迁移钉住
        ("与她『さり』一起出门。在车站前碰头, 一直待到 25 点。", PLOT, False),  # 译后检查不过
        (STORED, None, False),  # 说不清原文变没变: 缓存行不分片, 不认
    ],
)
async def test_term_table_growth_with_only_a_cache_row(
    repo: Repository,
    resource_store: ResourceStore,
    cache: TranslationCache,
    existing: str,
    source_plot: str | None,
    kept: bool,
) -> None:
    """(fork, A-04) 第二层没有记录、缓存里只有旧写法那一行: 同样保留."""
    model = CountingModel("与她『⟦T1⟧』一起出门, 在车站前碰头, 一直待到傍晚。")
    translator = LLMTranslator(model.model(), cache, rate_limit=1000)
    await _seed(cache, PLOT, CACHED_RESTORED, BASIS_OBSERVED)

    meta, _ = await _run(repo, resource_store, translator, existing_plot=existing, source_plot=source_plot)

    assert (model.calls == 0 and meta.plot == existing) is kept
    assert model.calls == 0  # 缓存按原文认得到, 哪种情况都不重新问模型


@pytest.mark.asyncio
async def test_translation_missing_an_angle_word_is_not_kept(
    repo: Repository, resource_store: ResourceStore, cache: TranslationCache
) -> None:
    """(fork, Q528) 记录里有 <Das>、库里那份缺了: 按缓存重新取."""
    model = CountingModel("不应调用")
    translator = LLMTranslator(model.model(), cache, rate_limit=1000)
    output = CACHED + "<Das>"
    await _seed(cache, _sent(), output, BASIS_OBSERVED)
    key = hashlib.sha256(_sent().strip().encode("utf-8")).hexdigest()
    record = PriorTranslation(output=output, model="m", basis=BASIS_OBSERVED, translated_at=None)

    meta, _ = await _run(repo, resource_store, translator, existing_plot=CACHED_RESTORED, plot_records={key: record})

    assert meta.plot == CACHED_RESTORED + "<Das>" and model.calls == 0


@pytest.mark.asyncio
@pytest.mark.parametrize("existing", [STORED, CACHED_RESTORED])
async def test_old_form_record_counts_when_source_snapshot_is_unknown(
    repo: Repository, resource_store: ResourceStore, cache: TranslationCache, existing: str
) -> None:
    """(fork, A-04) 来源快照对不上原文 (带宣传套话、打码还原): 旧写法的记录照样证明这份原文译过."""
    model = CountingModel("与她『⟦T1⟧』一起出门, 在车站前碰头, 一直待到傍晚。")
    translator = LLMTranslator(model.model(), cache, rate_limit=1000)
    key = hashlib.sha256(PLOT.encode("utf-8")).hexdigest()
    record = PriorTranslation(output=CACHED_RESTORED, model="m", basis=BASIS_OBSERVED, translated_at=None)

    meta, _ = await _run(
        repo, resource_store, translator, existing_plot=existing, source_plot=None, plot_records={key: record}
    )

    assert model.calls == 0 and meta.plot == existing

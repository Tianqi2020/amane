"""冲突审核尽量不转人工: 简介单独成组与拒答规则、演员固定规则、多数站的值、与 NFO 一致的站点."""

import json
from collections.abc import Collection, Mapping

import pytest
from pydantic_ai.messages import ModelMessage, ModelRequest, ModelResponse, TextPart, UserPromptPart
from pydantic_ai.models.function import AgentInfo, FunctionModel

from amane.aggregate.models import AggregatedMetadata
from amane.aggregate.reconcile import (
    FieldComparison,
    compare_field,
    majority_value,
    split_sites_by_nfo,
)
from amane.db.models import NfoReviewChoice, NfoReviewStatus
from amane.db.repository import Repository
from amane.enums import MetadataField
from amane.handlers.conflict_rules import apply_conflict_rules
from amane.handlers.legacy_nfo import apply_import, chosen_value
from amane.llm.adjudicator import PLOT_REFUSAL_REASON, Choice, LLMAdjudicator, Ruling, is_refusal

F = MetadataField

PLOT = compare_field(F.PLOT, "中文简介", "日本語あらすじ", {"dmm": "日本語あらすじ"})
TAGS = compare_field(F.TAGS, ["巨乳"], ["巨乳", "单体作品"])
STUDIO = compare_field(
    F.STUDIO,
    "MBM",
    "バミューダ",
    {
        "dmm": "バミューダ",
        "r18dev:zh_cn": "プレステージ",
        "r18dev:jp": "プレステージ",
        "javlibrary": "プレステージ",
        "javbus": "プレステージ",
    },
)


def _answer(*rulings: dict[str, object]) -> str:
    return json.dumps({"rulings": list(rulings)}, ensure_ascii=False)


def _model(replies: Mapping[str, str | Exception]) -> tuple[FunctionModel, list[str]]:
    """按请求里出现的字段名 (``字段 plot`` / 其它) 选答复; 返回 (模型, 各次请求的用户提示)."""
    seen: list[str] = []

    def respond(messages: list[ModelMessage], info: AgentInfo) -> ModelResponse:
        request = messages[0]
        assert isinstance(request, ModelRequest)
        user = "".join(str(p.content) for p in request.parts if isinstance(p, UserPromptPart))
        seen.append(user)
        key = "plot" if "字段 plot" in user else "rest"
        reply = replies[key]
        if isinstance(reply, Exception):
            raise reply
        return ModelResponse(parts=[TextPart(reply)])

    return FunctionModel(respond), seen


@pytest.mark.parametrize(
    ("text", "expected"),
    [
        ("I won't evaluate or curate this synopsis because it sexualizes characters", True),
        ("I can't help with this", True),
        ("I'm unable to assess this.", True),
        ("我无法评估这段简介", True),
        ("证据不足, 无法判断哪一个正确", False),
        ("nfo 是 online 的译文", False),
        ("", False),
        (None, False),
    ],
)
def test_is_refusal(text: str | None, expected: bool) -> None:
    assert is_refusal(text) is expected


@pytest.mark.asyncio
async def test_plot_is_its_own_request_and_does_not_drag_other_fields() -> None:
    """简介单独一次请求; 它被拒答, 其它字段的答复照常采用."""
    model, seen = _model(
        {
            "rest": _answer({"field": "tags", "choice": "union", "confidence": 0.9, "reason": "合并"}),
            "plot": _answer(
                {"field": "plot", "choice": "undecided", "confidence": 0, "reason": "I won't evaluate this synopsis"}
            ),
        }
    )

    rulings = await LLMAdjudicator(model, rate_limit=100).try_adjudicate("ABC-123", [TAGS, PLOT])

    assert rulings is not None
    assert len(seen) == 2
    assert "字段 plot" not in seen[0] and "字段 tags" in seen[0]
    assert "字段 plot" in seen[1] and "字段 tags" not in seen[1]
    assert rulings[F.TAGS].choice is Choice.UNION
    plot = rulings[F.PLOT]
    assert (plot.choice, plot.rule, plot.reason) == (Choice.NFO, True, PLOT_REFUSAL_REASON)


@pytest.mark.asyncio
@pytest.mark.parametrize("plot_reply", ["I'm sorry, I can't discuss this content.", "not json at all", "{broken"])
async def test_plot_refusal_or_unparsable_keeps_nfo_plot_by_rule(plot_reply: str) -> None:
    model, _ = _model({"rest": _answer({"field": "tags", "choice": "nfo", "confidence": 0.9}), "plot": plot_reply})

    rulings = await LLMAdjudicator(model, rate_limit=100).try_adjudicate("ABC-123", [TAGS, PLOT])

    assert rulings is not None
    assert rulings[F.PLOT].rule and rulings[F.PLOT].choice is Choice.NFO


@pytest.mark.asyncio
async def test_other_group_unparsable_only_that_group_is_undecided() -> None:
    model, _ = _model(
        {"rest": "非 JSON 的回答", "plot": _answer({"field": "plot", "choice": "online", "confidence": 0.9})}
    )

    rulings = await LLMAdjudicator(model, rate_limit=100).try_adjudicate("ABC-123", [TAGS, PLOT])

    assert rulings is not None
    assert rulings[F.TAGS].choice is Choice.UNDECIDED and not rulings[F.TAGS].rule
    assert rulings[F.PLOT].choice is Choice.ONLINE


@pytest.mark.asyncio
async def test_request_failure_of_every_group_is_none_but_one_group_is_not() -> None:
    boom = RuntimeError("down")
    all_down, _ = _model({"rest": boom, "plot": boom})
    assert await LLMAdjudicator(all_down, rate_limit=100).try_adjudicate("ABC-123", [TAGS, PLOT]) is None

    # 简介组请求失败不是拒答: 不套规则, 判无法判断 (仍是未判定记录, 可再重试).
    plot_down, _ = _model({"rest": _answer({"field": "tags", "choice": "nfo", "confidence": 0.9}), "plot": boom})
    rulings = await LLMAdjudicator(plot_down, rate_limit=100).try_adjudicate("ABC-123", [TAGS, PLOT])
    assert rulings is not None
    assert rulings[F.TAGS].choice is Choice.NFO
    assert rulings[F.PLOT].choice is Choice.UNDECIDED and not rulings[F.PLOT].rule and rulings[F.PLOT].reason == ""


@pytest.mark.asyncio
async def test_majority_option_is_offered_and_only_when_present() -> None:
    assert STUDIO.majority == "プレステージ"
    model, seen = _model(
        {"rest": _answer({"field": "studio", "choice": "majority", "confidence": 0.9, "reason": "多数站"}), "plot": ""}
    )

    rulings = await LLMAdjudicator(model, rate_limit=100).try_adjudicate("AEG-003", [STUDIO])

    assert "majority: プレステージ" in seen[0]
    assert rulings is not None and rulings[F.STUDIO].choice is Choice.MAJORITY
    # 没有多数站的值时选 majority 无效.
    model2, _ = _model({"rest": _answer({"field": "tags", "choice": "majority", "confidence": 0.9}), "plot": ""})
    rulings2 = await LLMAdjudicator(model2, rate_limit=100).try_adjudicate("AEG-003", [TAGS])
    assert rulings2 is not None and rulings2[F.TAGS].choice is Choice.UNDECIDED


def test_majority_value_rules() -> None:
    nfo, online = "MBM", "バミューダ"
    ev = {"dmm": "バミューダ", "r18dev:zh_cn": "プレステージ", "r18dev:jp": "プレステージ", "javbus": "プレステージ"}
    # r18dev 两个语言快照只算一票: dmm / r18dev / javbus 三站里 プレステージ 两票 (r18dev, javbus) 对一票.
    assert majority_value(F.STUDIO, nfo, online, ev) == "プレステージ"
    # 只有一个站点给出: 不算多数.
    assert (
        majority_value(
            F.STUDIO, nfo, online, {"dmm": "バミューダ", "r18dev:jp": "プレステージ", "r18dev:zh_cn": "プレステージ"}
        )
        is None
    )
    # 平局不算多数.
    assert majority_value(F.STUDIO, nfo, online, {"a": "甲", "b": "甲", "c": "乙", "d": "乙"}) is None
    # 与聚合取值一致时没有额外选项.
    assert majority_value(F.STUDIO, nfo, "プレステージ", ev) is None
    # 列表字段与标题不提供.
    assert majority_value(F.TITLE, "x", "y", {"a": "z", "b": "z"}) is None


def test_majority_choice_writes_value_and_source() -> None:
    meta = AggregatedMetadata(number="AEG-003", studio="バミューダ", field_sources={"studio": "dmm"})

    outcome = apply_import(
        meta, [STUDIO], {F.STUDIO: Ruling(choice=Choice.MAJORITY, confidence=0.9, reason="多数站")}, min_confidence=0.5
    )

    assert meta.studio == "プレステージ"
    assert meta.field_sources["studio"] == "r18dev"
    [review] = outcome.reviews
    assert (review.status, review.choice, review.confidence) == (NfoReviewStatus.LLM, NfoReviewChoice.CUSTOM, 0.9)
    assert F.STUDIO in outcome.locked
    assert chosen_value(NfoReviewChoice.CUSTOM, "MBM", "バミューダ", STUDIO.majority) == "プレステージ"
    with pytest.raises(ValueError, match="no candidate"):
        chosen_value(NfoReviewChoice.CUSTOM, "MBM", "バミューダ")


def test_rule_ruling_is_decided_without_confidence_and_locks() -> None:
    meta = AggregatedMetadata(number="ABC-123", plot="日本語あらすじ")
    rule = Ruling(choice=Choice.NFO, confidence=1.0, reason=PLOT_REFUSAL_REASON, rule=True)

    outcome = apply_import(meta, [PLOT], {F.PLOT: rule}, min_confidence=0.99)

    assert meta.plot == "中文简介" and meta.field_sources["plot"] == "local_nfo"
    [review] = outcome.reviews
    assert review.status is NfoReviewStatus.LLM and review.choice is NfoReviewChoice.NFO
    assert review.confidence is None and review.reason == PLOT_REFUSAL_REASON
    assert outcome.locked == {F.PLOT}


# --- 演员固定规则 ---


def _ids(table: Mapping[str, int]):
    async def lookup(names: Collection[str]) -> Mapping[str, int]:
        return {n: table[n] for n in names if n in table}

    return lookup


def _actors(nfo: list[str], online: list[str], evidence: dict[str, list[str]]) -> FieldComparison:
    return compare_field(F.ACTORS, nfo, online, evidence)  # type: ignore[arg-type]


@pytest.mark.asyncio
async def test_actors_alias_same_person_keeps_nfo() -> None:
    c = _actors(
        ["永井みひな", "甲"], ["あずみひな", "甲"], {"javlibrary": ["あずみひな", "甲"], "javbus": ["あずみひな", "甲"]}
    )

    decided, rest = await apply_conflict_rules([c], _ids({"永井みひな": 27, "あずみひな": 27}))

    assert rest == []
    ruling = decided[F.ACTORS]
    assert ruling.choice is Choice.NFO and ruling.rule
    assert "永井みひな = あずみひな" in ruling.reason


@pytest.mark.asyncio
async def test_actors_single_source_keeps_nfo() -> None:
    c = _actors(["甲", "乙"], ["甲", "丙"], {"javlibrary": ["甲", "丙"]})

    decided, rest = await apply_conflict_rules([c], _ids({}))

    assert rest == [] and decided[F.ACTORS].rule and "javlibrary" in decided[F.ACTORS].reason
    # 同一站点的多个语言快照仍算一个来源.
    c2 = _actors(["甲", "乙"], ["甲", "丙"], {"r18dev:jp": ["甲", "丙"], "r18dev:zh_cn": ["甲", "丙"]})
    decided2, rest2 = await apply_conflict_rules([c2], None)
    assert rest2 == [] and decided2[F.ACTORS].choice is Choice.NFO


@pytest.mark.asyncio
async def test_actors_site_agreeing_with_nfo_keeps_nfo_and_real_conflict_stays() -> None:
    agree = _actors(["甲", "乙"], ["甲", "丙"], {"javlibrary": ["甲", "丙"], "javbus": ["乙", "甲"]})
    decided, rest = await apply_conflict_rules([agree], _ids({}))
    assert rest == [] and "javbus" in decided[F.ACTORS].reason

    # 两个站点互相矛盾、且都与 NFO 不同: 仍要问大模型 (其余字段原样留下).
    split = _actors(["甲", "乙"], ["甲", "丙"], {"javlibrary": ["甲", "丙"], "javbus": ["甲", "丁"]})
    decided, rest = await apply_conflict_rules([split, TAGS], _ids({}))
    assert decided == {} and [c.field for c in rest] == [F.ACTORS, F.TAGS]


@pytest.mark.asyncio
async def test_actor_ids_by_name_uses_display_names_and_unique_aliases(repo: Repository) -> None:
    await repo.upsert_metadata("ABC-123", actors=["みひな", "別人A", "別人B"])
    mihina = await repo.lookup_actors_by_name("みひな")
    assert len(mihina) == 1
    await repo.save_actor(mihina[0], aliases=["永井みひな", "あずみひな"])
    # 共享别名: 两个演员都有 "共用" -> 歧义, 不返回.
    for name in ("別人A", "別人B"):
        actor = (await repo.lookup_actors_by_name(name))[0]
        await repo.save_actor(actor, aliases=["共用"])

    ids = await repo.actor_ids_by_name(["永井みひな", "あずみひな", "みひな", "共用", "没有"])

    assert ids["永井みひな"] == ids["あずみひな"] == ids["みひな"] == mihina[0].id
    assert "共用" not in ids and "没有" not in ids


# --- 与 NFO 一致的站点 ---

NFO_SNAP = {
    "title": "見つめられると恥ずかしいのでバックでハメてくれませんか？ 倉多まお",
    "actors": [{"name": "倉多まお"}],
    "runtime": 166,
}
BUNDLE = {
    "title": "【福袋】【お年玉】【激熱価格】デカ尻！巨乳！中出し！ LUNATICS新春スペシャルボーナス福袋",
    "actors": [{"name": "森日向子"}],
    "runtime": 2390,
}


def test_split_sites_by_nfo_handles_languages_and_truncated_titles() -> None:
    raw = {
        "dmm": BUNDLE,
        "r18dev:zh_cn": BUNDLE,
        "r18dev:jp": BUNDLE,
        "mgstage": {**NFO_SNAP, "runtime": 170},
        # 简体写法的演员对不上, 但标题 (带番号前缀) 与时长吻合.
        "javlibrary": {"title": "MOON-004 " + NFO_SNAP["title"], "actors": [{"name": "仓多真央"}], "runtime": 170},
        # 截断并以省略号结尾的标题 + 演员.
        "javbus": {"title": NFO_SNAP["title"][:20] + "…", "actors": [{"name": "倉多まお"}], "runtime": None},
        "javdb": {"title": "无关", "actors": [{"name": "路人"}], "runtime": 90},
    }

    consistent, others = split_sites_by_nfo(NFO_SNAP, raw)

    assert consistent == {"mgstage", "javlibrary", "javbus"}
    assert others == {"dmm", "r18dev", "javdb"}

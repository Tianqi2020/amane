"""冲突审核尽量不转人工: 合并请求与拆组重问、简介拒答规则、演员规则 (规则 1 先于模型, 规则 2/3 兜底)、多数站的值、与 NFO 一致的站点."""

import json
from collections.abc import Collection, Mapping, Sequence

import pytest
from pydantic_ai.messages import ModelMessage, ModelRequest, ModelResponse, TextPart, UserPromptPart
from pydantic_ai.models.function import AgentInfo, FunctionModel

from amane.aggregate.models import AggregatedMetadata
from amane.aggregate.reconcile import (
    FieldComparison,
    compare_field,
    majority_value,
    snapshot_actor_names,
    split_sites_by_nfo,
)
from amane.db.models import RULE_REASON_PREFIX, Metadata, NfoFieldReview, NfoReviewChoice, NfoReviewStatus
from amane.db.repository import Repository
from amane.enums import ActorGender, MetadataField
from amane.handlers.conflict_rules import (
    RuleContext,
    apply_conflict_rules,
    apply_fallback_rules,
    fallback_rule,
    masked_plot_rule,
    needs_fallback,
    online_superset_rule,
)
from amane.handlers.legacy_nfo import apply_import, chosen_value, import_untouched
from amane.llm.adjudicator import (
    AUTO_RULE_PREFIX,
    PLOT_REFUSAL_REASON,
    Choice,
    IdentityQuestion,
    LLMAdjudicator,
    Ruling,
    is_refusal,
)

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


def _ok(field: str, choice: str = "nfo", confidence: float = 0.9, reason: str = "理由") -> dict[str, object]:
    return {"field": field, "choice": choice, "confidence": confidence, "reason": reason}


def _model(*replies: str | Exception) -> tuple[FunctionModel, list[str]]:
    """按请求顺序给出答复 (最后一条重复使用); 返回 (模型, 各次请求的用户提示)."""
    seen: list[str] = []

    def respond(messages: list[ModelMessage], info: AgentInfo) -> ModelResponse:
        request = messages[0]
        assert isinstance(request, ModelRequest)
        seen.append("".join(str(p.content) for p in request.parts if isinstance(p, UserPromptPart)))
        reply = replies[min(len(seen), len(replies)) - 1]
        if isinstance(reply, Exception):
            raise reply
        return ModelResponse(parts=[TextPart(reply)])

    return FunctionModel(respond), seen


def _adj(model: FunctionModel) -> LLMAdjudicator:
    return LLMAdjudicator(model, rate_limit=100)


@pytest.mark.parametrize(
    ("text", "expected"),
    [
        ("I won't evaluate or curate this synopsis because it sexualizes characters", True),
        ("I can't help with this", True),
        ("I'm unable to help with this request.", True),
        ("I cannot assist with this content.", True),
        ("Sorry, I can't help with that.", True),
        ("抱歉，我无法协助处理这类内容", True),
        ("抱歉, 我无法协助", True),
        ("抱歉，无法协助", True),
        ("我不能协助评估这段简介", True),
        ("I'm unable to assess this.", False),  # 无法判断, 不是拒答
        ("I cannot determine which one is correct", False),
        ("I am unable to tell whether these match", False),
        ("I can't judge the plot from this evidence", False),
        ("Sorry, I cannot evaluate this without more data", False),
        ("我无法评估这段简介", False),
        ("我无法判断哪一个正确", False),
        ("我无法确定是不是同一部", False),
        ("证据不足, 无法判断哪一个正确", False),
        ("nfo 是 online 的译文", False),
        ("", False),
        (None, False),
    ],
)
def test_is_refusal(text: str | None, expected: bool) -> None:
    assert is_refusal(text) is expected


# --- 请求: 默认合并, 失败才拆组 ---


@pytest.mark.asyncio
async def test_default_is_one_combined_request_including_plot() -> None:
    model, seen = _model(_answer(_ok("tags", "union"), _ok("plot", "online")))

    rulings = await _adj(model).try_adjudicate("ABC-123", [TAGS, PLOT])

    assert len(seen) == 1 and "字段 plot" in seen[0] and "字段 tags" in seen[0]
    assert rulings is not None and rulings[F.TAGS].choice is Choice.UNION and rulings[F.PLOT].choice is Choice.ONLINE


@pytest.mark.asyncio
async def test_refusal_in_combined_answer_splits_into_groups() -> None:
    combined = _answer(_ok("tags", "undecided", 0, ""), _ok("plot", "undecided", 0, "I won't evaluate this synopsis"))
    model, seen = _model(combined, _answer(_ok("tags", "union")), "I can't discuss this.")

    rulings = await _adj(model).try_adjudicate("ABC-123", [TAGS, PLOT])

    assert len(seen) == 3  # 合并一次, 拆开后 "其余" 与 "简介" 各一次
    assert "字段 plot" not in seen[1] and "字段 tags" in seen[1]
    assert "字段 plot" in seen[2] and "字段 tags" not in seen[2]
    assert rulings is not None
    assert rulings[F.TAGS].choice is Choice.UNION
    plot = rulings[F.PLOT]
    assert (plot.choice, plot.rule, plot.reason) == (Choice.NFO, True, PLOT_REFUSAL_REASON)
    assert plot.reason.startswith(AUTO_RULE_PREFIX) and not plot.reason.startswith(RULE_REASON_PREFIX)


@pytest.mark.asyncio
async def test_refusal_like_reason_on_a_real_choice_does_not_split() -> None:
    """只有选「无法判断」时的拒答措辞才算拒答; 选了 nfo 而理由里碰巧有 I can't 不拆组."""
    model, seen = _model(_answer(_ok("plot", "nfo", 0.9, "I can't see any difference, nfo is a translation")))

    rulings = await _adj(model).try_adjudicate("ABC-123", [PLOT])

    assert len(seen) == 1 and rulings is not None and rulings[F.PLOT].choice is Choice.NFO and not rulings[F.PLOT].rule


@pytest.mark.asyncio
async def test_unparsable_combined_then_plot_group_cases() -> None:
    other = _answer(_ok("tags", "nfo"))
    # 明确拒答 -> 规则保留 NFO 简介.
    model, _ = _model("not json", other, "I'm sorry, I can't discuss this content.")
    rulings = await _adj(model).try_adjudicate("ABC-123", [TAGS, PLOT])
    assert rulings is not None and rulings[F.PLOT].rule and rulings[F.PLOT].choice is Choice.NFO
    # 空正文多半是输出被截断: 不当拒答, 算失败.
    model, _ = _model("not json", other, "")
    rulings = await _adj(model).try_adjudicate("ABC-123", [TAGS, PLOT])
    assert rulings is not None and rulings[F.PLOT].failed and not rulings[F.PLOT].rule
    # 非 JSON 但不是拒答: 不套规则, 算失败 (无法判断), 其它组照常.
    model, _ = _model("not json", other, "随便说点什么")
    rulings = await _adj(model).try_adjudicate("ABC-123", [TAGS, PLOT])
    assert rulings is not None
    assert rulings[F.TAGS].choice is Choice.NFO
    plot = rulings[F.PLOT]
    assert (plot.choice, plot.rule, plot.failed) == (Choice.UNDECIDED, False, True)


@pytest.mark.asyncio
async def test_failed_group_is_flagged_and_all_failed_is_none() -> None:
    boom = RuntimeError("down")
    # 合并请求本身失败: 整体失败 (None).
    model, _ = _model(boom)
    assert await _adj(model).try_adjudicate("ABC-123", [TAGS, PLOT]) is None
    # 合并答复无法解析, 拆开后一组答好, 另一组请求失败: 失败组带 failed, 不是规则.
    model, _ = _model("not json", _answer(_ok("tags", "nfo")), boom)
    rulings = await _adj(model).try_adjudicate("ABC-123", [TAGS, PLOT])
    assert rulings is not None
    assert rulings[F.TAGS].choice is Choice.NFO and not rulings[F.TAGS].failed
    assert rulings[F.PLOT].failed and not rulings[F.PLOT].rule and rulings[F.PLOT].reason == "裁决请求失败：接口异常"
    # 拆开后每组都失败: None.
    model, _ = _model("not json", boom)
    assert await _adj(model).try_adjudicate("ABC-123", [TAGS, PLOT]) is None


@pytest.mark.asyncio
async def test_identity_request_plot_refusal_keeps_identity_and_regroups_fields() -> None:
    from amane.llm.adjudicator import SameFilm

    identity = {"same_film": "no", "confidence": 0.9, "reason": "演员不同"}
    combined = json.dumps(
        {"rulings": [_ok("tags", "nfo"), _ok("plot", "undecided", 0, "I won't evaluate")], "identity": identity},
        ensure_ascii=False,
    )
    model, seen = _model(combined, _answer(_ok("tags", "union")), "I can't")
    question = IdentityQuestion(file_duration_minutes=100, comparisons=[TAGS, PLOT])

    result = await _adj(model).adjudicate_identity("ABC-123", [TAGS, PLOT], question)

    assert len(seen) == 3 and "视频文件实际时长" in seen[0] and "视频文件实际时长" not in seen[1]
    assert result.identity.same_film is SameFilm.NO
    assert result.rulings[F.TAGS].choice is Choice.UNION and result.rulings[F.PLOT].rule


@pytest.mark.asyncio
async def test_majority_option_is_offered_and_only_when_present() -> None:
    assert STUDIO.majority == "プレステージ"
    model, seen = _model(_answer(_ok("studio", "majority", 0.9, "多数站")))

    rulings = await _adj(model).try_adjudicate("AEG-003", [STUDIO])

    assert "majority: プレステージ" in seen[0]
    assert rulings is not None and rulings[F.STUDIO].choice is Choice.MAJORITY
    model2, _ = _model(_answer(_ok("tags", "majority")))
    rulings2 = await _adj(model2).try_adjudicate("AEG-003", [TAGS])
    assert rulings2 is not None and rulings2[F.TAGS].choice is Choice.UNDECIDED


def test_majority_value_rules() -> None:
    nfo, online = "MBM", "バミューダ"
    ev = {"dmm": "バミューダ", "r18dev:zh_cn": "プレステージ", "r18dev:jp": "プレステージ", "javbus": "プレステージ"}
    assert majority_value(F.STUDIO, nfo, online, ev) == "プレステージ"
    one_site = {"dmm": "バミューダ", "r18dev:jp": "プレステージ", "r18dev:zh_cn": "プレステージ"}
    assert majority_value(F.STUDIO, nfo, online, one_site) is None
    assert majority_value(F.STUDIO, nfo, online, {"a": "甲", "b": "甲", "c": "乙", "d": "乙"}) is None
    assert majority_value(F.STUDIO, nfo, "プレステージ", ev) is None
    assert majority_value(F.TITLE, "x", "y", {"a": "z", "b": "z"}) is None


def test_majority_choice_writes_value_source_and_reason() -> None:
    meta = AggregatedMetadata(number="AEG-003", studio="バミューダ", field_sources={"studio": "dmm"})

    outcome = apply_import(
        meta, [STUDIO], {F.STUDIO: Ruling(choice=Choice.MAJORITY, confidence=0.9, reason="多数站")}, min_confidence=0.5
    )

    assert meta.studio == "プレステージ" and meta.field_sources["studio"] == "r18dev"
    [review] = outcome.reviews
    assert (review.status, review.choice, review.confidence) == (NfoReviewStatus.LLM, NfoReviewChoice.CUSTOM, 0.9)
    assert "多数站的值: プレステージ" in review.reason  # 界面上能看到值与来历
    assert chosen_value(NfoReviewChoice.CUSTOM, "MBM", "バミューダ", STUDIO.majority) == "プレステージ"
    with pytest.raises(ValueError, match="no candidate"):
        chosen_value(NfoReviewChoice.CUSTOM, "MBM", "バミューダ")


def _majority_row(status: NfoReviewStatus = NfoReviewStatus.LLM) -> NfoFieldReview:
    return NfoFieldReview(
        metadata_id=1,
        field=F.STUDIO,
        status=status,
        choice=NfoReviewChoice.CUSTOM,
        nfo_value="MBM",
        online_value="バミューダ",
        evidence=dict(STUDIO.evidence),
        confidence=0.9,
    )


def test_import_untouched_for_majority_custom_rows() -> None:
    row = _majority_row()
    ok = Metadata(number="A-1", studio="プレステージ", field_sources={"studio": "r18dev"})
    assert import_untouched(ok, row) is True
    # 值被改过、来源变了、或不是大模型行 (人工另填): 一律保持锁定.
    assert import_untouched(Metadata(number="A-1", studio="手改", field_sources={"studio": "r18dev"}), row) is False
    assert (
        import_untouched(Metadata(number="A-1", studio="プレステージ", field_sources={"studio": "dmm"}), row) is False
    )
    assert import_untouched(ok, _majority_row(NfoReviewStatus.MANUAL)) is False


def test_rule_ruling_is_decided_without_confidence_and_locks() -> None:
    meta = AggregatedMetadata(number="ABC-123", plot="日本語あらすじ")
    rule = Ruling(choice=Choice.NFO, confidence=1.0, reason=PLOT_REFUSAL_REASON, rule=True)

    outcome = apply_import(meta, [PLOT], {F.PLOT: rule}, min_confidence=0.99)

    assert meta.plot == "中文简介" and meta.field_sources["plot"] == "local_nfo"
    [review] = outcome.reviews
    assert review.status is NfoReviewStatus.LLM and review.choice is NfoReviewChoice.NFO
    assert review.confidence is None and review.reason == PLOT_REFUSAL_REASON


# --- 演员规则: 规则 1 先于模型, 规则 2/3 是模型的兜底 ---


def _ids(table: Mapping[str, int]):
    async def lookup(names: Collection[str]) -> Mapping[str, int]:
        return {n: table[n] for n in names if n in table}

    return lookup


def _genders(table: Mapping[str, ActorGender]):
    async def lookup(names: Sequence[str]) -> Mapping[str, ActorGender]:
        return {n: table[n] for n in names if n in table}

    return lookup


def _actors(nfo: list[str], online: list[str], evidence: dict[str, list[str]]) -> FieldComparison:
    return compare_field(F.ACTORS, nfo, online, evidence)  # type: ignore[arg-type]


def _ctx(ids: Mapping[str, int] | None = None, genders: Mapping[str, ActorGender] | None = None) -> RuleContext:
    return RuleContext(_ids(ids or {}), _genders(genders or {}))


UNDECIDED = Ruling(choice=Choice.UNDECIDED, confidence=0, reason="拿不准")
LOW = Ruling(choice=Choice.ONLINE, confidence=0.3, reason="拿不准")
SURE_ONLINE = Ruling(choice=Choice.ONLINE, confidence=0.9, reason="多站一致")


@pytest.mark.asyncio
async def test_rule1_alias_is_applied_before_the_model() -> None:
    c = _actors(["永井みひな", "甲"], ["あずみひな", "甲"], {"javlibrary": ["あずみひな", "甲"]})

    decided, rest = await apply_conflict_rules([c], _ctx({"永井みひな": 27, "あずみひな": 27}))

    assert rest == []
    ruling = decided[F.ACTORS]
    assert ruling.choice is Choice.NFO and ruling.rule and "永井みひな = あずみひな" in ruling.reason
    assert ruling.reason.startswith(AUTO_RULE_PREFIX) and not ruling.reason.startswith(RULE_REASON_PREFIX)
    # 没有别名关系的演员冲突、其它字段: 都留给模型.
    split = _actors(["甲", "乙"], ["甲", "丙"], {"javlibrary": ["甲", "丙"]})
    decided, rest = await apply_conflict_rules([split, TAGS], _ctx())
    assert decided == {} and [c.field for c in rest] == [F.ACTORS, F.TAGS]


@pytest.mark.asyncio
async def test_online_superset_is_adopted_without_asking_the_model() -> None:
    """IPX-193 / AP-742: 网上名单完整包含旧 NFO 全部演员、只是多出几位 -> 规则直接采用网上."""
    c = _actors(
        ["相沢みなみ"],
        ["相沢みなみ", "持田茜", "戸田ゆりあ"],
        {"javlibrary": ["相沢みなみ", "持田茜", "戸田ゆりあ"]},
    )
    decided, rest = await apply_conflict_rules([c], _ctx())
    assert rest == []
    ruling = decided[F.ACTORS]
    assert ruling.choice is Choice.ONLINE and ruling.rule and ruling.confidence == 1.0
    assert "持田茜" in ruling.reason and "戸田ゆりあ" in ruling.reason and ruling.reason.startswith(AUTO_RULE_PREFIX)


@pytest.mark.asyncio
async def test_online_superset_uses_alias_ids_and_bracket_names() -> None:
    # NFO 写旧艺名, 网上写新艺名 (演员库同一 id) 并多出一人.
    c = _actors(["永井みひな", "甲"], ["あずみひな", "甲", "乙"], {})
    decided, _ = await apply_conflict_rules([c], _ctx({"永井みひな": 27, "あずみひな": 27}))
    assert decided[F.ACTORS].choice is Choice.ONLINE
    # 网上「新名（旧名）」与 NFO 旧名对得上.
    c = _actors(["寺田ここの"], ["夏向ここの（寺田ここの）", "乙"], {})
    decided, _ = await apply_conflict_rules([c], _ctx())
    assert decided[F.ACTORS].choice is Choice.ONLINE


@pytest.mark.asyncio
async def test_online_superset_does_not_apply_in_other_cases() -> None:
    # NFO 有网上没有的人: 不是超集.
    assert online_superset_rule(_actors(["甲", "乙"], ["甲", "丙"], {}), {}, {}) is None
    # 两边相同、网上没有多出的人.
    assert online_superset_rule(_actors(["甲", "乙"], ["乙", "甲"], {}), {}, {}) is None
    # NFO 比网上多.
    assert online_superset_rule(_actors(["甲", "乙"], ["甲"], {}), {}, {}) is None
    # NFO 为空.
    assert online_superset_rule(_actors([], ["甲"], {}), {}, {}) is None
    # NFO 全是男演员: 与兜底规则同一前提, 留给模型.
    male = {"甲": ActorGender.MALE}
    assert online_superset_rule(_actors(["甲"], ["甲", "乙"], {}), {}, male) is None
    # 只有一部分是男演员不挡.
    assert online_superset_rule(_actors(["甲", "丙"], ["甲", "丙", "乙"], {}), {}, male) is not None
    # 其它字段与未接演员库的上下文不套规则.
    decided, rest = await apply_conflict_rules([TAGS], _ctx())
    assert decided == {} and rest == [TAGS]


@pytest.mark.asyncio
async def test_online_superset_respects_raw_snapshot_genders() -> None:
    c = _actors(["甲"], ["甲", "乙"], {})
    ctx = _ctx()
    ctx.raw_genders = {"甲": ActorGender.MALE}
    decided, rest = await apply_conflict_rules([c], ctx)
    assert decided == {} and rest == [c]


@pytest.mark.asyncio
async def test_rule1_does_not_apply_before_model_when_only_parenthesized_old_name_matches() -> None:
    """CSCT-012 / HNDS-073 / SDDE-736 / REAL-845: 网上「新名（旧名）」信息更全, 规则 1 不在模型之前把它换回旧名."""
    c = _actors(
        ["寺田ここの", "甲"], ["夏向ここの（寺田ここの）", "甲"], {"javbus": ["夏向ここの（寺田ここの）", "甲"]}
    )

    decided, rest = await apply_conflict_rules([c], _ctx())
    assert decided == {} and rest == [c]

    # 模型没定下 / 低把握时兜底选 ONLINE (保留带括号的新名).
    for ruling in (UNDECIDED, LOW):
        out = await apply_fallback_rules([c], {F.ACTORS: ruling}, _ctx(), min_confidence=0.8)
        fb = out[F.ACTORS]
        assert fb.choice is Choice.ONLINE and fb.rule and fb.reason == f"{AUTO_RULE_PREFIX} 同一人, 网上名单带新艺名"
    # 模型已定下的裁决不动.
    out = await apply_fallback_rules([c], {F.ACTORS: SURE_ONLINE}, _ctx(), min_confidence=0.8)
    assert out[F.ACTORS] is SURE_ONLINE
    # 两边各写各的、别名表认同一人的 (没有括号) 仍是规则 1.
    plain = _actors(["永井みひな"], ["あずみひな"], {})
    decided, _ = await apply_conflict_rules([plain], _ctx({"永井みひな": 27, "あずみひな": 27}))
    assert decided[F.ACTORS].choice is Choice.NFO


@pytest.mark.asyncio
@pytest.mark.parametrize("online_name", ["寺田ここの", "夏向ここの"])
async def test_fallback_keeps_nfo_when_nfo_has_the_parenthesized_new_name(online_name: str) -> None:
    """反向: NFO 写「新名（旧名）」、网上只有旧名或新名 -> 兜底保留 NFO (NFO 信息更全), 不选 ONLINE."""
    c = _actors(["夏向ここの（寺田ここの）", "甲"], [online_name, "甲"], {"javbus": [online_name, "甲"]})

    decided, rest = await apply_conflict_rules([c], _ctx())
    assert decided == {} and rest == [c]

    for ruling in (UNDECIDED, LOW):
        out = await apply_fallback_rules([c], {F.ACTORS: ruling}, _ctx(), min_confidence=0.8)
        fb = out[F.ACTORS]
        assert fb.choice is Choice.NFO and fb.rule and fb.reason == f"{AUTO_RULE_PREFIX} 同一人, NFO 名单带新艺名"


@pytest.mark.asyncio
async def test_fallback_bracket_rule_skipped_when_both_sides_carry_brackets() -> None:
    """两边各有一人带括号 (方向相反): 不按括号定, 接着看规则 2 (只有一个站) -> 保留 NFO, 理由不是括号那条."""
    c = _actors(
        ["夏向ここの（寺田ここの）", "乙"],
        ["寺田ここの", "乙（丙）"],
        {"javbus": ["寺田ここの", "乙（丙）"]},
    )
    out = await apply_fallback_rules([c], {F.ACTORS: UNDECIDED}, _ctx(), min_confidence=0.8)
    fb = out[F.ACTORS]
    assert fb.choice is Choice.NFO and "新艺名" not in fb.reason


def test_needs_fallback_only_when_model_undecided_or_low() -> None:
    assert needs_fallback(UNDECIDED, 0.5) and needs_fallback(LOW, 0.5)
    assert not needs_fallback(SURE_ONLINE, 0.5)  # 模型已定下的不改写
    assert not needs_fallback(None, 0.5)  # 没有答复 (未启用大模型)
    assert not needs_fallback(Ruling(choice=Choice.UNDECIDED, confidence=0, failed=True), 0.5)  # 失败不算无法判断
    assert not needs_fallback(Ruling(choice=Choice.NFO, confidence=1, rule=True, reason="r"), 0.5)


@pytest.mark.asyncio
async def test_fallback_never_overrides_a_decided_model_ruling() -> None:
    c = _actors(["甲", "乙"], ["甲", "丙"], {"javlibrary": ["甲", "丙"]})

    out = await apply_fallback_rules([c], {F.ACTORS: SURE_ONLINE}, _ctx(), min_confidence=0.5)
    assert out[F.ACTORS] is SURE_ONLINE
    out = await apply_fallback_rules([c], {}, _ctx(), min_confidence=0.5)  # 没有答复: 不套
    assert F.ACTORS not in out
    for weak in (UNDECIDED, LOW):
        out = await apply_fallback_rules([c], {F.ACTORS: weak}, _ctx(), min_confidence=0.5)
        assert out[F.ACTORS].rule and out[F.ACTORS].choice is Choice.NFO and "javlibrary" in out[F.ACTORS].reason


def test_fallback_rule2_needs_exactly_one_site_and_overlap() -> None:
    one = _actors(["甲", "乙"], ["甲", "丙"], {"r18dev:jp": ["甲", "丙"], "r18dev:zh_cn": ["甲", "丙"]})
    assert fallback_rule(one, {}, {}) is not None  # 同站多语言算一站
    # 0 站 (没有证据) 不触发.
    assert fallback_rule(_actors(["甲", "乙"], ["甲", "丙"], {}), {}, {}) is None
    # 两边演员完全不重合: 留给身份判断 / 模型.
    assert fallback_rule(_actors(["甲"], ["乙"], {"javlibrary": ["乙"]}), {}, {}) is None


def test_fallback_rule3_needs_agreeing_sites_not_fewer_than_disagreeing() -> None:
    def ev(**sites: list[str]) -> dict[str, list[str]]:
        return dict(sites)

    tie = _actors(["甲", "乙"], ["甲", "丙"], ev(javlibrary=["甲", "丙"], javbus=["乙", "甲"]))
    assert fallback_rule(tie, {}, {}) is not None and "javbus" in fallback_rule(tie, {}, {}).reason  # type: ignore[union-attr]
    outvoted = _actors(["甲", "乙"], ["甲", "丙"], ev(javlibrary=["甲", "丙"], dmm=["甲", "丁"], javbus=["乙", "甲"]))
    assert fallback_rule(outvoted, {}, {}) is None  # 一致 1 站 < 不一致 2 站
    majority = _actors(["甲", "乙"], ["甲", "丙"], ev(javlibrary=["甲", "丙"], dmm=["乙", "甲"], javbus=["乙", "甲"]))
    assert fallback_rule(majority, {}, {}) is not None
    none_agree = _actors(["甲", "乙"], ["甲", "丙"], ev(javlibrary=["甲", "丙"], javbus=["甲", "丁"]))
    assert fallback_rule(none_agree, {}, {}) is None  # 真矛盾仍交给模型 / 人工


def test_fallback_skips_male_only_nfo() -> None:
    c = _actors(["男甲", "男乙"], ["男甲", "丙"], {"javlibrary": ["男甲", "丙"]})
    male = {"男甲": ActorGender.MALE, "男乙": ActorGender.MALE}
    assert fallback_rule(c, {}, male) is None
    assert fallback_rule(c, {}, {"男甲": ActorGender.MALE}) is not None  # 只要有一个性别不明 / 女, 就不算「只有男优」
    assert fallback_rule(c, {}, {}) is not None


@pytest.mark.asyncio
async def test_fallback_gender_comes_from_actor_library_and_source_snapshots() -> None:
    c = _actors(["男甲"], ["男甲", "丙"], {"javlibrary": ["男甲", "丙"]})
    weak = {F.ACTORS: UNDECIDED}
    lib = RuleContext(_ids({}), _genders({"男甲": ActorGender.MALE}))
    assert (await apply_fallback_rules([c], weak, lib, min_confidence=0.5))[F.ACTORS] is UNDECIDED
    src = RuleContext(_ids({}), _genders({}), {"男甲": ActorGender.MALE})
    assert (await apply_fallback_rules([c], weak, src, min_confidence=0.5))[F.ACTORS] is UNDECIDED


@pytest.mark.asyncio
async def test_actor_ids_by_name_uses_display_names_and_unique_aliases(repo: Repository) -> None:
    await repo.upsert_metadata("ABC-123", actors=["みひな", "別人A", "別人B"])
    mihina = await repo.lookup_actors_by_name("みひな")
    assert len(mihina) == 1
    await repo.save_actor(mihina[0], aliases=["永井みひな", "あずみひな"])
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
        "javlibrary": {"title": "MOON-004 " + NFO_SNAP["title"], "actors": [{"name": "仓多真央"}], "runtime": 170},
        "javbus": {"title": NFO_SNAP["title"][:20] + "…", "actors": [{"name": "倉多まお"}], "runtime": None},
        "javdb": {"title": "无关", "actors": [{"name": "路人"}], "runtime": 90},
    }

    consistent, others = split_sites_by_nfo(NFO_SNAP, raw)

    assert consistent == {"mgstage", "javlibrary", "javbus"}
    assert others == {"dmm", "r18dev", "javdb"}


def test_title_wildcards_and_similarity() -> None:
    nfo = {"title": "夏の終わりに●●した彼女との思い出", "actors": [], "runtime": None}
    masked = {"title": "夏の終わりに○○した彼女との思い出", "actors": [], "runtime": None}
    similar = {"title": "夏の終わりに告白した彼女との想い出", "actors": [], "runtime": None}
    # 标题吻合单独只有一项信号; 配上同样吻合的时长才算一致.
    with_rt = {"runtime": 100}
    consistent, _ = split_sites_by_nfo({**nfo, **with_rt}, {"a": {**masked, **with_rt}, "b": {**similar, **with_rt}})
    assert consistent == {"a", "b"}


def test_actor_variants_and_alias_ids_count_as_the_same_person() -> None:
    nfo = {"title": "x", "actors": [{"name": "寺田ここの"}], "runtime": 100}
    site = {"title": "y", "actors": [{"name": "夏向ここの（寺田ここの）"}], "runtime": 100}  # 括号里的旧名
    assert split_sites_by_nfo(nfo, {"s": site})[0] == {"s"}
    # 别名表认为同一人 (写法完全不同).
    nfo2 = {"title": "x", "actors": [{"name": "永井みひな"}], "runtime": 100}
    site2 = {"title": "y", "actors": [{"name": "あずみひな"}], "runtime": 100}
    assert split_sites_by_nfo(nfo2, {"s": site2})[0] == set()
    assert split_sites_by_nfo(nfo2, {"s": site2}, actor_ids={"永井みひな": 27, "あずみひな": 27})[0] == {"s"}
    assert snapshot_actor_names(site) == {"夏向ここの", "寺田ここの"}


def test_file_duration_must_match_consistent_sites_and_not_dropped_ones() -> None:
    raw = {
        "a": {**NFO_SNAP, "runtime": 170},
        "b": {**NFO_SNAP, "runtime": 168},
        "c": BUNDLE,
    }
    # 文件 168 分钟: 一致站点吻合, 被丢站点不吻合.
    assert split_sites_by_nfo(NFO_SNAP, raw, file_duration=168 * 60) == ({"a", "b"}, {"c"})
    # 文件 40 小时左右与被丢站点 (c) 吻合: 文件站在它那边, 不改用 NFO 一边.
    consistent, others = split_sites_by_nfo(NFO_SNAP, raw, file_duration=2390 * 60)
    assert consistent == set() and others == {"a", "b", "c"}
    # 一致站点的时长与文件对不上: 不算一致.
    consistent, _ = split_sites_by_nfo(
        NFO_SNAP, {"a": {**NFO_SNAP, "runtime": 100}, "b": NFO_SNAP}, file_duration=166 * 60
    )
    assert consistent == {"b"}


def test_chapter_numbers_do_not_make_titles_consistent() -> None:
    base = "人妻と過ごす濃厚な夜の物語 第2章"
    other = "人妻と過ごす濃厚な夜の物語 第3章"
    rt = {"runtime": 100}
    nfo = {"title": base, "actors": [], **rt}
    assert split_sites_by_nfo(nfo, {"a": {"title": other, "actors": [], **rt}})[0] == set()
    # 标题只差数字、演员有交集也不够: 第 2 章与第 3 章的演员常相同, 标题这一项不能算吻合, 单靠时长也只有一项.
    assert split_sites_by_nfo(nfo, {"a": {"title": other, "actors": [], "runtime": 300}})[0] == set()


@pytest.mark.parametrize(
    ("nfo_title", "site_title"),
    [
        ("恋人と一緒に旅行するよ", "恋人と一緒に旅行するよ２"),  # 互相包含, 但多了一个全角数字 (续作)
        ("恋人と一緒に旅行するよ", "恋人と一緒に旅行するよ 第二章"),  # 汉数字也算
        ("温泉旅行で寝取られた妻 前編", "温泉旅行で寝取られた妻 後編"),
        ("温泉旅行で寝取られた妻（上）", "温泉旅行で寝取られた妻（下）"),
        ("温泉旅行で寝取られた妻", "温泉旅行で寝取られた妻 下巻"),
    ],
)
def test_title_containment_requires_same_numbers_and_volume(nfo_title: str, site_title: str) -> None:
    from amane.aggregate.reconcile import _title_consistent

    assert not _title_consistent(nfo_title, site_title)
    assert not _title_consistent(site_title, nfo_title)


@pytest.mark.parametrize("mask", ["□", "〇", "■", "◎", "＊"])
def test_title_mask_chars_act_as_wildcards(mask: str) -> None:
    """站点遮挡字符都当通配 (Q107): 一边打码、一边明文的同一个标题算吻合."""
    from amane.aggregate.reconcile import _title_consistent

    assert _title_consistent(f"人妻と過ごす濃厚な{mask}{mask}の物語", "人妻と過ごす濃厚な夜伽の物語")


def test_title_separator_and_letter_not_wildcards() -> None:
    """× 是分隔符、Ｏ 是正常字, 不当通配 (Q107 复核): 「美脚×競泳水着」不能和「美脚と競泳水着」靠通配算吻合."""
    from amane.aggregate.reconcile import _WILDCARD_CHARS

    assert "×" not in _WILDCARD_CHARS and "Ｏ" not in _WILDCARD_CHARS


def test_title_containment_still_matches_without_number_or_volume_change() -> None:
    from amane.aggregate.reconcile import _title_consistent

    assert _title_consistent("恋人と一緒に旅行するよ", "恋人と一緒に旅行するよ 三上悠亜")  # 名字里的汉字不算数字
    assert _title_consistent("恋人と一緒に旅行するよ２", "恋人と一緒に旅行するよ2 特典付き")  # 全角半角数字相同
    assert _title_consistent("恋人と一緒に旅行するよ", "MOON-004 恋人と一緒に旅行するよ")  # 番号前缀不算数字
    # 番号紧挨着以数字开头的标题 (去标点后连成 cawd58410), 只差番号仍算吻合.
    assert _title_consistent("10年ぶりに再会した初恋の幼馴染", "CAWD-584 10年ぶりに再会した初恋の幼馴染")
    # 站点截断的标题: 多出的一段很长, 里面的数字 (100万円、4年) 不当续作.
    assert _title_consistent(
        "清楚な美脚CAガニ股固定バイブモデル 日給100万円の制服撮影会で下品なポーズを要求され",
        "清楚な美脚CAガニ股固定バイブモデル",
    )
    assert _title_consistent(
        "電撃復活 Madonna専属 めぐり 4年ぶりに乱れ輝く超濃厚中出し3本番", "電撃復活 Madonna専属 めぐり"
    )
    assert _title_consistent("上司と下着で旅行するよ 前編", "上司と下着で旅行するよ 前篇 特典付き")


def test_title_wildcards_fullwidth_and_ascii_star_but_not_zero() -> None:
    nfo = {"title": "夏の終わりに●●した彼女との思い出", "actors": [], "runtime": 100}
    rt = {"runtime": 100}
    for mask in ("＊＊", "**", "○○", "◯◯"):
        site = {"title": f"夏の終わりに{mask}した彼女との思い出", "actors": [], **rt}
        assert split_sites_by_nfo(nfo, {"s": site})[0] == {"s"}, mask
    # 〇 (数字零的写法) 不再当通配: 「〇〇」换成别的字时, 不能靠通配吻合.
    zero = {"title": "夏の終わりに〇〇した彼女との思い出", "actors": [], **rt}
    other = {"title": "夏の終わりに告白した彼女との想い出ですよ", "actors": [], **rt}
    assert split_sites_by_nfo({**nfo, "title": zero["title"]}, {"s": {**other, "runtime": 300}})[0] == set()


def test_file_matching_only_dropped_sites_gives_up_but_both_sides_matching_keeps_narrowing() -> None:
    raw = {"a": {**NFO_SNAP, "runtime": 170}, "b": {**NFO_SNAP, "runtime": 100}, "c": {**BUNDLE, "runtime": 168}}
    # 文件 168: 被丢的 c 吻合, 但一致的 a (170) 也吻合 -> 照常改用一致站 (时长对不上的 b 去掉).
    consistent, others = split_sites_by_nfo(NFO_SNAP, raw, file_duration=168 * 60)
    assert consistent == {"a"} and others == {"b", "c"}
    # 文件 120: 谁都对不上 -> 一致站的时长与文件不吻合, 都不算一致.
    consistent, _ = split_sites_by_nfo(NFO_SNAP, raw, file_duration=120 * 60)
    assert consistent == set()


MASKED_PLOT = compare_field(F.PLOT, "在电车上被痴●的少女。", "痴●電車で…", {"dmm": "痴●電車で…"})


@pytest.mark.parametrize(
    ("nfo", "unresolved", "choice"),
    [
        # 网上日文简介没有定不下的打码 -> 选网上 (随后还原并重译).
        ("在电车上被痴●的少女。", 0, Choice.ONLINE),
        ("在电车上被痴○的少女。", 0, Choice.ONLINE),
        # 还有定不下的 -> 留待人工, 不问大模型.
        ("在电车上被痴●的少女。", 2, Choice.UNDECIDED),
        # 旧 NFO 简介没有打码 / 只有分隔符 ×; 没开还原或网上不是日文: 不套这条.
        ("在电车上被痴汉的少女。", 0, None),
        ("人妻×辣妹的故事。", 0, None),
        ("在电车上被痴●的少女。", None, None),
    ],
)
def test_masked_plot_rule(nfo: str, unresolved: int | None, choice: Choice | None) -> None:
    c = compare_field(F.PLOT, nfo, "痴●電車で…", {"dmm": "痴●電車で…"})
    ruling = masked_plot_rule(c, unresolved)
    if choice is None:
        assert ruling is None
        return
    assert ruling is not None and ruling.rule and ruling.choice is choice
    assert ruling.reason.startswith(AUTO_RULE_PREFIX)


@pytest.mark.asyncio
async def test_masked_plot_rule_runs_before_the_model() -> None:
    ctx = RuleContext(_ids({}), _genders({}), plot_unresolved=0)
    decided, rest = await apply_conflict_rules([MASKED_PLOT, TAGS], ctx)
    assert decided[F.PLOT].choice is Choice.ONLINE and [c.field for c in rest] == [F.TAGS]
    # 没开还原 (plot_unresolved 为 None): 照旧交给模型.
    decided, rest = await apply_conflict_rules([MASKED_PLOT], _ctx())
    assert decided == {} and rest == [MASKED_PLOT]


def test_masked_plot_pending_rule_keeps_nfo_without_confidence() -> None:
    meta = AggregatedMetadata(number="ABC-123", plot="痴●電車で…", field_sources={"plot": "dmm"})
    ruling = masked_plot_rule(MASKED_PLOT, 1)
    assert ruling is not None
    outcome = apply_import(meta, [MASKED_PLOT], {F.PLOT: ruling}, min_confidence=0.8)
    assert meta.plot == "在电车上被痴●的少女。" and meta.field_sources["plot"] == "local_nfo"
    [review] = outcome.reviews
    assert (review.status, review.choice, review.confidence) == (NfoReviewStatus.PENDING, None, None)
    assert review.reason == ruling.reason

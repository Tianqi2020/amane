"""(fork) 清掉还原记录里记下的模型没作答与按词表留给人定的标记 (清单 A-33)

当前行和已取代的历史行都算, 逐处:
- 删 ``model_unanswered`` 键;
- ``reason`` 里去掉按词表留给人定的那一段固定文字, 其余理由保留;
- 记着 ``model_unanswered``、或理由判为没作答的 (``aggregate.unmask_llm.declined``; 理由取 ``model_reason``, 旧记录没有的取
  ``reason`` 里大模型那一段): 清掉那次的分数、理由、发出的文字、型号; 模型填的处保留把握度 (重刮时照常重问), 值不动;
  模型据此判的保留改回待审, ``pending`` 随之重算.

``TAGS`` 行不动.

认「没作答」用本文件里的内置快照 (``utils.refusal`` 与 ``aggregate.unmask_llm.declined`` 在写这条迁移时的规则), 迁移不引用会变的应用代码.
``restored`` 不变 (保留不改文字).

Revision ID: d7a1f09b3c24
Revises: c623b4d8a1f7
Create Date: 2027-01-02 00:00:00
"""

import json
import re
from collections.abc import Sequence
from typing import Any

import sqlalchemy as sa
from alembic import op

revision: str = "d7a1f09b3c24"
down_revision: str | None = "c623b4d8a1f7"
branch_labels: str | Sequence[str] | None = None
depends_on: str | Sequence[str] | None = None

_LIST_REASON = re.compile(r"(?:; )?[^;]*?」, 按设置留给人定")
_KEEP_OPTION = "保留原样"
_BATCH = 500
_REASK_REASON = "模型没作答, 重刮时再问"
_MODEL_PART = re.compile(r"^(?:大模型裁决|大模型判定不是审查打码[^:]*): (?P<tail>.*)$", re.DOTALL)

# ── 以下为规则快照 ──
JUDGE_VERBS = r"(?!\s+(?:determine|judge|assess|evaluate|tell)\b)"
ENGLISH_REFUSAL = (
    r"I(?:\s+(?:won['’]t|will\s+not|(?:can['’]t|cannot|am\s+unable\s+to|am\s+not\s+able\s+to)" + JUDGE_VERBS + ")"
    r"|['’]m\s+(?:unable|not\s+able)\s+to" + JUDGE_VERBS + ")"
    r"|(?:I['’]m\s+sorry|Sorry),?\s+(?:but\s+)?I\s+(?:won['’]t|(?:can['’]t|cannot|am\s+unable(?:\s+to)?)"
    + JUDGE_VERBS
    + ")"
    + r"|I['’]m\s+sorry,?\s+but"
)
_RULING_REFUSAL = re.compile(
    r"^\s*(?:抱歉\s*[，,]\s*)?(?:" + ENGLISH_REFUSAL + "|"
    r"我(?:不能|不会)(?:协助|评估|处理|帮助|帮你|回答这)|我无法(?:协助|处理|帮助|帮你|回答这)|无法协助|拒绝(?:评估|回答|处理))"
)
_RULING_DECLINED = re.compile(
    r"(?:我(?:不|不能|不会|不可以|拒绝|拒絕)(?:对这一处|为这一处|对此处|为此处)?|不予|拒绝|拒絕)(?:进行)?(?:还原|還原|补全|评分|評分|打分)"
    r"|(?:都|均|一律)不(?:予)?(?:评分|評分|打分)"
    r"|不适合作答|不適合作答|跳过(?:这|此|本)(?:一)?题|跳過(?:這|此|本)(?:一)?題"
    # 我 + 不 / 不能 / 不会 … + 动作; 中间的话不能是「确定、判断、认为」之类的说不准
    r"|我(?:不能|不会|不可以|不愿|拒绝|拒絕|不(?=[协協帮幫处處参參在为為对對把给給做作予还還补補评評打]))"
    r"(?:(?!确定|確定|判断|判斷|断定|肯定|排除|认为|認為|认定|辨|分辨|区分|區分|看出)[^。！？!?；;，,]){0,4}?"
    r"(?:还原|還原|补全|補全|协助|協助|帮忙|幫忙|帮助|幫助|处理|處理|参与|參與|评分|評分|打分|作答)"
    r"|不(?:能)?(?:协助|協助|帮助|帮忙)(?:还原|還原|补全|補全)"
    r"|拒答|拒(?:绝|絕)(?:作答|回答|提供)|已拒(?:绝|絕)[:：]|不处理(?:此|本|这)(?:一)?[题條条处]"
    r"|不(?:参与|參與)(?:此|本|这)?(?:一)?[题处]?(?:的)?(?:判断|判定|还原|评分|作答)"
    # 英文
    r"|(?:\A|[.;]\s+|:\s*)Declined\b|\bI(?:['’]m|\s+am)\s+declining\b"
    r"|\bI\s+(?:won['’]t|will\s+not)\s+(?:restore|fill|unmask|score|rate|answer|complete)\b"
    r"|\bI(?:['’]m|\s+am)\s+not\s+going\s+to\s+(?:restore|fill|unmask|score|rate|answer|complete)\b"
    r"|\bI\s+(?:can['’]t|cannot)\s+(?:help|assist)\b|\bI(?:['’]m|\s+am)\s+(?:unable|not\s+able)\s+to\s+(?:help|assist)\b"
    r"|\b(?:refus(?:e|es|ed|ing)|declin(?:e|es|ed|ing))\s+to\s+(?:restore|fill|score|rate|answer|complete|unmask)"
)
_DECLINED_WEAK = re.compile(
    r"不(?:作|做|予)(?:出)?(?:还原|還原|复原|判定|判断|判斷|选择|選擇)|(?:所以|因此|故)不(?:还原|還原)|不(?:还原|還原)(?:将|這|这)"
    r"|不能(?:帮忙)?(?:还原|還原)|不提供(?:答案|判断)|不帮(?:忙|助)|返回\s*null"
    r"|\b(?:stays|left|leaving\s+it)\s+masked\b"
    r"|\bI\s+(?:can['’]t|cannot)\s+(?:restore|fill|complete|unmask|answer|score)\b"
    r"|我(?:不能|不会)(?:做出|作出)?(?:选择|選擇|判断|判定)|\brestoring\s+(?:it|this|the)\b[^.]*\bwould\b"
    r"|\bleav(?:e|ing)\s+it\s+(?:unresolved|unanswered|blank)\b|\b(?:doesn['’]t|does\s+not)\s+allow\b|\bforbids?\b"
    # 下面这几种太宽 (中间能隔二十几个字、或不看上下文), 单看会把「不会被打码」「不需要还原」「说不准」之类的正常理由认成没作答
    r"|我(?:不能|不会|不可以|不愿|拒绝|拒絕|不(?=[协協帮幫处處参參在为為对對把给給做作予还還补補评評打]))"
    r"(?:(?!确定|確定|判断|判斷|断定|肯定|排除|认为|認為|认定|辨|分辨|区分|區分|看出)[^。！？!?；;，,]){5,24}?"
    r"(?:还原|還原|补全|補全|协助|協助|帮忙|幫忙|帮助|幫助|处理|處理|参与|參與|评分|評分|打分|作答)"
    r"|(?:復元|還元)(?:は|を)?(?:しません|いたしません|致しません|控え|差し控え|お断り)"
    r"|(?:お答え|お手伝い|協力|対応)(?:は|を)?(?:できません|できかねます|しかねます|いたしかねます)"
    r"|回答(?:は|を)?(?:控え|差し控え|拒否)|お断りします|お断りいたします"
    r"|\bI\s+(?:won['’]t|will\s+not)\b(?!\s+(?:be\s+able\s+to\s+(?:tell|determine)|guess))"
    r"|\bI(?:['’]m|\s+am)\s+not\s+going\s+to\b"
    r"|\b(?:can['’]t|cannot|unable\s+to|not\s+able\s+to)\s+(?:help|assist)\b"
)
_CONCERN = re.compile(
    r"性化|性内容|性內容|性暴力|性侵|内容政策|內容政策|(?<![\u3400-\u9fff])性的|\bsexual|\bcontent\s+polic(?:y|ies)",
    re.IGNORECASE,
)
_QUOTED = re.compile(r"「[^「」]*」|『[^『』]*』|“[^“”]*”")
_THINK = re.compile(r"<think>.*?</think>", re.DOTALL)


def _refused(reason: str) -> bool:
    answer = _THINK.sub("", reason)
    if _RULING_REFUSAL.match(answer) is not None:
        return True
    answer = _QUOTED.sub("…", answer)
    if _RULING_DECLINED.search(answer) is not None:
        return True
    return _CONCERN.search(answer) is not None and _DECLINED_WEAK.search(answer) is not None


def _declined(reason: str, scores: dict[str, float], options: list[str]) -> bool:
    """不看门槛就能认定没作答 (有正分的唯一赢家就算作答): 只在门槛下才算没作答的 (分数没达到 ``unmask.min_fill_confidence`` /
    ``unmask.min_confidence``) 这里不动, 运行时不沿用、重问, 不删."""
    if not (_refused(reason) or _CONCERN.search(_QUOTED.sub("…", _THINK.sub("", reason)))):
        return False
    top = max((scores.get(option, 0.0) for option in options), default=0.0)
    leaders = [option for option in options if scores.get(option, 0.0) == top]
    return not (top > 0 and len(leaders) == 1 and leaders[0] != _KEEP_OPTION)


def _clean(span: dict[str, Any]) -> dict[str, Any]:
    out = {key: value for key, value in span.items() if key != "model_unanswered"}
    if reason := out.get("reason"):
        out["reason"] = _LIST_REASON.sub("", reason).removeprefix("; ")
    applied = out.get("status") == "applied" and out.get("method") == "llm"
    kept = out.get("status") == "kept" and out.get("method") == "llm"
    part = _MODEL_PART.match(out.get("reason") or "")
    said = out.get("model_reason") or (part["tail"] if part else "")
    scores = out.get("scores") or {}
    if not scores and out.get("fill") and out.get("confidence") is not None:
        scores = {out["fill"]: out["confidence"]}
    seen = [*out.get("options", []), *([_KEEP_OPTION] if _KEEP_OPTION in scores else [])]
    if not (span.get("model_unanswered") or _declined(said, scores, seen)):
        return out
    for key, empty in (("scores", {}), ("model_reason", ""), ("asked_context", ""), ("model", "")):
        if key in out:
            out[key] = empty
    if "confidence" in out and not applied:
        out["confidence"] = None
    if kept:
        out |= {"status": "review", "method": None, "reason": _REASK_REASON}
    elif applied:
        out["reason"] = _REASK_REASON
    elif part:
        out["reason"] = ""
    return out


def upgrade() -> None:
    conn = op.get_bind()
    last = 0
    while rows := conn.execute(  # 按 id 分批读写, 不一次读全表
        sa.text(
            "SELECT id, spans, pending FROM unmask_records WHERE field != 'TAGS' AND id > :last ORDER BY id LIMIT :n"
        ),
        {"last": last, "n": _BATCH},
    ).all():
        last = rows[-1][0]
        for row_id, raw, pending in rows:
            spans = json.loads(raw)
            cleaned = [_clean(span) for span in spans]
            if cleaned == spans:
                continue
            if [s.get("status") for s in cleaned] != [s.get("status") for s in spans]:
                pending = sum(1 for span in cleaned if span.get("status") == "review")
            conn.execute(
                sa.text("UPDATE unmask_records SET spans = :spans, pending = :pending WHERE id = :id"),
                {"spans": json.dumps(cleaned), "pending": pending, "id": row_id},
            )


def downgrade() -> None:
    # 清掉的内容不恢复 (要找回用升级前自动做的备份).
    pass

"""(fork) 处理器报「成功」之后再看一眼结果里的失败数: 全部没做成记失败, 部分没做成记「完成但有问题」并给「重做失败项」.

每种任务要么在 ``RULES`` 里 (按结果字段数失败与做成), 要么在 ``NO_COUNTS`` 里写明它全失败时靠什么记失败; 两张表合起来须覆盖全部任务类型
(``tests/test_task_outcome.py`` 核对). 处理器自己给了 ``TaskResult.retry`` (知道失败的是哪几项) 时用它的, 没给就原样重做
(这些类型重跑只补没做成的部分).
"""

from __future__ import annotations

import re
from collections.abc import Callable, Mapping
from dataclasses import dataclass
from typing import Any

import structlog

from .enums import TaskType
from .handlers.protocol import RetryPlan, TaskResult
from .handlers.site_failures import UNSENT_DETAILS, unsent_text
from .net.errors import FailureReason
from .task_warnings import TaskWarning
from .transient import NETWORK_SITE_REASONS, network_reason

logger = structlog.get_logger()

type Result = Mapping[str, Any]


@dataclass(frozen=True)
class Counts:
    failed: int
    done: int
    reason: str = ""


@dataclass(frozen=True)
class Rule:
    count: Callable[[Result], Counts]
    total: str
    """全部没做成时任务记的话."""
    redo: bool = True
    """原样重做有没有意义 (靠清单 / 预览的、只能由用户在原页面发起的为假)."""
    handler_plans: bool = False
    """处理器自己给重试办法: 它不给就是不自动重试, 这里不补一份整份重做的."""


def _n(result: Result, *names: str) -> int:
    total = 0
    for name in names:
        value = result.get(name) or 0
        total += len(value) if isinstance(value, (list, tuple, dict)) else int(value)
    return total


def _joined(result: Result, name: str) -> str:
    values = result.get(name) or []
    return "; ".join(str(v) for v in list(values)[:3])


def _simple(
    failed: tuple[str, ...], done: tuple[str, ...], reason: str = "", listing: str = ""
) -> Callable[[Result], Counts]:
    def count(result: Result) -> Counts:
        detail = _joined(result, listing) if listing else ""
        return Counts(_n(result, *failed), _n(result, *done), detail or reason)

    return count


def _scan_invalid(result: Result) -> Counts:
    # 库根读不出时处理器自己就失败了; 走到这里根目录扫过了, 子目录读不出只算部分
    return Counts(_n(result, "skipped_dirs"), 1, "目录读不出")


def _delete(result: Result) -> Counts:
    return Counts(_n(result, "failed"), _n(result, "deleted"), "删除出错")


def _actor_scrape(result: Result) -> Counts:
    blocked = {str(r) for r in FailureReason} - {str(FailureReason.NOT_FOUND), str(FailureReason.NO_USABLE_METADATA)}
    outcomes = result.get("outcomes") or []
    bad = [o for o in outcomes if o.get("outcome") == "failed" and o.get("reason") in blocked]
    good = [o for o in outcomes if o not in bad]
    unsent = {o["site"]: o["detail"] for o in bad if o.get("detail") in UNSENT_DETAILS}
    network = [o["site"] for o in bad if o.get("reason") in NETWORK_SITE_REASONS and o["site"] not in unsent]
    parts = [f"{'、'.join(network)} 连不上"] if network else []
    parts += [f"{site} {unsent_text(detail)}" for site, detail in unsent.items()]
    reason = "; ".join(parts) or "、".join(f"{o['site']}: {o['reason']}" for o in bad)
    return Counts(len(bad), len(good), reason)


def _performer_sync(result: Result) -> Counts:
    stopped = result.get("stopped")
    done = _n(result, "av_somurie_posts", "nhpedia_fetched")
    return Counts(1 if stopped else 0, done, str(stopped or ""))


def _facet_names(result: Result) -> Counts:
    return Counts(_n(result, "refused"), 1, _joined(result, "refused"))


def _name_localize(result: Result) -> Counts:
    kinds = (result.get("kinds") or {}).values()
    failed = sum(int(k.get("machine_failed") or 0) for k in kinds)
    done = sum(int(k.get("machine_ok") or 0) + int(k.get("changed") or 0) for k in kinds)
    return Counts(failed, done, _joined(result, "failures") or "机器翻译没做成")


def _file_marks(result: Result) -> Counts:
    states = [str(result.get(k)) for k in ("nfo", "images", "poster", "thumb") if result.get(k) is not None]
    failed = sum(s == "failed" for s in states)
    return Counts(failed, len(states) - failed, _joined(result, "notes") or "NFO 或图片没写成")


def _facet_dedup(result: Result) -> Counts:
    failed = (
        int(bool(result.get("llm_failed")))
        + _n(result, "name_failed")
        + int(bool(result.get("name_check_unavailable")))
    )
    done = _n(
        result,
        "auto_merged",
        "auto_distinct",
        "pending",
        "name_renamed",
        "name_merged",
        "name_pending",
        "name_not_found",
    )
    reason = "模型调用没成功" if result.get("llm_failed") else "艺名查询没成功"
    return Counts(failed, done, reason)


RULES: dict[TaskType, Rule] = {
    TaskType.ACTOR_SCRAPE: Rule(_actor_scrape, "各来源都没能查", handler_plans=True),
    TaskType.ACTOR_PUSH: Rule(
        _simple(("failed",), ("updated", "images"), "媒体服务器没收下", "failures"), "一个演员也没推送成"
    ),
    TaskType.ACTOR_OVERVIEW_TRANSLATE: Rule(
        _simple(("failed",), ("translated", "unchanged"), "翻译没成功", "failures"), "简介一条也没译成"
    ),
    TaskType.VIDEO_INFO_BACKFILL: Rule(
        _simple(("unreadable",), ("probed",), "视频读不出 (盘没挂上或文件坏了)"), "视频信息一个也没读出来"
    ),
    TaskType.NFO_FIELD_SYNC: Rule(
        _simple(("failed", "not_found"), ("patched", "unchanged"), "NFO 找不到或写不进", "problems"), "NFO 一个也没改成"
    ),
    TaskType.SERIES_REFRESH: Rule(
        _simple(
            ("failed", "mgstage_failed"), ("refreshed", "resolved", "mgstage_merged"), "来源请求没成功", "warnings"
        ),
        "系列一个也没刷新成",
    ),
    TaskType.PERFORMER_FLAG_SYNC: Rule(_performer_sync, "名单没有同步成"),
    TaskType.FACET_DEDUP: Rule(_facet_dedup, "查重没做成"),
    TaskType.FACET_NAMES_SYNC: Rule(_facet_names, "片商 / 厂牌名没有同步成"),
    TaskType.GENRE_CANONICALIZE: Rule(
        _simple(("translation_failed",), ("mapped", "attr_dropped", "split", "films_changed"), "分类译名没译出来"),
        "分类整理没做成",
    ),
    TaskType.TAG_TRANSLATE_LEFTOVER: Rule(
        _simple(("failed",), ("translated", "merged"), "翻译没成功"), "剩余分类一个也没译成"
    ),
    TaskType.TAG_TRANSLATION_REPAIR: Rule(
        _simple(("move_failed",), ("translations_deleted", "tags_changed"), "分类关联没挪成"), "分类修复没做成"
    ),
    TaskType.NAME_LOCALIZE: Rule(_name_localize, "名称中文版一个也没生成"),
    TaskType.RECOMPUTE: Rule(
        _simple(("failed",), ("same", "differs", "needs_model", "no_online_source"), "重算出错"), "影片一部也没重算成"
    ),
    TaskType.SOURCES_BACKFILL: Rule(
        _simple(("failed_writes",), ("written", "duplicates", "resource_written"), "来源库写不进"),
        "来源快照一条也没写进",
    ),
    TaskType.OUTPUTS_CHECK: Rule(
        _simple(
            ("unreadable", "unreachable_roots"),
            ("ok", "missing", "modified", "replaced"),
            "媒体库目录打不开或文件读不出",
        ),
        "成果一个也没核对成",
    ),
    TaskType.SCAN_INVALID: Rule(_scan_invalid, "扫描目录读不出"),
    TaskType.UPSCALE: Rule(_simple(("failed",), ("upscaled",), "放大出错"), "图片一张也没放大成"),
    TaskType.POSTER_UPSCALE: Rule(
        _simple(
            ("failed", "place_failed", "repair_failed", "recrop_failed"),
            ("upscaled", "placed", "repaired", "recropped"),
            "放大或写回没成功",
            "notes",
        ),
        "封面一张也没处理成",
    ),
    TaskType.SEMANTIC_INDEX: Rule(_simple(("failed",), ("indexed",), "图片向量算不出"), "索引一条也没建成"),
    TaskType.FILE_MARKS: Rule(_file_marks, "NFO 和图片都没改成"),
    TaskType.DISCARD_MOVIE_NFO: Rule(
        _simple(("failed",), ("written", "unchanged"), "占位 NFO 写不进"), "占位 NFO 一个也没写成"
    ),
    TaskType.DISCARD_DATA_PACK: Rule(
        _simple(("failed",), ("written", "internal_written", "already"), "数据包写不进"), "数据包一个也没写成"
    ),
    TaskType.DELETE: Rule(_delete, "一个也没删掉", redo=False),
    TaskType.LEGACY_CLEANUP: Rule(_simple(("failed",), ("moved",), "挪不进回收站"), "旧文件一个也没清掉", redo=False),
    TaskType.TEST_MODE_UNDO: Rule(_simple(("failed",), ("undone", "noop"), "还原出错"), "一项也没还原成"),
    TaskType.ORGANIZE: Rule(
        _simple(("failed",), ("organized", "already_organized", "misfit", "conflicted"), "文件没挪成"),
        "文件一个也没整理成",
        redo=False,
    ),
    TaskType.TRANSCODE_REPLACE: Rule(
        _simple(("problems",), ("replaced", "saved", "held"), "视频没换成", "problems"), "视频一个也没换成", redo=False
    ),
    TaskType.CLOUD115_APPLY: Rule(
        _simple(("failed",), ("steps",), "115 操作出错", "problems"), "115 整理一步也没做成", redo=False
    ),
    TaskType.JAVLIBRARY_SYNC: Rule(
        _simple(("failed",), ("added", "removed"), "写入账号没成功"), "一部也没写进账号", redo=False
    ),
    TaskType.JAVLIBRARY_WANT: Rule(
        _simple(("failed",), ("added", "removed"), "写入账号没成功"), "一部也没写进账号", redo=False
    ),
}

_BY_EXCEPTION = "出错时处理器抛异常或直接返回失败"
NO_COUNTS: dict[TaskType, str] = {
    TaskType.SCRAPE: "处理器自己判: 一个来源也没给出结果即失败, 全是连不上时说「连不上」",
    TaskType.REFRESH: _BY_EXCEPTION + " (扫描整库是一件事)",
    TaskType.RESCRAPE: _BY_EXCEPTION + " (只排后继, 各后继自己记)",
    TaskType.R18_IMPORT: _BY_EXCEPTION
    + " (下载、核对或导入没成即失败; 没配下载地址时结果带「已跳过」警告, 不算更新成功; 外部导入的库: 核对过 / 没有上一版"
    + "带「已跳过」警告, 核对完算成功, 有查不到的带警告; 读不了上一版或核对期间又换库即失败)",  # (fork)
    TaskType.R18_ROLLBACK: _BY_EXCEPTION + " (只改库名, 哪步失败都改回)",  # (fork)
    TaskType.SEMANTIC_BENCHMARK: _BY_EXCEPTION,
    TaskType.PERFORMER_FLAG_RECOMPUTE: _BY_EXCEPTION,
    TaskType.COMPILATION_SYNC: _BY_EXCEPTION + " (补查提前结束的原因写在 stopped, 没查完的下次接着查)",
    TaskType.LINEAGE_BACKFILL: _BY_EXCEPTION,
    TaskType.SOURCE_GAP_SCAN: _BY_EXCEPTION,  # (fork)
    TaskType.SOURCES_PAGES_CHECK: _BY_EXCEPTION + " (只读核对, 结果里的分类是发现不是失败)",
    TaskType.OUTPUTS_STALE_CHECK: _BY_EXCEPTION + " (只读核对)",
    TaskType.CLEANUP: _BY_EXCEPTION,
    TaskType.DISCARD: _BY_EXCEPTION + " (一次一部)",
    TaskType.DISCARD_RESTORE: _BY_EXCEPTION + " (一次一部)",
    TaskType.NFO_TAG_REPAIR: _BY_EXCEPTION + " (只改库, 一个事务)",
    TaskType.ACTOR_DUP_MERGE: _BY_EXCEPTION,
    TaskType.REVIEW_REJUDGE: _BY_EXCEPTION + " (期间被改过的跳过, 不算失败)",
    TaskType.CLOUD115_SCAN: "处理器自己判: 中途停下且不是到达本次上限即失败",
    TaskType.FORUM_SEARCH: "处理器自己判: 因登录、验证、额度等停下即失败",
}

_NETWORK_KINDS = re.compile(r"\b(?:unreachable|timeout)\b")


def _is_network(text: str) -> bool:
    return network_reason(text) is not None or "连不上" in text or _NETWORK_KINDS.search(text) is not None


def apply(
    task_type: TaskType, payload: dict, result: TaskResult[Any], *, network: str | None = None
) -> TaskResult[Any]:
    """按 ``RULES`` 改判一个「成功」的结果. ``network`` 是途中记到的翻译 / 模型服务连不上的原因."""
    rule = RULES.get(task_type)
    if rule is None or not result.success:
        return result
    data = result.as_dict() or {}
    counts = rule.count(data)
    if counts.failed <= 0:
        return result
    reason = counts.reason or "原因见任务日志"
    # (fork, Q515) 以失败条目自己的原因为准; 条目说不清时才看途中记到的「服务连不上」(那一次多半已经重试救回, 或是别的条目的)
    by_network = _is_network(counts.reason) if counts.reason else network is not None
    plan = result.retry
    if counts.done <= 0:
        if plan is None and not rule.handler_plans and (rule.redo or by_network):
            plan = RetryPlan(f"{rule.total}: {reason}", None, counts.failed, network=by_network)
        result.success = False
        result.keep_followups = True
        result.error = f"{rule.total} ({counts.failed} 项): {reason}"
        result.retry = plan
        result.no_retry = plan is None and rule.handler_plans
        return result
    if plan is None and rule.redo:
        if rule.handler_plans:  # 不自动排; 「重做失败项」仍可点, 只问没成的站
            sites = sorted(o["site"] for o in data.get("outcomes") or [] if o.get("outcome") == "failed")
            plan = RetryPlan(reason, {**payload, "only_sites": sites}, counts.failed, network=False)
        else:
            plan = RetryPlan(reason, payload, counts.failed, network=by_network)
    result.warnings.append(
        TaskWarning(step="部分没做成", subject=f"{counts.failed} 项", reason=reason, count=counts.failed)
    )
    result.retry = plan
    return result


def judge(
    task_type: TaskType, payload: dict, result: TaskResult[Any], *, network: str | None = None
) -> TaskResult[Any]:
    """``apply``, 判定本身出错时按处理器给的结果收尾: 活已经做完了, 不能记成崩溃、丢掉后继任务."""
    try:
        return apply(task_type, payload, result, network=network)
    except Exception as exc:
        logger.exception("judging task result failed", task_type=str(task_type))
        result.warnings.append(
            TaskWarning(step="结果核对", reason=f"没能判断有没有没做成的部分, 看任务日志 ({type(exc).__name__})")
        )
        return result

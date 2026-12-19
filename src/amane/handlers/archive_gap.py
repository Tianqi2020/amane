"""(fork) 存档剧照兜底没做完 (限速 / 预算 / 存档不可达) 记成可补抓的缺口 (台账 Q214 的缺口机制, 第五批).

存档剧照兜底 (``media/archive_still``) 不是刮削站, 没有快照可打 ``_stale``. 这里把它当成一个名叫 ``wayback_stills`` 的兜底站记进
``rescue_failures`` (``handlers/rescue_failures.py``): 中途停下记失败行 (``timeout``), 之后跑完 (或存档答复没有快照) 就解决; 来源追溯的
站点缺口 (``lineage/site_gaps.py``, 站名 ``wayback_stills``) 因此列得出这些影片, 补抓用 ``ScrapePayload.only_sites=["wayback_stills"]``
重新走一遍图片物化 (已下到的命中缓存, 只补没下完的).

失败行的 ``wanted`` 是 ``INCOMPLETE`` (总算还空着): 已经下到几张时剧照字段不空, 不能靠「字段仍空」判断缺口还在.
失败原因取 ``handlers/rescue_failures.py::NO_REQUEST_REASONS`` 里的值, 不计入站点健康 (没有故障 / 恢复语义, 不触发批量自动补抓).
"""

from __future__ import annotations

from typing import TYPE_CHECKING, Any

import structlog

from ..media import archive_still as ast
from .rescue_failures import INCOMPLETE_FIELD

if TYPE_CHECKING:
    from ..media.stills_round import ExtrafanartReport

logger = structlog.get_logger(__name__)

ARCHIVE_SITE = "wayback_stills"
INCOMPLETE = INCOMPLETE_FIELD
"""``RescueFailure.wanted`` 里的特殊值: 没做完的存档兜底, 只要失败行没解决就算还缺."""

_REASONS = {
    ast.STOP_RATE_LIMITED: "cooldown",
    ast.STOP_QUEUE: "queue_timeout",
    ast.STOP_BUDGET: "archive_budget",
    ast.STOP_FAILED: "archive_failed",
}


def archive_gap_entry(report: ExtrafanartReport | None, *, had_gap: bool = False) -> dict[str, Any] | None:
    """存档兜底这次的结果 → ``rescue_report`` 里的一项 (``RescueSiteReport.to_dict`` 的形状); 没跑过返回 ``None``.

    ``had_gap``: 这部片之前记过没解决的 ``wayback_stills`` 缺口. 这次存档兜底没跑 (站点那边已把剧照下到) 而剧照确实到手时,
    给一条 accepted 把旧失败行解决掉 (否则站点缺口一直挂着); 剧照也没到手 (没有可补的) 给 not_found 同样关闭缺口; 没有旧缺口不出这一项, 免得每次刮削都多一行.
    """
    if report is None:
        return None
    if not report.archive_ran:
        if not had_gap:
            return None
        # 旧缺口: 剧照已到手算补齐 (accepted); 存档兜底这次没跑 (没有候选地址 / 没有可补的剧照) 而一张也没有 =
        # 本来就没有可补的, 给一个明确的「查无」结果让缺口关闭 (原来返回 ``None``, 缺口永远挂着、补抓清单反复排, 日志核对 §7 / 台账).
        status, reason = ("accepted", None) if report.obtained > 0 else ("not_found", None)
        if status == "not_found":
            logger.info("archive stills gap closed: nothing to fill")
    elif report.archive_stop is not None:
        status, reason = "timeout", _REASONS.get(report.archive_stop, "archive_failed")
    else:
        status, reason = ("accepted" if report.archived else "not_found"), None
    return {
        "triggers": [],
        "site": ARCHIVE_SITE,
        "key": ARCHIVE_SITE,
        "status": status,
        "reason": reason,
        "fields": [],
        "queue_seconds": None,
    }

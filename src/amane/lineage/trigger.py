"""(fork) 演员表改动由什么触发 (Q336, ``cast_changes.triggered_by``): 刮削 / 离线采用 / 规则重跑 / 共演待审 / 手改 / 改名 / 拆分 / 别名改挂 / 改连接.

**负责: S1 记录底座** (本文件只有签名与说明; 分工见 ``lineage/cast_changes.py`` 顶部).

两种用法:

- **写入时** (``trigger_for_task``): 刮削处理器在写库那一刻知道任务号与载荷. 离线采用的载荷带 ``ScrapePayload.adopt_run_id``
  (``handlers/rule_rerun.py::adopt_payload`` 与 ``POST /api/recompute/adopt`` 填, S3), 再从 ``recompute_runs.params`` 取 ``rule_change_ids``;
  没有 ``adopt_run_id`` 的 ``offline`` 刮削沿任务链找 (同补记).
- **补记时** (``resolve_trigger``): 任务记录可能只在备份里. 由补记 (S4) 把现库与各备份里读到的任务行整理成 ``TaskInfo`` 交进来,
  这里只做纯计算: 采用任务 → 链根 (``root_task_id``) / 同组里的 RECOMPUTE 任务 → 结果里的 ``run_id`` → 运行参数里的 ``rule_change_ids``,
  或 ``rule_change_reruns`` (``run_id`` → 登记编号).

非刮削路径 (``flush_scope``) 用 ``trigger_for_origin``: ``ORIGIN_REASONS`` 给出种类, ``annotate_cast(refs=...)`` 给的引用进 ``refs``.
"""

from __future__ import annotations

from collections.abc import Mapping, Sequence
from dataclasses import dataclass
from typing import TYPE_CHECKING, Any

from .cast_changes import CastTrigger

if TYPE_CHECKING:
    from ..db.repository import Repository
    from .store import LineageStore


@dataclass(frozen=True, slots=True, kw_only=True)
class TaskInfo:
    """一条任务记录 (现库或某个备份里的 ``tasks`` 行), 补记时按任务号汇总后交给 ``resolve_trigger``."""

    id: int
    type: str
    """``TaskType`` 取值 (``scrape`` / ``recompute`` ...)."""
    payload: Mapping[str, Any]
    result: Mapping[str, Any] | None = None
    root_task_id: int | None = None
    group_id: int | None = None
    operator: str | None = None
    created_at: str | None = None
    found_in: str = "live"
    """从哪里读到的: ``live`` (现库) 或备份文件名 (不含路径); 进 ``evidence_from`` (``task_result:<号>@<出处>``)."""


def resolve_trigger(
    task_id: int | None,
    *,
    tasks: Mapping[int, TaskInfo],
    runs: Mapping[str, Mapping[str, Any]] | None = None,
    reruns: Mapping[str, Sequence[str]] | None = None,
    source: str = "scrape",
) -> CastTrigger:
    """按任务链推出触发 (纯函数, S1 实现).

    - ``tasks``: 任务号 → ``TaskInfo`` (现库与备份合在一起, 同号以现库为准).
    - ``runs``: ``run_id`` → ``recompute_runs.params`` (JSON 解开).
    - ``reruns``: ``run_id`` → 这次运行落到的规则登记编号 (``rule_change_reruns``).
    - ``source``: 这批 ``field_values`` 的写入路径; 不是 ``scrape`` 时按 ``trigger_for_origin`` 的口径.

    种类: 载荷 ``offline`` 为真 → ``adopt``; 再找得到 ``rule_change_ids`` → ``rule_rerun``; 否则 ``scrape``. 任务号找不到时种类照 ``source`` 定,
    其余字段留空 (调用方据此把可信度降为 ``unknown`` / ``reconstructed``).
    """
    raise NotImplementedError("S1: lineage/trigger.py::resolve_trigger")


async def trigger_for_task(
    repo: Repository,
    store: LineageStore | None,
    task_id: int | None,
    *,
    adopt_run_id: str | None = None,
    operator: str | None = None,
    approval: str | None = None,
) -> CastTrigger:
    """写入时的触发 (S1 实现): 读当前任务与它的链 (``repo.get_task``), ``adopt_run_id`` 给了就直接用它查 ``recompute_runs.params``;
    ``operator`` / ``approval`` 缺省取 ``operator_context`` 当前值 (任务里是 ``task:<号>``). 读不到的字段留空, 不抛异常."""
    raise NotImplementedError("S1: lineage/trigger.py::trigger_for_task")


def trigger_for_origin(
    origin: str,
    *,
    task_id: int | None = None,
    operator: str | None = None,
    approval: str | None = None,
    refs: Mapping[str, Any] | None = None,
) -> CastTrigger:
    """``flush_scope`` 路径与共演待审的触发 (纯函数, S1 实现): 种类取 ``ORIGIN_REASONS[origin]`` 的第二项; 共演待审 (``costar_decision``)、
    共演重审 (``rejudge``) 直接用同名种类; 表里没有的 origin 记 ``other``. ``refs`` 里总写 ``origin``."""
    raise NotImplementedError("S1: lineage/trigger.py::trigger_for_origin")


async def load_runs(store: LineageStore, run_ids: Sequence[str]) -> dict[str, dict[str, Any]]:
    """``run_id`` → 当前 ``recompute_runs`` 行的 ``params`` (JSON 解开); 第二层没建或查不到的不出现 (S1 实现, S4 也用)."""
    raise NotImplementedError("S1: lineage/trigger.py::load_runs")


__all__ = ["TaskInfo", "load_runs", "resolve_trigger", "trigger_for_origin", "trigger_for_task"]

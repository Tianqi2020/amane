from datetime import datetime
from typing import TYPE_CHECKING

from pydantic import BaseModel, Field, model_validator

from ...db import RoutineType, Schedule
from ...utils.model import create_partial_model
from .tasks import (
    CleanupSubmission,
    PosterUpscaleSubmission,
    R18ImportSubmission,
    RescrapeSubmission,
    RoutineSubmission,
    SemanticIndexSubmission,
    SeriesRefreshSubmission,
    UpscaleSubmission,
)

_CRON_DESCRIPTION = (
    "5 段 cron 表达式 (分 时 日 月 星期), 按服务所在机器的本机时间解释 (含夏令时), 不是 UTC. "
    "应用停机期间错过的那一次会在启动后补跑一次."
)


ROUTINE_SUBMISSION_FIELDS: dict[RoutineType, frozenset[str]] = {
    RoutineType(t): frozenset(cls.model_fields)
    for t, cls in {
        "cleanup": CleanupSubmission,
        "upscale": UpscaleSubmission,
        "r18_import": R18ImportSubmission,
        "rescrape": RescrapeSubmission,
        "semantic_index": SemanticIndexSubmission,
        "series_refresh": SeriesRefreshSubmission,
        "poster_upscale": PosterUpscaleSubmission,
    }.items()
}
"""按计划类型列出提交模型认的字段, 读库里存的旧载荷时据此丢掉未知键."""


class ScheduleCreateRequest(BaseModel):
    name: str | None = None
    cron: str = Field(description=_CRON_DESCRIPTION)
    enabled: bool = True
    submission: RoutineSubmission


if TYPE_CHECKING:

    class ScheduleUpdateFields(BaseModel):
        """类型检查视图; 运行时由 create_partial_model 从 Schedule 派生."""

        name: str | None = None
        cron: str | None = None
        enabled: bool | None = None


# repo 可写的外部字段: name/cron/enabled; last_run/next_run/cron_local 由服务端维护, id 只读. 提交 cron 时 cron_local 置真.
ScheduleUpdateFields = create_partial_model(
    Schedule,
    fields=("name", "cron", "enabled"),
    partial_cls_name="ScheduleUpdateFields",
    json_schema_extras={"cron": {"description": _CRON_DESCRIPTION}},
)


class ScheduleUpdateRequest(ScheduleUpdateFields):
    """PATCH 请求体. ``submission`` 由路由校验后写入 payload, 其 type 须与计划的 task_type 一致;
    修改 task_type 须删除后重建."""

    submission: RoutineSubmission | None = Field(default=None, description="新的任务参数; type 须与原任务类型一致")


class ScheduleResponse(BaseModel):
    id: int
    name: str | None = None
    cron: str = Field(description=_CRON_DESCRIPTION)
    cron_local: bool = Field(description="假表示旧计划的 cron 按 UTC 解释, 首次修改 cron 后变为本机时间.")
    task_type: RoutineType
    payload: RoutineSubmission
    enabled: bool
    last_run: datetime | None = None
    next_run: datetime | None = None

    @model_validator(mode="before")
    @classmethod
    def _payload_type_from_task(cls, data: object) -> object:
        """JSON 列缺 discriminator 时用 task_type; 缺字段随后由 RoutineSubmission 默认值补齐."""
        if not isinstance(data, dict):
            return data
        task_type = data.get("task_type")
        payload = data.get("payload")
        if task_type is None or isinstance(payload, BaseModel):
            return data
        if payload is not None and not isinstance(payload, dict):
            return data
        # 库里存的旧载荷可能带已废弃的字段; 提交入口拒绝未知字段, 读出来时不能因此失败.
        known = ROUTINE_SUBMISSION_FIELDS.get(RoutineType(task_type), frozenset())
        kept = {k: v for k, v in (payload or {}).items() if k in known or not known}
        return {**data, "payload": {**kept, "type": RoutineType(task_type)}}


class ScheduleListResponse(BaseModel):
    items: list[ScheduleResponse]
    total: int

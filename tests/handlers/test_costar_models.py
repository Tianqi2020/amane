"""(fork) 任务结果与接口里共演 / 兜底依据的取值, 和聚合层的枚举一一对应 (少一个, 整个刮削任务的结果就校验不过)."""

from typing import Any, get_args

import pytest

from amane.aggregate.rescue import CostarReason, CostarStatus, RescueNoteKind, RescueStatus
from amane.api.models.costars import CostarItem
from amane.handlers.models import CostarEntry, RescueNote, RescueSiteReport


def _literals(annotation: Any) -> set[str]:
    out: set[str] = set()
    for arg in get_args(annotation):
        out |= {arg} if isinstance(arg, str) else _literals(arg)
    return out


@pytest.mark.parametrize(
    ("model", "field", "enum"),
    [
        (CostarEntry, "status", CostarStatus),
        (CostarEntry, "reason", CostarReason),
        (CostarItem, "status", CostarStatus),
        (CostarItem, "reason", CostarReason),
        (RescueNote, "kind", RescueNoteKind),
        (RescueSiteReport, "status", RescueStatus),
    ],
)
def test_result_models_accept_every_verdict(model: Any, field: str, enum: Any) -> None:
    allowed = _literals(model.model_fields[field].annotation)
    missing = {item.value for item in enum} - allowed
    assert not missing

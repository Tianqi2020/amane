"""处理器取「当前最新热配置及由它建出的对象」的来源.

任务执行期间设置可能被保存; 处理器在任务的步骤 / 单项开始前经来源重取, 不沿用构造时那份.
生产由 ``app/runtime.py`` 提供实时来源; 处理器没注入时退回构造时的固定值 (测试与精简构造).
"""

from __future__ import annotations

from typing import TYPE_CHECKING, Protocol

from ..observability import current, get_task_id
from ..observability.provenance import STAGE_RULES, ProvenanceStage, changed_paths

if TYPE_CHECKING:
    from collections.abc import Iterable

    from ..config import HotSettings
    from ..llm import Translator
    from ..net.http import WebClient


class HotSource(Protocol):
    def hot(self) -> HotSettings:
        """当前最新热配置."""
        ...

    def translator(self) -> Translator | None:
        """由当前最新配置建出的翻译器; 未启用或缺密钥时为 None."""
        ...

    def web_client(self) -> WebClient | None:
        """当前网络栈的 WebClient."""
        ...


# 各步骤除 STAGE_RULES 之外还会读到的设置 (只决定取得多快 / 走哪条线路, 不进来历).
TRANSLATE_SCOPES: tuple[str, ...] = (
    *STAGE_RULES[ProvenanceStage.TRANSLATE],
    "llm.rate_limit",
    "llm.max_concurrency",
    "llm.timeout",
    "network.proxy",
)
IMAGES_SCOPES: tuple[str, ...] = (*STAGE_RULES[ProvenanceStage.IMAGES], "network")


def log_hot_change(
    step: str,
    start: HotSettings,
    now: HotSettings,
    scopes: Iterable[str],
    *,
    object_replaced: bool = False,
    **context: object,
) -> bool:
    """这一步 / 这一项取到的设置与任务开始时不同: 记一条 info (只列变了的路径, 不含值). 返回是否记了.

    脱敏后密钥只剩「是否已配置」, 轮换密钥不改变路径比对的结果; ``object_replaced`` 为真表示由设置建出的对象
    (翻译器) 已换新, 此时即使路径没有差别也记一条.
    """
    paths = [] if now is start else changed_paths(start, now, scopes)
    if not paths and not object_replaced:
        return False
    current().info(
        "settings changed during task",
        task_id=get_task_id(),
        step=step,
        changed=paths,
        object_replaced=object_replaced,
        **context,
    )
    return True

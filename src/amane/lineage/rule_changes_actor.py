"""(fork) 演员规则的路径表. 登记本身仍写在 ``rule_changes.py`` (``subject="actor"`` 的 ``RuleChange``).

**改了下面 ``ACTOR_RULE_PATHS`` 里的文件就要在 ``RULE_CHANGES`` 里登记一条演员规则**, 确实不改变已有演员取值的在 PR 正文写
``rule-change(actor): none <理由>`` (CI 由 ``scripts/check_rule_registration.py`` 检查). 只放纯数据、只用标准库: CI 脚本不装依赖, 直接执行本文件取路径.
"""

from __future__ import annotations

ACTOR_RULE_PATHS: tuple[str, ...] = (
    "src/amane/aggregate/actor",
    "src/amane/crawlers/actor/",
    "src/amane/handlers/actor_",
    "src/amane/db/actor_lookup.py",
)
"""影响演员取值的规则所在 (前缀匹配)."""

ACTOR_RULE_EXCLUDES: tuple[str, ...] = (
    r"/crawlers/actor/(?:__init__|registry)\.py$",
    r"/handlers/actor_(?:defer|enqueue|organize_followup|push|retry|javdb_gate)\.py$",
)
"""排队、推送、限速之类与取值无关的文件."""

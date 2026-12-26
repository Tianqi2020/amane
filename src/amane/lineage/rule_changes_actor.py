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
    "src/amane/db/repos/actor_identity_evidence.py",
    "src/amane/db/repos/actor_page_claims.py",
    "src/amane/sources/reparse_actor.py",
    # 定展示名
    "src/amane/aggregate/latest_stage_name.py",
    "src/amane/aggregate/film_name_credits.py",
    "src/amane/aggregate/official_cast.py",
    "src/amane/aggregate/given_name.py",
    # 名字清洗、比对与认页, 生日取值, 简介清洗
    "src/amane/aggregate/alias_hygiene.py",
    "src/amane/aggregate/name_keyed_pages.py",
    "src/amane/aggregate/name_strength.py",
    "src/amane/aggregate/page_claims.py",
    "src/amane/aggregate/birthday_",
    "src/amane/parsing/actor_",
    "src/amane/parsing/alias_clean.py",
    "src/amane/parsing/bio_",
    "src/amane/utils/name_key.py",
    "src/amane/utils/name_variants.py",
    "src/amane/utils/jp_variants.py",
)
"""影响演员取值的规则所在 (前缀匹配)."""

ACTOR_RULE_EXCLUDES: tuple[str, ...] = (
    r"/crawlers/actor/(?:__init__|registry)\.py$",
    r"/handlers/actor_(?:defer|enqueue|image_retry|organize_followup|push|retry|javdb_gate)\.py$",
)
"""排队、推送、限速之类与取值无关的文件."""

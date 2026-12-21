"""刮削来历: 各步骤用到的设置值与指纹.

``STAGE_RULES`` 是「步骤 -> 影响它的设置路径」的契约: 路径取自 ``HotSettings.model_dump(mode="json")``,
以 ``.`` 分隔; ``*`` 匹配该层全部键, ``a|b`` 匹配其中任一键; 路径落在子树上时取整棵子树, 展平为叶子路径.
改动某个设置的归属 (进入或离开某步骤) 必须同步修改本表与 docs/dev/data-model.md 的「刮削来历」一节.

不进任何步骤的设置 (不影响结果, 改动后无需重做):

- 网络与调度: ``network.*``、``worker.*``、``watcher.*``、``logging.*``、``llm.rate_limit|max_concurrency|timeout``、
  ``nfo_import.rate_limit|cli_*``、站点的 ``use_proxy|proxy|use_browser|browser_backend|rate_limit``、``sr.*`` (刮削不再超分);
  它们只决定能否取到、取得多快, 不决定取到什么.
- 凭据: ``api_key``、``cookie``、``api_token``、``r18.read_password``; 脱敏后只剩「是否已配置」, 轮换凭据不改变指纹.
- 其它功能: ``agent.*``、``media_server.*``、``discard.*``、``semantic.*``、``facet_dedup.*``、``actor_scraping.*``、
  ``feature_tags.*``、``library_defaults.*``、``test_mode.*``、站点的 ``languages`` (仅演员资料的维基取词条用).
- ``rating.*``: 综合评分由仓库经 ``rating_config`` 读取进程内当前值, 不属于处理器持有的那份设置.
- ``scraping.keep_existing_images`` 与 ``nfo.series_folder_check|duplicate_check|gate_disabled_kinds|backup_existing``: 只决定整理是否执行,
  不决定写出什么.
- ``nfo_import.auto_on_scrape``: 决定本次是否进入旧 NFO 导入, 步骤一旦记录, 它必然已生效.
"""

from __future__ import annotations

import hashlib
import json
from dataclasses import dataclass
from enum import StrEnum
from typing import TYPE_CHECKING, Any

from .redact import redact_hot

if TYPE_CHECKING:
    from collections.abc import Iterable, Mapping

    from ..config import HotSettings

FINGERPRINT_LENGTH = 12


class ProvenanceStage(StrEnum):
    AGGREGATE = "aggregate"
    """查站与字段汇总."""
    TRANSLATE = "translate"
    IMAGES = "images"
    LEGACY_NFO = "legacy_nfo"
    NFO_WRITE = "nfo_write"
    """整理写 NFO."""


STAGE_RULES: dict[ProvenanceStage, tuple[str, ...]] = {
    ProvenanceStage.AGGREGATE: (
        "scraping.content_routes",
        "scraping.rescue_routes",
        "scraping.costar_supplement",
        "scraping.field_priority",
        "scraping.field_blacklist",
        "scraping.preferred_sites",
        "scraping.preferred_fields",
        "scraping.field_language",
        "scraping.site_config.*.base_url",
        "scraping.site_config.*.official_routes",
        "scraping.site_config.*.route_by_number",
        "scraping.site_config.*.fallback_route",
        "scraping.site_config.*.extra_number_prefixes",
        "r18.dsn",
        "r18.db_name",
        "plugins",
        # 打码还原在旧 NFO 导入之后、翻译之前改写标题、系列、简介原文.
        "unmask",
    ),
    # 标签翻译开启与否、目标字形同时影响写库归并 (``HotSettings.tag_glyph_target``), 故 field_language 的三项也在此.
    ProvenanceStage.TRANSLATE: (
        "llm.enabled",
        "llm.api_key",
        "llm.translate_fields",
        "llm.system_prompt",
        "llm.field_prompts",
        "llm.api_type",
        "llm.base_url",
        "llm.model",
        "llm.english_model",  # (fork) 罗马字原文改用的模型
        "scraping.field_language.title",
        "scraping.field_language.plot",
        "scraping.field_language.tags",
    ),
    # 角标在整理落盘时叠加. 刮削不再超分: ``sr.*`` 只由批量超分 (``handlers/poster_upscale.py``) 使用,
    # 所用参数记在资源的 ``sr`` 标记里, 参数变了由该任务的 force 重做, 不进来历.
    ProvenanceStage.IMAGES: (
        "scraping.download_resources",
        "scraping.crop_poster",
        "scraping.verify_cover",
        "scraping.poster_ratio",
        "scraping.cover_ratio_tolerance",
        "scraping.poster_ratio_tolerance",
        "scraping.poster_crop_skip_ratio",
        "scraping.jpeg_quality",
        "watermark",
    ),
    ProvenanceStage.LEGACY_NFO: (
        "nfo_import.llm_enabled",
        "nfo_import.provider",
        "nfo_import.api_key",
        "nfo_import.api_type",
        "nfo_import.base_url",
        "nfo_import.model",
        "nfo_import.min_confidence",
    ),
    ProvenanceStage.NFO_WRITE: (
        "nfo.tags",
        "nfo.write_set",
        "nfo.male_actors",
        "nfo.lockdata",
        "nfo.mpaa",
    ),
}


@dataclass(frozen=True, slots=True)
class StageSnapshot:
    fingerprint: str
    values: dict[str, Any]
    """脱敏后的设置值, 键为展平的叶子路径."""


def _walk(node: object, segments: tuple[str, ...], prefix: str, out: dict[str, Any]) -> None:
    if not segments:
        _flatten(node, prefix, out)
        return
    if not isinstance(node, dict):
        return
    head, rest = segments[0], segments[1:]
    keys = list(node) if head == "*" else [key for key in head.split("|") if key in node]
    for key in keys:
        _walk(node[key], rest, f"{prefix}.{key}" if prefix else str(key), out)


def _flatten(node: object, prefix: str, out: dict[str, Any]) -> None:
    if isinstance(node, dict) and node:
        for key, value in node.items():
            _flatten(value, f"{prefix}.{key}", out)
        return
    out[prefix] = node


def _extract(dump: dict[str, Any], rules: Iterable[str]) -> dict[str, Any]:
    out: dict[str, Any] = {}
    for rule in rules:
        _walk(dump, tuple(rule.split(".")), "", out)
    return out


def fingerprint_of(values: Mapping[str, Any]) -> str:
    canonical = json.dumps(values, sort_keys=True, ensure_ascii=False, separators=(",", ":"))
    return hashlib.sha256(canonical.encode("utf-8")).hexdigest()[:FINGERPRINT_LENGTH]


def snapshots(
    hot: HotSettings, stages: Iterable[ProvenanceStage] | None = None
) -> dict[ProvenanceStage, StageSnapshot]:
    """按 ``STAGE_RULES`` 取各步骤的设置值与指纹; 先整体脱敏, 指纹与保存的值同口径."""
    dump = redact_hot(hot.model_dump(mode="json"))
    out: dict[ProvenanceStage, StageSnapshot] = {}
    for stage in stages if stages is not None else ProvenanceStage:
        values = _extract(dump, STAGE_RULES[stage])
        out[stage] = StageSnapshot(fingerprint=fingerprint_of(values), values=values)
    return out


def changed_keys(recorded: Mapping[str, Any], current: Mapping[str, Any]) -> list[str]:
    """两份设置值中取值不同 (含一侧缺失) 的叶子路径, 升序."""
    return sorted(key for key in recorded.keys() | current.keys() if recorded.get(key) != current.get(key))


def changed_paths(old: HotSettings, new: HotSettings, scopes: Iterable[str]) -> list[str]:
    """两份设置在 ``scopes`` 路径 (写法同 ``STAGE_RULES``) 下取值不同的叶子路径, 升序; 先脱敏, 所以只反映是否已配置."""
    if old is new:
        return []
    rules = tuple(scopes)
    # 只导出 scopes 涉及的顶层分节再脱敏 (刮削每步都要比一次, 整份导出 + 深拷贝是离线重算的热点); 取值与整份导出时相同.
    heads = {rule.split(".", 1)[0] for rule in rules}
    include = (
        None
        if "*" in heads
        else {head for head in heads if "|" not in head}
        | {key for head in heads if "|" in head for key in head.split("|")}
    )
    old_dump = redact_hot(old.model_dump(mode="json", include=include))
    new_dump = redact_hot(new.model_dump(mode="json", include=include))
    return changed_keys(_extract(old_dump, rules), _extract(new_dump, rules))

"""(fork) 兜底站「固定失败」的判定 (纯函数, 不碰库): 重试也不会变好的失败, 记成固定失败, 不再自动重试.

暂时失败 (429、网络、5xx、质询、超时、没发请求) 照旧按退避自动重试并显示下次重试时间; 固定失败留在失败清单里 (界面标「固定失败 (原因)」),
不排自动补抓, 也不在补抓清单的默认状态里, 用户要重试时手动点 (补抓清单传 ``states=["permanent"]``, 或在任务上重试).

目前认定的固定失败:

* ``hmv`` 的 ``age_verification``: 年龄确认拿到的是空壳页, 不是 cookie 过期, 重试拿到的还是同一页. 仍按影片记固定失败 (不自动重试), 但照样计站点健康
  (``db/repos/rescue_failures.py``): 同一时段多部片同时出现、连续失败达到故障阈值时转成站点故障 (全站改了年龄验证机制时要能告警);
  站点之后恢复 (有答复) 时, 这类行转回暂时失败 (``revive_reasons``) 随恢复补抓重试;
* 存档站 (``wayback_dmm`` / ``wayback_official`` / ``wayback_mgstage``) 的 ``not_found``: 存档页不是该作品的详情页 / 存档里没有这部片.
"""

from __future__ import annotations

PERMANENT_STATUS = "permanent"
"""``RescueFailure.status`` 里表示固定失败的取值 (请求出错用 ``failed`` / ``timeout``)."""

_PERMANENT_REASONS: frozenset[tuple[str, str]] = frozenset({("hmv", "age_verification")})
"""(站, 失败原因): 请求失败 (``failed``) 且是这个原因时算固定失败."""
ARCHIVE_NOT_FOUND_SITES = frozenset({"wayback_dmm", "wayback_official", "wayback_mgstage"})
"""存档站: 答复「查无此片 / 存档页不是该作品」对一部之前记过失败的片算固定失败 (重试存档也不会多出这一页)."""
NOT_FOUND = "not_found"


def permanent_failure_reason(site: str, status: str, reason: str | None) -> str | None:
    """这次站点结果是不是固定失败; 是则返回原因 (界面显示「固定失败 (原因)」), 否则 ``None``."""
    if status == "failed" and reason is not None and (site, reason) in _PERMANENT_REASONS:
        return reason
    if status == NOT_FOUND and site in ARCHIVE_NOT_FOUND_SITES:
        return NOT_FOUND
    return None


def revive_reasons(site: str) -> list[str]:
    """站点恢复后要从固定失败转回暂时失败的失败原因 (只有 ``_PERMANENT_REASONS`` 里的请求失败类; 存档站「查无此片」是答复, 不转)."""
    return sorted(reason for s, reason in _PERMANENT_REASONS if s == site)


def is_permanent_row(status: str) -> bool:
    return status == PERMANENT_STATUS

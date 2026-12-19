"""(fork) 缓存模式下「同号挑片」的快照有效性.

旧代码的来源只取搜索结果的第一条 (或按不全的候选挑), 同一个番号被别的片商复用时, 快照可能是另一部片 (SKSK-003 / BUG-023).
改代码后先用缓存重算的规矩下, 这类快照会被原样复用, 新的挑片规则永远跑不到. 这里给出判定:

- 能按证据挑片的来源 (``Crawler.picks_by_file_evidence``) 在知道文件时长时取到的结果, 快照里记 ``same_number_check``
  (取时的文件时长), 表示「按证据挑过」. 之后缓存模式照常复用, 不因片长不贴合反复请求 (MGS 加长版这类片长本来就对不上的片很多).
- 没有这个记号 (旧代码留下的) 的快照, 有「可能是另一部片」的迹象时, 缓存模式先重新请求一次 (请求不到才退回旧快照),
  让新规则在同号的全部条目里重新挑. 迹象是: 片长超出片长核对容差 (SKSK-003: 114 分对文件 142 分); 或片长在容差内但不贴合
  (``editions.tight_runtime``: 差超过 ``max(3 分, 3%)``), 而这部片的别的来源快照片长贴合文件、发行年份与它差一年以上
  (BUG-023: dmm 2008 年 120 分对文件 130 分, javdb 2018 年 131 分).
  只是片长不贴合 (DVD 与配信差几分钟、MGS 加长版) 不算, 免得改代码后大半个库都要重新请求 (开发库 12-17: N 部对 309+29 部).
- 本机镜像 (``Crawler.local_mirror``, r18dev) 重新查询不走网络, 没有记号就重新挑一次: 片长碰巧贴合旧片的也能纠正
  (ABF-083: 文件 153 分是 MGS 加长版, r18dev 快照是 2015 年 150 分的旧片).
"""

from __future__ import annotations

import re
from collections.abc import Iterable, Mapping, Sequence
from typing import Any

from ..crawlers.editions import tight_runtime
from ..crawlers.models import FileDuration

CHECK_KEY = "same_number_check"

#: 记号里的文件时长与这次的相差不超过这么多秒算同一个文件.
SAME_FILE_SECONDS = 60.0


def check_note(file_duration: FileDuration) -> dict[str, float]:
    """取结果时的记号: 当时的文件时长 (分钟, 一位小数)."""
    return {"file_minutes": round(file_duration.seconds / 60, 1)}


def checked_for(snapshot: Mapping[str, Any], file_duration: FileDuration) -> bool:
    """快照是按这个文件的时长挑过的."""
    note = snapshot.get(CHECK_KEY)
    if not isinstance(note, Mapping):
        return False
    minutes = note.get("file_minutes")
    return isinstance(minutes, int | float) and abs(minutes * 60 - file_duration.seconds) <= SAME_FILE_SECONDS


def _year(snapshot: Mapping[str, Any]) -> int | None:
    match = re.match(r"(\d{4})", str(snapshot.get("release") or ""))
    return int(match.group(1)) if match else None


def needs_recheck(
    snapshot: Mapping[str, Any],
    file_duration: FileDuration | None,
    picks_by_evidence: bool,
    others: Iterable[Mapping[str, Any]] = (),
    *,
    local: bool = False,
) -> bool:
    """缓存模式要不要先重新请求一次: 来源能按证据挑片、知道文件时长、快照没按这个文件挑过, 且有可能是另一部片的迹象 (见模块说明).

    ``others`` 是这部片其余来源的快照; ``local`` 为真 (本机镜像) 时没按这个文件挑过就重新挑."""
    if not picks_by_evidence or file_duration is None or file_duration.seconds <= 0:
        return False
    if checked_for(snapshot, file_duration):
        return False
    if local:
        return True
    runtime = snapshot.get("runtime")
    if not isinstance(runtime, int) or runtime <= 0 or tight_runtime(runtime, file_duration):
        return False
    if file_duration.matches(runtime) is False:
        return True
    year = _year(snapshot)
    if year is None:
        return False
    for other in others:
        other_runtime = other.get("runtime")
        other_year = _year(other)
        if (
            other is not snapshot
            and isinstance(other_runtime, int)
            and other_runtime > 0
            and tight_runtime(other_runtime, file_duration)
            and other_year is not None
            and abs(other_year - year) > 1
        ):
            return True
    return False


def same_number_states(
    raw: Mapping[str, Any],
    undecided: Sequence[Mapping[str, Any]] = (),
    rescrape: Mapping[str, Sequence[str]] | None = None,
    rescrape_hints: Mapping[str, Mapping[str, Any]] | None = None,
) -> dict[str, dict[str, Any]]:
    """各站同号多部片的挑片结果 (站键 -> 状态), 离线重算导出各站状态用: ``picked`` 按文件时长挑过 (快照带 ``same_number_check``,
    ``file_minutes`` 是当时的文件时长, ``url`` 是选中的商品页) / ``undecided`` 同号分不清 (快照标了 ``_stale.reason = ambiguous``,
    或本次来源报告了「未定」) / ``needs_rescrape`` 跨站一致性判定这个站选错了片, 但这次只读缓存不能联网重取 (``rescrape``: 站名 ->
    胜出的片里的站; ``rescrape_hints``: 站名 -> 胜出那部片的线索, 记在 ``hint``), 要定向重刮才能纠正 (``POST /api/recompute/rescrape``). 挑片依据 (``Selection.basis``) 只写日志, 不留在快照里."""
    out: dict[str, dict[str, Any]] = {}
    for key, snap in raw.items():
        if not isinstance(snap, Mapping):
            continue
        mark = snap.get("_stale")
        if isinstance(mark, Mapping) and mark.get("reason") == "ambiguous":
            out[key] = {"status": "undecided"}
        elif isinstance(note := snap.get(CHECK_KEY), Mapping) and note:
            out[key] = {
                "status": "picked",
                "file_minutes": note.get("file_minutes"),
                **({"url": snap["source_url"]} if snap.get("source_url") else {}),
            }
    for item in undecided:
        out[str(item["site"])] = {
            "status": "undecided",
            "candidates": [str(d.get("online")) for d in item.get("differences", ()) if d.get("online")],
        }
    for site, winner in (rescrape or {}).items():
        keys = [key for key in raw if key.split(":", 1)[0] == site] or [site]
        for key in keys:
            out[key] = {"status": "needs_rescrape", "winner_sites": list(winner)}
            if hint := (rescrape_hints or {}).get(site):
                out[key]["hint"] = dict(hint)  # 胜出那部片的线索: 定向重刮第一次请求就带上, 不用先取错再重取一次
    return out

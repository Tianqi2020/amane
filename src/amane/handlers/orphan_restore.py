"""(fork, 用户 12-27) 旧口径清掉的演员按新口径放回.

整类空条目清理在 12-27 之前按「没有影片就清」, 资料齐全、刮完的非男演员也清掉了; 新口径是这些先留着
(``db/repos/orphans.py::_has_complete_profile``). 这里按当时的修改记录与留档重判: 该留的经修改记录放回 (和界面上点
「恢复」同一条路, 放回本身记一条, 可以撤回), 不记「放回过、以后别清」的标记 —— 留不留仍由清理口径决定.
名字撞上现有演员的名字或别名时按证据判定 (``compare_identity``): 只有对每一位都能证明是另一个人才放回; 是同一人、或证据
不足 / 互相矛盾的不放回, 原因记日志. 另有两种不放回: 现有演员的展示名一字不差 (展示名唯一, 原名放不回); 名字由分类规则管着.
每条记录放回过就不再重做.
"""

import json
from collections.abc import Mapping
from dataclasses import dataclass, field
from typing import TYPE_CHECKING, Any

import structlog

from ..aggregate.actor_dup import is_short_kana
from ..db.models import FacetKind
from ..db.repos.orphans import has_complete_profile
from ..enums import ActorGender
from ..undo.finish import ORPHAN_KIND
from ..undo.restore import RestoreBlocked

if TYPE_CHECKING:
    from ..db.repository import Repository

logger = structlog.get_logger(__name__)

_SCAN_LIMIT = 100_000


@dataclass(slots=True)
class OrphanRestoreOutcome:
    restored: list[str] = field(default_factory=list)
    kept_out: list[tuple[str, str]] = field(default_factory=list)
    """资料齐全但没放回的 ``(名字, 原因)``."""


def deserves_keeping(row: Mapping[str, Any]) -> bool:
    """留档里的一行演员按现在的清理口径该不该留: 非男演员、不是只写名的短假名、资料齐全且刮过."""
    images = row.get("image_urls")
    if isinstance(images, str):
        images = json.loads(images)
    return (
        str(row.get("gender") or "").casefold() != ActorGender.MALE.value.casefold()
        and not is_short_kana(row["name"])
        and has_complete_profile(
            scraped_at=row.get("last_scraped_at"),
            image_urls=images,
            traits=[row.get(k) for k in ("birthday", "height", "bust", "waist", "hip", "cup")],
        )
    )


_OFFICIAL_IDS = ("dmm", "fanza")
_NAME_BASED_PAGES = frozenset({"gfriends"})
"""按名字归档的头像库: 同名就是同一页, 不能说明是同一人."""
_MEASUREMENTS = ("height", "bust", "waist", "hip")


def _pages(value: object) -> dict[str, str]:
    """``provider_ids`` / ``source_urls`` (留档里是 JSON 字符串) 按站取值; 网址不计协议与末尾斜杠."""
    if isinstance(value, str):
        value = json.loads(value or "{}")
    if not isinstance(value, Mapping):
        return {}
    return {
        str(site): str(page).split("://", 1)[-1].rstrip("/")
        for site, page in value.items()
        if page and site not in _NAME_BASED_PAGES
    }


def _compare_birthdays(first: str, second: str) -> bool | None:
    """生日 (``YYYY-MM-DD``, 不知道的部分是 ``00``): ``True`` 完整且相同 / ``False`` 已知部分对不上 / ``None`` 说明不了."""
    if not (first and second):
        return None
    parts, others = first.split("-"), second.split("-")
    if any(a != b and a.strip("0") and b.strip("0") for a, b in zip(parts, others, strict=False)):
        return False
    return True if first == second and "00" not in parts else None


def compare_identity(removed: Mapping[str, Any], holder: Mapping[str, Any]) -> tuple[bool | None, str]:
    """两条演员资料是不是同一个人: ``True`` 是 / ``False`` 不是 / ``None`` 证据不足或互相矛盾, 附依据.

    是同一人: DMM 编号相同、同一站同一资料页 (编号或网址), 或生日相同. 不是同一人: 生日不同**并且**同一站的编号 / 资料页
    也不同 (生日和编号单独一项都不作数), 且身高三围不是四项全同 (全同时生日可能是编的)."""
    same: list[str] = []
    differ: list[str] = []
    for column in ("provider_ids", "source_urls"):
        mine, theirs = _pages(removed.get(column)), _pages(holder.get(column))
        for site in sorted(mine.keys() & theirs.keys()):
            label = "DMM 编号" if site in _OFFICIAL_IDS else f"{site} 资料页"
            (same if mine[site] == theirs[site] else differ).append(label)
    born, other_born = str(removed.get("birthday") or ""), str(holder.get("birthday") or "")
    birthdays = _compare_birthdays(born, other_born)
    if birthdays:
        same.append("生日")
    if same:
        return True, f"相同: {', '.join(dict.fromkeys(same))}"
    if birthdays is None or not differ:
        return None, "缺少能区分的依据 (需要生日与同一站的资料页都不同)"
    evidence = f"生日 {born} / {other_born}, 不同: {', '.join(dict.fromkeys(differ))}"
    if all(removed.get(k) and removed.get(k) == holder.get(k) for k in _MEASUREMENTS):
        return None, f"依据矛盾: {evidence}, 但身高三围完全一样"
    return False, evidence


async def _why_kept_out(repo: Repository, row: Mapping[str, Any]) -> str | None:
    """名字上的冲突让这一行不能放回时返回原因."""
    name = str(row["name"])
    if await repo.is_name_ruled(FacetKind.ACTOR, name):
        return "名字现在由分类规则改名或屏蔽"
    for holder in await repo.actor_name_holders(name):
        if holder.name == name:
            return f"同名演员 {holder.id} 已存在, 原名放不回"
        verdict, evidence = compare_identity(row, holder.model_dump())
        if verdict is not False:
            label = "与它是同一人" if verdict else "证明不了是两个人"
            return f"名字现在归演员 {holder.id} ({holder.name}), {label}: {evidence}"
        logger.info("orphan actor differs from name holder", name=name, holder_id=holder.id, evidence=evidence)
    return None


async def restore_complete_orphan_actors(repo: Repository) -> OrphanRestoreOutcome:
    outcome = OrphanRestoreOutcome()
    records, _ = await repo.list_undo_records(kind=ORPHAN_KIND, entity="actors", restored=False, limit=_SCAN_LIMIT)
    for record in sorted(records, key=lambda r: r.id or 0):
        if record.id is None or record.action != "delete_orphans" or record.blocked_reason:
            continue
        found = await repo.get_undo_record(record.id)
        if found is None or found[1] is None:
            logger.warning("orphan restore skipped, archive unreadable", record_id=record.id, title=record.title)
            continue
        rows = [e["before"] for e in found[1]["entries"] if e["t"] == "actors" and e["after"] is None]
        keep = [row for row in rows if deserves_keeping(row)]
        if not keep:
            continue
        names = [str(row["name"]) for row in keep]
        reason: str | None = None
        back: list[str] = []
        if len(keep) != len(rows):
            reason = "同一条记录里还有按新口径也该清的演员, 只能整条放回"
        else:
            for row in keep:
                if reason := await _why_kept_out(repo, row):
                    break
        if reason is None:
            try:
                result = await repo.restore_undo(record.id, keep_marked=False)
            except RestoreBlocked as exc:
                reason = str(exc)
            else:
                if result is None:
                    reason = "记录不在了"
                elif result.missing:  # 只放回了一部分: 演员本身回来没有逐个看
                    reason = "; ".join(str(m["reason"]) for m in result.missing)
                    back = [a.name for a in await repo.get_actors_by_names(names) if a.name in names]
                    logger.warning("orphan record partly restored", record_id=record.id, restored=back, missing=reason)
                else:
                    back = names
        if reason is None:
            back = names
        if back:
            outcome.restored += back
            logger.info("orphan actor restored", record_id=record.id, names=back)
        if gone := [name for name in names if name not in back]:
            outcome.kept_out += [(name, reason or "没放回") for name in gone]
            logger.info("orphan actor not restored", record_id=record.id, names=gone, reason=reason)
    return outcome

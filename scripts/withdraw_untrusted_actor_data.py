"""(fork) 存量回撤: 身份判定为不可信 (held / suspect / foreign / unchecked) 的站点此前写进演员档案的别名与字段.

与演员刮削的回撤同一套规则 (``amane.aggregate.actor_withdraw``), 但**不联网、不重刮**: 只读 ``actor_identity_records`` 里已有的判定、
``actors.raw`` 里存着的站点快照、``actor_aliases`` 与 ``actors.field_sources``. 重刮 (ACTOR_SCRAPE, 不带缓存) 会按最新核对结论自动做同样的事,
本脚本用于不重刮时先清掉存量, 并在开发库副本上预演数字.

默认只读: 数据库以 ``mode=ro`` 打开, 只打印统计 (``--csv`` 另存明细). ``--apply`` 才写库: 经仓库层把别名移进 ``actor_corrections``、
字段回退并记原值与依据 (``applied_by=actor_scrape.withdraw``), 批次号打印出来; ``--revert --batch <批次号>`` 整批还原. 可重复执行.
请先停掉 amane 并备份数据库, 或只在副本上跑.

用法::

    uv run python scripts/withdraw_untrusted_actor_data.py --db <amane.db> [--csv <明细.csv>]
    uv run python scripts/withdraw_untrusted_actor_data.py --db <amane.db> --apply
    uv run python scripts/withdraw_untrusted_actor_data.py --db <amane.db> --revert --batch <批次号>
"""

import argparse
import asyncio
import csv
import json
import sqlite3
import sys
import uuid
from collections import Counter, defaultdict
from collections.abc import Awaitable, Callable
from dataclasses import dataclass
from datetime import UTC, datetime
from pathlib import Path
from typing import Any

from amane.aggregate.actor_identity import PriorVerdict
from amane.aggregate.actor_withdraw import WithdrawPlan, plan_withdrawal
from amane.crawlers.actor import ActorMetadata
from amane.crawlers.site_roles import ACTOR_PROFILE_SITES
from amane.db import Repository
from amane.db.engine import create_async_engine_from_path
from amane.db.repos import ActorCorrectionDraft
from amane.db.sqlite_migrate import needs_upgrade
from amane.enums import ActorField, ActorGender
from amane.handlers.actor_withdraw import APPLIED_BY, untrusted_sites_of

_VALUE_COLUMNS = ("birthday", "height", "bust", "waist", "hip", "cup", "birthplace", "overview", "tagline", "gender")


@dataclass
class ActorPlan:
    actor_id: int
    name: str
    plan: WithdrawPlan


def _json(text: str | None, default: Any) -> Any:
    if not text:
        return default
    try:
        return json.loads(text)
    except ValueError:
        return default


def _snapshots(raw: dict[str, Any]) -> dict[str, ActorMetadata]:
    out: dict[str, ActorMetadata] = {}
    for site, payload in raw.items():
        if not isinstance(payload, dict):
            continue
        try:
            out[site] = ActorMetadata.model_validate(payload)
        except ValueError:
            continue
    return out


def _locked(text: str | None) -> set[ActorField]:
    out: set[ActorField] = set()
    for name in _json(text, []):
        try:
            out.add(ActorField(name))
        except ValueError:
            continue
    return out


def build_plans(db: Path) -> list[ActorPlan]:
    """只读: 每个演员按存着的判定记录算回撤计划; 没有要回撤的不返回."""
    plans: list[ActorPlan] = []
    order = [str(s) for s in ACTOR_PROFILE_SITES]
    with sqlite3.connect(f"file:{db.as_posix()}?mode=ro", uri=True) as con:
        con.row_factory = sqlite3.Row
        aliases: dict[int, list[str]] = defaultdict(list)
        for r in con.execute("SELECT actor_id, name FROM actor_aliases ORDER BY position, id"):
            aliases[int(r["actor_id"])].append(r["name"])
        records: dict[int, dict[str, PriorVerdict]] = defaultdict(dict)
        for r in con.execute(
            "SELECT actor_id, site, status, evidence, snapshot_fetched_at FROM actor_identity_records"
        ):
            records[int(r["actor_id"])][r["site"]] = PriorVerdict(r["status"], r["evidence"], r["snapshot_fetched_at"])
        for row in con.execute("SELECT * FROM actors"):
            actor_id = int(row["id"])
            verdicts = records.get(actor_id, {})
            untrusted = untrusted_sites_of(None, verdicts)
            if not untrusted:
                continue
            snapshots = _snapshots(_json(row["raw"], {}))
            kept = {
                s: m for s, m in snapshots.items() if verdicts.get(s) is not None and verdicts[s].status == "accepted"
            }
            values: dict[str, object | None] = {c: row[c] for c in _VALUE_COLUMNS}
            if isinstance(values["gender"], str):
                values["gender"] = ActorGender(values["gender"].lower())
            plan = plan_withdrawal(
                display_name=row["name"],
                aliases=aliases.get(actor_id, []),
                field_sources=_json(row["field_sources"], {}),
                values=values,
                untrusted_sites=untrusted,
                snapshots=snapshots,
                kept=kept,
                order=order,
                locked=_locked(row["locked_fields"]),
            )
            if plan:
                plans.append(ActorPlan(actor_id, row["name"], plan))
    return plans


def drafts_of(plans: list[ActorPlan]) -> list[ActorCorrectionDraft]:
    out: list[ActorCorrectionDraft] = []
    for item in plans:
        for alias in item.plan.aliases:
            out.append(
                ActorCorrectionDraft(
                    kind="alias",
                    actor_id=item.actor_id,
                    target=alias.name,
                    new_value=None,
                    reason="来源站点身份不可信, 别名回撤",
                    evidence={"sites": list(alias.sites)},
                )
            )
        for fld in item.plan.fields:
            out.append(
                ActorCorrectionDraft(
                    kind="field",
                    actor_id=item.actor_id,
                    target=fld.field,
                    new_value=fld.new_value,
                    reason="来源站点身份不可信, 字段回退",
                    evidence={"source": fld.old_site, "fallback": fld.new_site},
                    new_source=fld.new_site,
                    sync_source=True,
                )
            )
    return out


async def _with_repo(db: Path, work: Callable[[Repository], Awaitable[Any]]) -> Any:
    try:
        stale = needs_upgrade(db)
    except RuntimeError as exc:
        raise SystemExit(f"错误: {exc}") from exc
    if stale:
        raise SystemExit("错误: 数据库没有迁移到最新版本; 先启动新版应用迁移, 本脚本不替用户迁移.")
    engine = await create_async_engine_from_path(db)
    try:
        return await work(Repository(engine))
    finally:
        await engine.dispose()


def apply_plans(db: Path, plans: list[ActorPlan], batch_id: str | None = None) -> tuple[str, int, int, list[str]]:
    batch = batch_id or f"withdraw-script-{datetime.now(UTC):%Y%m%d%H%M%S}-{uuid.uuid4().hex[:6]}"
    drafts = drafts_of(plans)
    result = asyncio.run(
        _with_repo(db, lambda repo: repo.apply_actor_corrections(batch, drafts, applied_by=APPLIED_BY))
    )
    return batch, len(drafts), result.done, result.skipped


def revert_batch(db: Path, batch_id: str) -> tuple[int, list[str]]:
    result = asyncio.run(_with_repo(db, lambda repo: repo.revert_actor_corrections(batch_id)))
    return result.done, result.skipped


def summarize(plans: list[ActorPlan]) -> Counter[str]:
    stats: Counter[str] = Counter()
    stats["受影响演员"] = len(plans)
    for item in plans:
        stats["别名回撤"] += len(item.plan.aliases)
        stats["有别名回撤的演员"] += bool(item.plan.aliases)
        stats["有字段回撤的演员"] += bool(item.plan.fields)
        for fld in item.plan.fields:
            stats[f"字段回撤.{fld.field}"] += 1
            stats["字段回撤.合计"] += 1
            stats["字段回退到可信来源" if fld.new_site else "字段清空"] += 1
        stats["因锁定跳过"] += len(item.plan.skipped_locked)
    return stats


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter)
    parser.add_argument("--db", type=Path, required=True, help="amane.db 路径 (建议先复制副本)")
    parser.add_argument("--csv", type=Path, help="另存明细 CSV")
    parser.add_argument("--apply", action="store_true", help="真的写库 (默认只出统计)")
    parser.add_argument("--revert", action="store_true", help="还原一个批次 (须同时给 --batch)")
    parser.add_argument("--batch", help="--revert 要还原的批次号")
    args = parser.parse_args(argv)
    if args.revert:
        if not args.batch:
            parser.error("--revert 需要 --batch")
        done, skipped = revert_batch(args.db, args.batch)
        print(f"已还原 {done} 项 (批次 {args.batch}); 跳过 {len(skipped)} 项")  # noqa: T201
        for line in skipped:
            print(f"  跳过: {line}")  # noqa: T201
        return 0
    plans = build_plans(args.db)
    for key, count in sorted(summarize(plans).items()):
        print(f"{key}: {count}")  # noqa: T201
    if args.csv:
        args.csv.parent.mkdir(parents=True, exist_ok=True)
        with args.csv.open("w", encoding="utf-8-sig", newline="") as fh:
            writer = csv.writer(fh)
            writer.writerow(["演员id", "演员", "类别", "目标", "来源站", "回退到"])
            for item in plans:
                for alias in item.plan.aliases:
                    writer.writerow([item.actor_id, item.name, "别名", alias.name, "、".join(alias.sites), ""])
                for fld in item.plan.fields:
                    writer.writerow([item.actor_id, item.name, "字段", fld.field, fld.old_site, fld.new_site or "清空"])
    if args.apply:
        batch, planned, done, skipped = apply_plans(args.db, plans)
        print(
            f"已写库: 批次 {batch}; 计划 {planned} 项, 实际完成 {done} 项; 原值记在 actor_corrections, 可 --revert --batch 还原"
        )  # noqa: T201
        for line in skipped:
            print(f"  跳过: {line}")  # noqa: T201
    else:
        print("只读预演; 加 --apply 才会写库")  # noqa: T201
    return 0


if __name__ == "__main__":
    sys.exit(main())

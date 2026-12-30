"""(fork) 线程审核清单导入 ``change_reviews`` (Q336, 用户 6-2): 只读清单目录, 只认固定格式, 只取和演员表有关的条目; 结论是线程的, 不是用户决定.

认三种格式, 其余 (含子目录与 ``.tsv`` 审核表) 记进 ``skipped`` 不猜:

- JSON 清单: ``{"branch": 线程分支, "approval"?, "rows": [{target, field, before, after, reason}]}``; ``target`` 以番号开头, ``field`` 是演员 / 演员关联 / 共演记录类.
- 竖线行: ``规则 | 番号 | 类型 | 改前: x | 改后: y | 原来错在: z`` (规则即 ``rule_change_id``).
- 分段: ``番号（影片 id N）`` 后接 ``改前:`` / ``改后:`` / ``+ 名字: 理由``.

结论 (``verdict``): JSON 清单带 ``approval`` 记 ``change_ok`` (理由里写着说不出 / 查不出原值错在哪的记 ``unsure``), 不带的一律 ``unsure``;
竖线行写了「原来错在」记 ``change_ok``; 分段格式是改动预案、没有结论, 记 ``unsure``.
"""

from __future__ import annotations

import hashlib
import json
import re
from collections.abc import Mapping
from dataclasses import dataclass, field
from pathlib import Path
from typing import Any

from .cast_changes import ChangeReview, ReviewVerdict

_CAST_FIELD = re.compile(r"actor|costar|演员|共演|出演", re.IGNORECASE)
_NUMBER = re.compile(
    r"^(?P<number>[0-9]{0,6}[A-Za-z]{2,}[A-Za-z0-9]*-[0-9]+[A-Za-z]?|[0-9]+[A-Za-z]+-[0-9]+)(?![A-Za-z0-9-])"
)
_FILM_ID = re.compile(r"影片(?: id)? ?(\d+)")
_COSTAR_PERSON = re.compile(r"共演记录\.?\s*(?P<person>\S+)")
_BLOCK_HEAD = re.compile(r"^(?P<number>\S+?)\s*[（(]影片 id (?P<id>\d+)[）)]\s*$")
_BLOCK_ADD = re.compile(r"^\s*\+\s*(?P<person>[^:：]+)[:：]\s*(?P<reason>.+)$")
_UNSURE = ("说不出", "查不出", "拿不准")


@dataclass(slots=True)
class ReviewFiles:
    reviews: list[ChangeReview] = field(default_factory=list)
    read: list[str] = field(default_factory=list)
    skipped: list[str] = field(default_factory=list)
    """``文件名: 原因``."""


def _text(value: Any) -> str | None:
    if value is None:
        return None
    return value if isinstance(value, str) else json.dumps(value, ensure_ascii=False)


def _number_of(target: str) -> str | None:
    found = _NUMBER.match(target.strip())
    return found.group("number") if found else None


def _from_json(data: Any, name: str, sha: str) -> list[ChangeReview] | None:
    if not isinstance(data, dict) or not isinstance(data.get("rows"), list) or not isinstance(data.get("branch"), str):
        return None
    approved = bool(data.get("approval"))
    out: list[ChangeReview] = []
    for item_no, row in enumerate(data["rows"], 1):
        if not isinstance(row, Mapping) or not {"target", "field", "reason"} <= set(row):
            continue
        target, field_name = str(row["target"]), str(row["field"])
        number = _number_of(target)
        if number is None or not _CAST_FIELD.search(f"{field_name} {target}"):
            continue
        reason = str(row["reason"])
        film = _FILM_ID.search(target)
        person = _COSTAR_PERSON.search(target) or _COSTAR_PERSON.search(field_name)
        unsure = not approved or any(mark in reason for mark in _UNSURE)
        out.append(
            ChangeReview(
                number=number,
                metadata_id=int(film.group(1)) if film else None,
                field=field_name,
                person=person.group("person") if person else None,
                before_value=_text(row.get("before")),
                after_value=_text(row.get("after")),
                verdict=ReviewVerdict.UNSURE if unsure else ReviewVerdict.CHANGE_OK,
                reason=reason,
                reviewer=str(data["branch"]),
                review_file=name,
                review_file_sha=sha,
                item_no=item_no,
            )
        )
    return out


def _from_pipes(lines: list[str], name: str, sha: str) -> list[ChangeReview]:
    out: list[ChangeReview] = []
    for item_no, line in enumerate(lines, 1):
        parts = [p.strip() for p in line.split("|")]
        if len(parts) < 5 or not parts[3].startswith("改前:") or not parts[4].startswith("改后:"):
            continue
        number = _number_of(parts[1])
        if number is None or not _CAST_FIELD.search(parts[2]):
            continue
        why = parts[5].removeprefix("原来错在:").strip() if len(parts) > 5 else ""
        out.append(
            ChangeReview(
                rule_change_id=parts[0],
                number=number,
                field=parts[2],
                before_value=parts[3].removeprefix("改前:").strip(),
                after_value=parts[4].removeprefix("改后:").strip(),
                verdict=ReviewVerdict.CHANGE_OK if why else ReviewVerdict.UNSURE,
                reason=why,
                reviewer=name.rsplit(".", 1)[0],
                review_file=name,
                review_file_sha=sha,
                item_no=item_no,
            )
        )
    return out


def _from_blocks(lines: list[str], name: str, sha: str) -> list[ChangeReview]:
    out: list[ChangeReview] = []
    head: re.Match[str] | None = None
    before: str | None = None
    after: str | None = None
    for item_no, line in enumerate(lines, 1):
        if found := _BLOCK_HEAD.match(line):
            head, before, after = found, None, None
        elif head is None:
            continue
        elif line.strip().startswith("改前:"):
            before = line.strip().removeprefix("改前:").strip()
        elif line.strip().startswith("改后:"):
            after = line.strip().removeprefix("改后:").strip()
        elif before is not None and after is not None and (add := _BLOCK_ADD.match(line)):
            out.append(
                ChangeReview(
                    number=head.group("number"),
                    metadata_id=int(head.group("id")),
                    field="actors",
                    person=add.group("person").strip(),
                    before_value=before,
                    after_value=after,
                    verdict=ReviewVerdict.UNSURE,
                    reason=add.group("reason").strip(),
                    reviewer=name.rsplit(".", 1)[0],
                    review_file=name,
                    review_file_sha=sha,
                    item_no=item_no,
                )
            )
    return out


def read_review_dir(directory: Path) -> ReviewFiles:
    """读清单目录 (不递归). 目录不存在时 ``skipped`` 里记一条."""
    result = ReviewFiles()
    if not directory.is_dir():
        result.skipped.append(f"{directory.name}: 清单目录不存在")
        return result
    for path in sorted(directory.iterdir()):
        if path.is_dir():
            result.skipped.append(f"{path.name}: 子目录, 没有认得的格式")
            continue
        if path.suffix not in (".json", ".txt"):
            result.skipped.append(f"{path.name}: 格式认不出")
            continue
        try:
            raw = path.read_bytes()
            text = raw.decode("utf-8-sig")
            data = json.loads(text) if path.suffix == ".json" else None
        except (OSError, ValueError) as exc:
            result.skipped.append(f"{path.name}: {type(exc).__name__}")
            continue
        sha = hashlib.sha256(raw).hexdigest()
        if path.suffix == ".json":
            reviews = _from_json(data, path.name, sha)
        else:
            lines = text.splitlines()
            reviews = _from_pipes(lines, path.name, sha) + _from_blocks(lines, path.name, sha) or None
        if reviews is None:
            result.skipped.append(f"{path.name}: 格式认不出")
            continue
        result.read.append(path.name)
        result.reviews.extend(reviews)
    return result

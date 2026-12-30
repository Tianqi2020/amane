"""library path template optional groups

Revision ID: c3d8f95d2198
Revises: 099436e749d6
Create Date: 2026-08-29 19:16:25.527088

(fork) downgrade 把升级时的机械改写改回去: ``{mosaic?}`` / ``{def?}`` 改回旧占位符, 去掉 ``[-{sub?}]``,
分集组 ``[..{cd?}..]`` 移回 ``cd_suffix_template`` (没有分集组则为空串, 即关闭). 升级后没改过的模板逐字还原;
升级后手工写进的其它新语法 (可选组、``{名|k=v}``) 旧版本没有对应写法, 原样保留, 退回后需要手工改.
"""

import re
from collections.abc import Sequence

import sqlalchemy as sa
from alembic import op
from sqlalchemy import text

# revision identifiers, used by Alembic.
revision: str = "c3d8f95d2198"
down_revision: str | None = "099436e749d6"
branch_labels: str | Sequence[str] | None = None
depends_on: str | Sequence[str] | None = None

_TEMPLATE_COLUMNS = (
    "video_template",
    "link_template",
    "thumb_template",
    "poster_template",
    "fanart_template",
    "extrafanart_template",
    "nfo_template",
    "trailer_template",
    "subtitle_template",
)


def _rename_placeholders(value: str) -> str:
    renamed = re.sub(r"\{mosaic(?!\?)\}", "{mosaic?}", value)
    return re.sub(r"\{definition(?!\?)\}", "{def?}", renamed)


def _inject_before_ext(template: str, group: str, marker: str) -> str:
    if marker in template:
        return template
    needle = ".{ext}"
    idx = template.rfind(needle)
    if idx >= 0:
        return template[:idx] + group + template[idx:]
    return template + group


def upgrade() -> None:
    conn = op.get_bind()
    rows = conn.execute(
        text(
            "SELECT id, cd_suffix_template, video_template, link_template, thumb_template, "
            "poster_template, fanart_template, extrafanart_template, nfo_template, "
            "trailer_template, subtitle_template FROM libraries"
        )
    ).mappings()
    for row in rows:
        updates: dict[str, str | None] = {}
        video = _rename_placeholders(row["video_template"] or "")
        suffix = (row["cd_suffix_template"] or "").strip()
        if suffix:
            video = _inject_before_ext(video, f"[{suffix.replace('{cd}', '{cd?}')}]", "{cd?}")
        video = _inject_before_ext(video, "[-{sub?}]", "{sub?}")
        updates["video_template"] = video
        for column in _TEMPLATE_COLUMNS:
            if column == "video_template":
                continue
            raw = row[column]
            if raw is not None:
                updates[column] = _rename_placeholders(raw)
        assignments = ", ".join(f"{key} = :{key}" for key in updates)
        conn.execute(text(f"UPDATE libraries SET {assignments} WHERE id = :id"), {**updates, "id": row["id"]})

    with op.batch_alter_table("libraries") as batch_op:
        batch_op.drop_column("cd_suffix_template")


def downgrade() -> None:
    with op.batch_alter_table("libraries") as batch_op:
        batch_op.add_column(sa.Column("cd_suffix_template", sa.String(), server_default="-CD{cd}", nullable=False))
    _restore_templates()  # (fork)


def _restore_placeholders(value: str) -> str:
    """(fork) ``_rename_placeholders`` 的逆."""
    return value.replace("{mosaic?}", "{mosaic}").replace("{def?}", "{definition}")


def _restore_templates() -> None:
    """(fork) 按升级时的改写反向还原模板与分集后缀."""
    conn = op.get_bind()
    rows = conn.execute(text(f"SELECT id, {', '.join(_TEMPLATE_COLUMNS)} FROM libraries")).mappings().all()
    for row in rows:
        video = (row["video_template"] or "").replace("[-{sub?}]", "")
        suffix = ""
        group = re.search(r"\[((?:[^\[\]{}]*)\{cd\?\}(?:[^\[\]{}]*))\]", video)
        if group is not None:
            suffix = group.group(1).replace("{cd?}", "{cd}")
            video = video[: group.start()] + video[group.end() :]
        updates: dict[str, str] = {"video_template": _restore_placeholders(video), "cd_suffix_template": suffix}
        for column in _TEMPLATE_COLUMNS:
            if column != "video_template" and row[column] is not None:
                updates[column] = _restore_placeholders(row[column])
        assignments = ", ".join(f"{key} = :{key}" for key in updates)
        conn.execute(text(f"UPDATE libraries SET {assignments} WHERE id = :id"), {**updates, "id": row["id"]})

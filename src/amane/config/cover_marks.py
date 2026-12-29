"""(fork) 封面标记 (``ui.cover_marks``): 影片、演员、作品与分类封面上每个标记显示在哪、什么样子.

只存与默认不同的项. 有哪些标记、默认值与排版都在前端登记 (``web/src/lib/cover-marks/registry.ts``), 后端不解释 ``id``:
登记表里没有的 (降级、标记改名) 原样留着, 前端跳过.
"""

from enum import StrEnum
from typing import Annotated

from pydantic import BaseModel, ConfigDict, Field, StringConstraints

HexColor = Annotated[str, StringConstraints(pattern=r"^#[0-9a-fA-F]{6}$", to_lower=True)]


class CoverMarkPosition(StrEnum):
    """四个角, 每个角两行; ``_2`` 是离边远的那一行."""

    TOP_LEFT = "top_left"
    TOP_LEFT_2 = "top_left_2"
    TOP_RIGHT = "top_right"
    TOP_RIGHT_2 = "top_right_2"
    BOTTOM_LEFT = "bottom_left"
    BOTTOM_LEFT_2 = "bottom_left_2"
    BOTTOM_RIGHT = "bottom_right"
    BOTTOM_RIGHT_2 = "bottom_right_2"


class CoverMarkFont(StrEnum):
    INTERFACE = "interface"
    MONO = "mono"
    HEI = "hei"
    SONG = "song"
    KAI = "kai"
    ROUND = "round"


class CoverMarkContent(StrEnum):
    BOTH = "both"
    ICON = "icon"
    TEXT = "text"


class CoverMarkStyle(BaseModel):
    """一个标记改过的项; ``None`` = 用默认."""

    model_config = ConfigDict(extra="forbid")

    id: str = Field(pattern=r"^[a-z]+\.[a-z0-9_]+$", max_length=64)
    """``<封面种类>.<标记>``, 如 ``movie.censored``."""
    visible: bool | None = None
    position: CoverMarkPosition | None = None
    order: float | None = Field(default=None, ge=-1_000_000, le=1_000_000, allow_inf_nan=False)
    """同一位置里的先后, 小的靠前; 取小数是为了插到两个标记之间时不用改别的标记."""
    slot: str | None = Field(default=None, pattern=r"^[a-z0-9_]+$", max_length=64)
    """行的名字: 同一种封面、同一位置里名字相同的标记共用一行."""
    content: CoverMarkContent | None = None
    size: int | None = Field(default=None, ge=8, le=28)
    """字号 (px), 图标与留白按它等比缩放."""
    font: CoverMarkFont | None = None
    bold: bool | None = None
    text_color: HexColor | None = None
    icon_color: HexColor | None = None
    background: HexColor | None = None
    opacity: int | None = Field(default=None, ge=0, le=100)
    """底色的不透明度 (%)."""


def merge_duplicate_marks(marks: list[CoverMarkStyle]) -> list[CoverMarkStyle]:
    """同一个标记出现多次时留最后一次, 位置按第一次出现."""
    return list({mark.id: mark for mark in marks}.values())

from datetime import datetime

from pydantic import BaseModel, Field

from ...enums import Language


class TagTranslationItem(BaseModel):
    id: int
    source: str
    """规范原文: 第一次翻译时的写法."""
    translated: str
    target_lang: Language
    manual: bool
    """用户改过; 为假表示翻译器给出的译名."""
    created_at: datetime
    updated_at: datetime


class TagTranslationListResponse(BaseModel):
    items: list[TagTranslationItem]
    total: int


class TagTranslationUpdateRequest(BaseModel):
    translated: str = Field(min_length=1, description="新译名; 库里用旧译名的影片会一并改成它")


class TagTranslationUpdateResponse(BaseModel):
    item: TagTranslationItem
    changed_metadata: int
    """库里被改写标签的影片数."""
    sync_task_ids: list[int]
    """提交的 NFO 同步任务; 关了同步或没有受影响的影片时为空."""

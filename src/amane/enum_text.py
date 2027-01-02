"""(fork) 枚举值的中文说法: 拼给用户看的文字 (告警、任务错误、审核说明) 里不带英文代号.

用词与界面的文案一致; 加了枚举成员要在这里补 (``tests/test_enum_text.py``).
按类名登记, 不导入那些类型: 这样配置、审核、任务哪一层都能用, 不会循环导入.
"""

import re
from collections.abc import Mapping
from enum import StrEnum

_TEXT: dict[str, Mapping[str, str]] = {
    "DuplicateVersion": {"normal": "普通版", "uncensored": "无码", "cracked": "破解", "leaked": "流出"},
    "VersionSource": {
        "nfo": "按 NFO 判",
        "folder": "按片源文件夹判",
        "filename": "按文件名判",
        "content_type": "按条目类型判",
        "none": "未标记",
    },
    "ActorGender": {"female": "女", "male": "男", "unknown": "未知", "virtual": "虚拟人物"},
    "ActorField": {
        "gender": "性别",
        "birthday": "生日",
        "birthplace": "出生地",
        "height": "身高",
        "bust": "胸围",
        "waist": "腰围",
        "hip": "臀围",
        "cup": "罩杯",
        "overview": "简介",
        "tagline": "一句话简介",
        "image_urls": "头像",
        "aliases": "别名",
    },
    "MetadataField": {
        "title": "标题",
        "plot": "简介",
        "actors": "演员",
        "directors": "导演",
        "tags": "标签",
        "series": "系列",
        "release": "发行日期",
        "runtime": "时长",
        "publisher": "发行商",
        "studio": "片商",
        "poster_urls": "封面",
        "thumb_urls": "缩略图",
        "trailer_urls": "预告片",
        "extrafanart": "剧照",
        "score": "评分",
    },
    "FacetKind": {
        "actor": "演员",
        "director": "导演",
        "tag": "标签",
        "user_tag": "用户标签",
        "studio": "片商",
        "publisher": "发行商",
        "series": "系列",
    },
    "NfoTagCategory": {
        "genres": "影片类型",
        "studio": "片商",
        "publisher": "发行商",
        "definition": "分辨率",
        "frame_rate": "帧率",
        "subtitle": "中文字幕",
        "discarded": "弃置",
    },
    "IdentityAction": {
        "same": "放行整理",
        "nfo": "旧 NFO 那部",
        "online": "网上那部",
        "rejudge": "按现规则重判",
        "undo": "撤销放行",
    },
    "IdentityVerdict": {
        "no": "大模型判不是同一部",
        "undecided": "大模型无法判断",
        "low_confidence": "大模型把握不足",
        "unavailable": "未启用大模型",
        "duration": "片长不符",
    },
    "NfoReviewStatus": {"pending": "待处理", "llm": "大模型已处理", "manual": "人工已处理", "superseded": "历史"},
    "ImageReviewKind": {
        "cover_mismatch": "各站封面差别太大",
        "low_resolution": "只有低清图",
        "local_differs": "与已有图片不同",
    },
    "FacetDedupSource": {
        "key": "写法只差符号或空格",
        "rule": "名称相近",
        "llm": "大模型判断",
        "sougouwiki": "来源 sougouwiki",
        "manual": "手动操作",
        "unmask": "打码写法对上完整写法",
        "site_id": "资料站 id 一致",
        "cast_name": "影片出演名单写的是另一位演员的名字",
        "llm_undecided": "大模型没有结论",
        "auto_distinct": "程序判定不同",
    },
    "SeriesWorkKind": {
        "original": "正片",
        "split": "分割版",
        "compilation": "合集",
        "reissue": "重发",
        "edition": "版本",
    },
    "SavedQueryEntity": {"metadata": "影片", "actor": "演员", "data": "数据"},
    "RejudgeKind": {
        "nfo_field": "NFO 字段冲突",
        "series_folder": "系列文件夹",
        "duplicate": "重复影片",
        "identity": "视频身份",
        "facet_dedup": "分类重名",
        "costar": "共演补充",
        "unmask": "打码还原",
        "image": "封面图片",
        "actor_field": "演员字段",
        "unresolved": "落盘前确认",
    },
    "CloudTaskStatus": {"waiting": "排队中", "running": "下载中", "done": "已完成", "failed": "失败"},
    "TaskStatus": {"queued": "排队中", "running": "运行中", "done": "已完成", "failed": "失败"},
}

_SITE_STATES = {
    "accepted": "已采用",
    "excluded": "身份核对判为别的片",
    "held": "身份待确认",
    "disputed": "有争议",
    "demoted": "版次降级",
    "released": "已放行",
    "stale": "旧数据",
    "missing": "没有数据",
}

_PAGE_CHECK = {
    "hash_only_unchanged": "只有哈希 (内容没变, 正常)",
    "hash_only_orphan": "只有哈希 (没有任何原文, 可补抓)",
    "lost": "声称存了原文却不在原文库",
    "snapshot_no_page_observed": "影片实时快照没有页面 (爬虫漏截)",
    "snapshot_no_page_backfill": "影片回填快照没有页面",
    "actor_snapshot_no_page": "演员快照没有页面",
}


def enum_text(value: StrEnum) -> str:
    return _TEXT[type(value).__name__].get(value.value, value.value)


def field_text(value: str) -> str:
    """审核行里的字段名: 演员字段、影片字段, 或 ``source:<站点>`` (疑似错人)."""
    if value.startswith("source:"):
        return f"来源 {value.removeprefix('source:')}"
    if value.startswith("alias:"):  # (fork) 按别名认的片定不下是不是她的
        return f"别名「{re.sub(r'#\d+$', '', value.removeprefix('alias:'))}」署名的片"
    if value == "name:overlap":  # (fork) ``actor_field_reviews.NAME_OVERLAP_FIELD``
        return "现名 (没改名, 要人看)"
    if value == "id:fanza":  # (fork, Q529) ``actor_field_reviews.FANZA_REVIEW_FIELD``
        return "DMM 女优编号"
    if value.startswith("identity:unmerge:"):  # (fork) ``actor_field_reviews.UNMERGE_REVIEW_PREFIX``
        return f"要不要撤回与「{value.removeprefix('identity:unmerge:')}」的合并"
    return _TEXT["ActorField"].get(value) or _TEXT["MetadataField"].get(value) or value


def category_text(value: str) -> str:
    """页面核对的缺口类别 (``sources.pages_check.CATEGORIES``)."""
    return _PAGE_CHECK.get(value, value)


def site_state_text(state: str) -> str:
    """影片里某个站快照的身份状态 (``lineage.recorder.site_state``)."""
    return _SITE_STATES.get(state, state)

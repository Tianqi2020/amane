"""(fork) 任务报错: 程序原文换成一句中文说明加下一步, 原文另存进详情. 代码里自己写的中文报错原样保留."""

from __future__ import annotations

import re

from .transient import network_reason
from .write_errors import disk_reason

DETAIL_KEY = "_error_detail"
_CJK = re.compile(r"[\u4e00-\u9fff]")
_DETAIL_MAX = 4000


def _explain(error: BaseException, text: str) -> str:
    import httpx  # 与下面几个一样放函数里: 本模块由调度器引入, 不在模块级拉重依赖
    from pydantic import ValidationError
    from sqlalchemy.exc import IntegrityError, SQLAlchemyError

    from .handlers.site_failures import NEXT_STEPS
    from .net.errors import SourceError

    if isinstance(error, SourceError) and error.reason in NEXT_STEPS:
        return f"站点没放行: {NEXT_STEPS[error.reason]}"
    if isinstance(error, httpx.HTTPStatusError) and error.response.status_code in (400, 401, 403, 404):
        code = error.response.status_code
        if code in (401, 403):
            return f"对方拒绝访问 ({code}): 请检查账号或密钥设置"
        return f"对方认为请求不对 ({code}): 请检查地址与参数设置"
    if reason := network_reason(error):
        return f"{reason}: 请检查网络或代理, 稍后重试"
    if isinstance(error, IntegrityError) or "FOREIGN KEY constraint" in text:
        return "要改的记录已经不在了 (例如媒体库或条目刚被删): 刷新页面确认后重新提交"
    if isinstance(error, SQLAlchemyError):
        return "数据库操作出错: 看任务日志, 反复出现请重启程序"
    if isinstance(error, PermissionError):
        return "没有权限读写文件: 检查目录权限, 或文件是否被别的程序占用"
    if isinstance(error, FileNotFoundError):
        return "找不到文件或目录: 确认网络盘已连上、路径没有改过"
    if isinstance(error, OSError) and (reason := disk_reason(error)):
        return f"{reason}: 处理好磁盘后重试"
    if isinstance(error, ValidationError):
        return "数据格式不对: 检查设置和任务参数"
    return f"内部出错 ({type(error).__name__}): 看任务日志, 重试仍出现请反馈"


def describe(error: BaseException) -> tuple[str, str | None]:
    """``(任务页上的一句话, 原文)``; 原文本来就是给人看的中文时第二项为 ``None``."""
    text = str(error).strip()
    if text and _CJK.search(text):
        return text, None
    raw = f"{type(error).__name__}: {text}" if text else type(error).__name__
    return _explain(error, text), raw[:_DETAIL_MAX]

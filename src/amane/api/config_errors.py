"""把设置校验的 ``ValidationError`` 整理成前端能直接挂到字段下的 ``[{field_path, message}]``, 消息一律中文."""

from collections.abc import Callable
from typing import Any

from pydantic import ValidationError

_VALUE_ERROR_PREFIX = "Value error, "


def _bound(ctx: dict[str, Any], key: str) -> str:
    return str(ctx.get(key, ""))


def _message(err: Any) -> str:
    kind = str(err.get("type", ""))
    msg = str(err.get("msg", ""))
    ctx = err.get("ctx") or {}
    match kind:
        case "value_error":
            return msg.removeprefix(_VALUE_ERROR_PREFIX)
        case "missing":
            return "这一项必须填写"
        case "string_type":
            return "须是文字"
        case "int_type" | "int_parsing" | "int_from_float":
            return "须是整数"
        case "float_type" | "float_parsing":
            return "须是数字"
        case "bool_type" | "bool_parsing":
            return "须是开或关"
        case "list_type":
            return "须是列表"
        case "dict_type":
            return "须是键值表"
        case "greater_than_equal":
            return f"不能小于 {_bound(ctx, 'ge')}"
        case "greater_than":
            return f"必须大于 {_bound(ctx, 'gt')}"
        case "less_than_equal":
            return f"不能大于 {_bound(ctx, 'le')}"
        case "less_than":
            return f"必须小于 {_bound(ctx, 'lt')}"
        case "string_too_short":
            return f"太短, 至少 {_bound(ctx, 'min_length')} 个字符"
        case "string_too_long":
            return f"太长, 最多 {_bound(ctx, 'max_length')} 个字符"
        case "too_short":
            return f"至少要有 {_bound(ctx, 'min_length')} 项"
        case "too_long":
            return f"最多 {_bound(ctx, 'max_length')} 项"
        case "literal_error" | "enum":
            return (
                f"取值不在允许的范围内 (允许: {_bound(ctx, 'expected')})"
                if ctx.get("expected")
                else "取值不在允许的范围内"
            )
        case "extra_forbidden":
            return "不认识的设置项, 请刷新页面后重试"
        case "string_pattern_mismatch":
            return "格式不对"
        case _:
            return msg


def validation_error_items(exc: ValidationError, scrub: Callable[[str], str]) -> list[dict[str, str]]:
    """每条错误: ``field_path`` (点号路径, 列表下标也是一段; 整个模型的错误为空串) 与 ``message`` (中文, 已脱敏)."""
    out: list[dict[str, str]] = []
    for err in exc.errors(include_input=False, include_url=False):
        path = ".".join(str(p) for p in err.get("loc", ()))
        out.append({"field_path": scrub(path), "message": scrub(_message(err))})
    return out

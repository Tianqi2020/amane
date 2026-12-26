"""(fork) 抓取失败原因的中文说法: 给用户看的地方不带 ``rate_limited`` 一类英文代号."""

from .errors import FailureReason, SourceError

REASON_TEXT: dict[FailureReason, str] = {
    FailureReason.HTTP_ERROR: "站点返回错误",
    FailureReason.API_ERROR: "站点接口报错",
    FailureReason.NOT_FOUND: "站点上没有这个页面",
    FailureReason.RATE_LIMITED: "被站点限流 (请求太频繁)",
    FailureReason.SERVER_ERROR: "站点服务器出错",
    FailureReason.TIMEOUT: "请求超时",
    FailureReason.NETWORK: "连不上站点",
    FailureReason.CLOUDFLARE_CHALLENGE: "被站点挡住 (Cloudflare 验证页)",
    FailureReason.CLOUDFLARE_BLOCKED: "被站点挡住 (Cloudflare 拦截页)",
    FailureReason.IP_BANNED: "出口 IP 被封",
    FailureReason.GEO_RESTRICTED: "出口地区被限制",
    FailureReason.AGE_VERIFICATION: "要过年龄确认页",
    FailureReason.LOGIN_REQUIRED: "需要登录",
    FailureReason.ACCOUNT_SUSPENDED: "账号被站点停用",
    FailureReason.EMPTY_RESPONSE: "站点返回空内容",
    FailureReason.NO_USABLE_METADATA: "页面里没有可用的资料",
    FailureReason.PARSE_ERROR: "页面认不出 (不是预期的格式, 可能被拦截或改版)",
    FailureReason.CRAWLER_UNAVAILABLE: "这个来源现在不可用",
    FailureReason.UNEXPECTED: "意外错误 (详见日志)",
}


def describe_source_error(error: SourceError) -> str:
    text = REASON_TEXT[error.reason]
    return f"{text} (HTTP {error.http_status})" if error.http_status else text

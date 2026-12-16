"""论坛登录窗口的接线: 登录页声明与「已登录」判定 (复用 ``net.login_window.LoginWindowManager``).

**登录页的选择器没有在真实页面上核实过** (2026-12-16 还没抓到): 先用通用选择器, 且声明为 ``form_optional`` ——
找不到表单时窗口保持打开, 让用户自己输入; 找到了就预填账号密码, 登录与人机验证都由用户自己点 (不替用户点登录).

已登录的判定 (``forum_logged_in``) 三项都要满足, 免得像 JavLibrary 那样被页面脚本里的字样骗过:

1. 当前页面不在 ``/login`` 下;
2. 去掉脚本与样式后的页面文字里有「登出」/ logout;
3. 在页面里请求会员接口 ``/api/member/header`` 返回 200 且带会员 id.
"""

from __future__ import annotations

from typing import Any
from urllib.parse import urlparse

from ..crawlers.login_form import LoginForm
from ..crawlers.login_probe import LoginProbe
from .browser import MEMBER_HEADER_JS
from .parse import has_logout_marker, member_header_logged_in

LOGIN_PATH = "/login"

USERNAME_SELECTOR = (
    "input[type=email], input[name*=user i], input[name*=account i], input[autocomplete=username] >> nth=0"
)
PASSWORD_SELECTOR = "input[type=password] >> nth=0"

FORUM_LOGIN_FORM = LoginForm(
    path=LOGIN_PATH,
    username_selector=USERNAME_SELECTOR,
    password_selector=PASSWORD_SELECTOR,
    submit_selector=None,
    form_optional=True,
)

#: 登录窗口管理器要求带一个探测声明; 论坛用自己的判定 (``forum_logged_in``), 这里的标记不会被用到.
FORUM_LOGIN_PROBE = LoginProbe(path="/", logged_in_markers=(), logged_out_markers=())


async def forum_logged_in(page: Any, context: Any) -> bool:
    """页面已离开登录页、页面文字里有登出入口、会员接口确认已登录. 取页出错 (页面正在跳转) 由调用方当作还没登录."""
    if urlparse(page.url).path.startswith(LOGIN_PATH):
        return False
    if not has_logout_marker(await page.content()):
        return False
    return member_header_logged_in(await page.evaluate(MEMBER_HEADER_JS))

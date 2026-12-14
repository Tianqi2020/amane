"""站点登录表单声明: 来源在 ``CrawlerProfile.login_form`` 声明登录页路径与表单控件选择器.

供「登录窗口」(``net.login_window``) 自动填写用: 只填账号密码、勾「记住我」、点一次登录按钮;
登录前的人机验证一律由用户本人在窗口里完成, 程序不尝试自动点验证.
"""

from __future__ import annotations

from dataclasses import dataclass


@dataclass(frozen=True, slots=True)
class LoginForm:
    path: str
    """登录页相对站点根的路径 (含语言前缀, 如 ``/cn/login.php``)."""
    username_selector: str
    """用户名输入框的 CSS 选择器."""
    password_selector: str
    """密码输入框的 CSS 选择器."""
    remember_selector: str | None = None
    """「记住我」复选框; 没有则不勾."""
    submit_selector: str | None = None
    """登录按钮; 没有则只填写不点击 (由用户自己点)."""

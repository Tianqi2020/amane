"""站点登录表单声明: 来源在 ``CrawlerProfile.login_form`` 声明登录页路径与表单控件选择器.

供「登录窗口」(``net.login_window``) 自动填写用: 只填账号密码、勾「记住我」、点一次登录按钮;
登录前的人机验证由用户在窗口里完成.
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
    human_check_selector: str | None = None
    """登录表单里要用户自己完成的验证项 (如 javlibrary 的「视觉验证」下拉框: 按图选物件).

    页面上有它时只填账号密码、把焦点移到它上面, 不点登录按钮: 空着点站点会弹错误提示, 用户得先关掉提示再选.
    选好后由用户自己点登录."""
    success_cookie_names: tuple[str, ...] = ()
    """登录成功后站点一定会设的 cookie (如 javlibrary 的 ``userid`` / ``session``).

    声明了就只以「页面已离开登录页且这些 cookie 都在」判成功, 不看页面标记 (javlibrary 每页脚本里同时写着登入、登出两种链接,
    按 cookie 决定显示哪个, 源码里的标记永远都在). 打开窗口时先清掉浏览器里这几个旧 cookie, 免得过期残留被当成已登录.
    """
    form_optional: bool = False
    """(fork) 登录表单可能找不到 (选择器没核实过 / 页面先停在人机验证): 为真时找不到表单不判失败, 窗口保持打开让用户自己输入, 表单之后出现仍会自动填写.
    默认 (假) 时等不到表单 ``form_wait`` 秒就判失败 (JavLibrary 等现有站点的行为)."""

"""(fork) 导出包里的个人信息换成占位 (Q490): 本机盘符路径、用户名、局域网地址与主机名、UNC 主机、本机名.

只换认人、认机器、认网络的那一段, 路径和网址的其余部分原样留着, 排查问题还看得出结构. 只作用于导出的副本, 磁盘上的记录不改.
本机绝对路径的盘符 (含映射盘) 换成 ``[盘N]``: 同一次导出里同一个盘符同一个编号, 后面的相对部分保留.
文本可能是 JSON (反斜杠写成两个), 两种写法都认.
"""

from __future__ import annotations

import ipaddress
import re
import socket
from collections.abc import Iterable
from pathlib import Path

from ..utils.lan_hosts import URL_HOST, lan_hosts

USER = "<user>"
LAN_IP = "<lan-ip>"
LAN_HOST = "<lan-host>"
UNC_HOST = "<unc-host>"
THIS_HOST = "<this-host>"

# 路径分隔: ``\``、JSON 里的 ``\\`` (再嵌一层是四个)、``/``
_SEP = r"(?:\\+|/+)"
_NAME = r"""[^\\/"'\r\n<>|:*?,;]+"""
# ``C:\Users\名``、``/home/名``、``/Users/名``、``/c/Users/名``、``%5C`` 编码过的见下面 ``_HOME_ENCODED``
_HOME = re.compile(
    rf"((?:\b[A-Za-z]:{_SEP}(?:Users|Documents and Settings){_SEP})|(?:(?<![\w.])(?:/[a-z])?/(?:home|Users)/))({_NAME})",
    re.IGNORECASE,
)
# 网址编码过的用户目录 (``%5CUsers%5C名``) 与 UNC 主机 (``%5C%5C主机``)
_HOME_ENCODED = re.compile(
    r"(%(?:5[Cc]|2[Ff])(?:Users|home)%(?:5[Cc]|2[Ff]))((?:(?!%5[Cc]|%2[Ff])[^&\\/\s\"'<>?#])+)", re.IGNORECASE
)
_UNC_ENCODED = re.compile(r"(%5[Cc]%5[Cc])((?:(?!%5[Cc])(?:[\w.~-]|%[0-9A-Fa-f]{2}))+)")
_PUBLIC_PROFILES = frozenset({"public", "default", "all users", USER})

# 盘符: ``E:`` 后面紧跟正反斜杠 (JSON 里写两个、四个的一样). 前面是字母数字的不是 (``https://``), JSON 转义 ``\n``、``\t``、``\r`` 除外
_DRIVE = re.compile(r"(?:(?<![A-Za-z0-9])|(?<=\\[nrt]))([A-Za-z]):(?=[\\/])")
# 网址编码过的 ``E%3A%5C`` / ``E%3A%2F``
_DRIVE_ENCODED = re.compile(r"(?:(?<![A-Za-z0-9])|(?<=%[0-9A-Fa-f]{2}))([A-Za-z])%3[Aa](?=%5[Cc]|%2[Ff])")

_IPV4 = re.compile(r"(?<![\d.])(?:\d{1,3}\.){3}\d{1,3}(?![\d.]*\d)")
_IPV6 = re.compile(r"(?<![\w:])(?:fe[89ab][0-9a-f]|f[cd][0-9a-f]{2}):[0-9a-f:]*:[0-9a-f]{0,4}(?![\w:])", re.IGNORECASE)
_LAN_NETWORKS = tuple(
    ipaddress.ip_network(net)
    for net in ("10.0.0.0/8", "172.16.0.0/12", "192.168.0.0/16", "169.254.0.0/16", "100.64.0.0/10")
)

# ``\\主机\共享``: 只认出现在开头、引号、空白、等号、括号之后的, 免得把 JSON 里的 ``C:\\Users\\`` 当成 UNC
_BEFORE = r"""(^|["'\s=(\[{,：>])"""
# 反斜杠的还认英文冒号之后的; 单个字母加冒号是盘符, 不算
_UNC = re.compile(
    r"""(^|["'\s=(\[{,：>]|(?<!(?<![A-Za-z])[A-Za-z])(?<!HKLM)(?<!HKCU)(?<!HKCR)(?<!HKU):)(\\{4}|\\\\)([^\\/"'\s?.<>|:*][^\\/"'\s?<>|:*]*)(?=\\)""",
    re.MULTILINE,
)
_UNC_LONG = re.compile(r"""(\\+\?\\+UNC\\+)([^\\/"'\s<>|:*?]+)""", re.IGNORECASE)
# ``//主机/共享`` (正斜杠): 只认不带点的主机名, 带点的是省略协议的网址
_UNC_SLASH = re.compile(rf"""{_BEFORE}//([A-Za-z0-9_$-]+)(?=/)""", re.MULTILINE)
_UNC_URL = re.compile(r"""\b(smb|file|nfs|cifs)://([^/\\"'\s:@<>\[]+)""", re.IGNORECASE)  # ``[`` 开头的是上面换好的盘符

# 局域网常见后缀的主机名; 后面还跟着 ``.字母`` 的不是 (``settings.local.json``)
_LAN_DOMAIN = re.compile(
    r"(?<![\w.-])(?:[A-Za-z0-9-]+\.)+(?:local|lan|home\.arpa|home|internal|localdomain|fritz\.box|ts\.net)(?![\w(-]|\.\w)",
    re.IGNORECASE,
)


def _looks_dated(parts: list[str]) -> bool:
    """``10.12.31.08`` 这类「年.月.日.序号」: 四段都是两位、有前导零、月日合法."""
    return (
        all(len(part) == 2 for part in parts)
        and any(part.startswith("0") for part in parts)
        and 1 <= int(parts[1]) <= 12
        and 1 <= int(parts[2]) <= 31
    )


def _ip(match: re.Match[str]) -> str:
    parts = match.group(0).split(".")
    if _looks_dated(parts):
        return match.group(0)
    try:
        # ``192.168.001.010`` 这种带前导零的也认
        address = ipaddress.ip_address(".".join(str(int(part)) for part in parts))
    except ValueError:
        return match.group(0)
    return LAN_IP if any(address in net for net in _LAN_NETWORKS) else match.group(0)


def _home(match: re.Match[str]) -> str:
    name = match.group(2)
    return match.group(0) if name.lower() in _PUBLIC_PROFILES else match.group(1) + USER


class Redactor:
    """一次导出用一个: 本机的用户名与机器名开头读一次."""

    def __init__(self, *, user: str | None = None, host: str | None = None, others: Iterable[str] = ()) -> None:
        """``others``: 别的机器名 (媒体库在网络共享上的主机); 设置里写到的局域网主机名自己读."""
        user = Path.home().name if user is None else user
        host = socket.gethostname() if host is None else host
        self._drives: dict[str, str] = {}
        self._words: list[tuple[re.Pattern[str], str]] = []
        # 太短或太通用的名字按词替换会把正常内容改花, 只靠上面按路径认
        if len(host) >= 4 and host.lower() != "localhost":
            self._words.append((re.compile(rf"(?<![\w-]){re.escape(host)}(?![\w-])", re.IGNORECASE), THIS_HOST))
        if len(user) >= 4 and user.lower() not in {"root", "user", "admin", "administrator", "runner"}:
            # 目录名之外单独出现的 (日志里的 ``owner=名``、``DOMAIN\名``)
            self._words.append((re.compile(rf"(?<![\w-]){re.escape(user)}(?![\w-])", re.IGNORECASE), USER))

        # 不在网址里单独出现的主机名
        names = {*others, *lan_hosts()}
        # 3 个字符以内的 (``NAS``) 不按词换: 会把正文里的同名单词一起遮掉; 网址与 UNC 里的另有上面的规则认
        for name in sorted(names | {name.split(".")[0] for name in names}, key=len, reverse=True):
            if len(name) >= 4 and name.lower() != "localhost" and not name.replace(".", "").isdigit():
                self._words.append((re.compile(rf"(?<![\w-]){re.escape(name)}(?![\w-])", re.IGNORECASE), LAN_HOST))

    def _drive(self, match: re.Match[str]) -> str:
        letter = match.group(1)
        before = match.string[max(0, match.start() - 1) : match.start()]
        # 压缩过的脚本里 ``{e:/正则/}`` 这类不是路径
        if letter.islower() and before in ("{", ",") and match.string.startswith("/", match.end()):
            return match.group(0)
        return self._drives.setdefault(letter.upper(), f"[盘{len(self._drives) + 1}]")

    def __call__(self, text: str) -> str:
        text = _HOME.sub(_home, text)  # 先认用户目录 (要靠盘符定位), 再换盘符
        text = _DRIVE.sub(self._drive, text)
        text = _DRIVE_ENCODED.sub(self._drive, text)
        text = _HOME_ENCODED.sub(lambda m: m.group(1) + USER, text)
        text = _UNC_ENCODED.sub(lambda m: m.group(1) + UNC_HOST, text)
        text = _UNC_LONG.sub(lambda m: m.group(1) + UNC_HOST, text)
        text = _UNC.sub(lambda m: m.group(1) + m.group(2) + UNC_HOST, text)
        text = _UNC_SLASH.sub(lambda m: m.group(1) + "//" + UNC_HOST, text)
        text = _UNC_URL.sub(lambda m: f"{m.group(1)}://{UNC_HOST}", text)
        text = _IPV4.sub(_ip, text)
        text = _IPV6.sub(LAN_IP, text)
        text = URL_HOST.sub(lambda m: (m.group(1) or "") + LAN_HOST, text)
        text = _LAN_DOMAIN.sub(LAN_HOST, text)
        for pattern, replacement in self._words:
            text = pattern.sub(replacement, text)
        return text

    def data(self, data: bytes) -> bytes:
        """文件内容: 文本才处理, 图片等二进制原样返回. 不是 UTF-8 的文本 (本地编码的应答正文) 认得出的部分照换, 其余字节不动."""
        if b"\x00" in data[:4096]:
            return data
        text = data.decode("utf-8", "surrogateescape")
        redacted = self(text)
        return data if redacted == text else redacted.encode("utf-8", "surrogateescape")

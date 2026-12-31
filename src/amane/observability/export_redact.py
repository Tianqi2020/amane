"""(fork) 导出包里的个人信息换成占位 (Q490): 本机盘符路径、用户名、局域网地址与主机名、UNC 主机、本机名.

只换认人、认机器、认网络的那一段, 路径和网址的其余部分原样留着, 排查问题还看得出结构. 只作用于导出的副本, 磁盘上的记录不改.
本机绝对路径的盘符 (含映射盘) 换成 ``[盘N]``: 同一次导出里同一个盘符同一个编号, 后面的相对部分保留.
文本可能是 JSON (反斜杠写成两个), 两种写法都认.
"""

from __future__ import annotations

import ipaddress
import re
import socket
from pathlib import Path

USER = "<user>"
LAN_IP = "<lan-ip>"
LAN_HOST = "<lan-host>"
UNC_HOST = "<unc-host>"
THIS_HOST = "<this-host>"

# 路径分隔: ``\``、JSON 里的 ``\\`` (再嵌一层是四个)、``/``
_SEP = r"(?:\\+|/+)"
_NAME = r"""[^\\/"'\r\n<>|:*?,;]+"""
# ``C:\Users\名``、``/home/名``、``/Users/名``、``/c/Users/名``、``%5C`` 不处理 (记录里不出现)
_HOME = re.compile(
    rf"((?:\b[A-Za-z]:{_SEP}(?:Users|Documents and Settings){_SEP})|(?:(?<![\w.])(?:/[a-z])?/(?:home|Users)/))({_NAME})"
)
_PUBLIC_PROFILES = frozenset({"public", "default", "all users", USER})

# 盘符: ``E:`` 后面紧跟正反斜杠 (JSON 里写两个、四个的一样). 前面是字母数字的不是 (``https://``), JSON 转义 ``\n``、``\t``、``\r`` 除外
_DRIVE = re.compile(r"(?:(?<![A-Za-z0-9])|(?<=\\[nrt]))([A-Za-z]):(?=[\\/])")
# 网址编码过的 ``E%3A%5C`` / ``E%3A%2F``
_DRIVE_ENCODED = re.compile(r"(?:(?<![A-Za-z0-9])|(?<=%[0-9A-Fa-f]{2}))([A-Za-z])%3[Aa](?=%5[Cc]|%2[Ff])")

_IPV4 = re.compile(r"(?<![\d.])(?:\d{1,3}\.){3}\d{1,3}(?![\d.]*\d)")
_IPV6 = re.compile(r"(?<![\w:])(?:fe80|f[cd][0-9a-f]{2}):[0-9a-f:]*:[0-9a-f]{0,4}(?![\w:])", re.IGNORECASE)
_LAN_NETWORKS = tuple(
    ipaddress.ip_network(net)
    for net in ("10.0.0.0/8", "172.16.0.0/12", "192.168.0.0/16", "169.254.0.0/16", "100.64.0.0/10")
)

# ``\\主机\共享``: 只认出现在开头、引号、空白、等号、括号之后的, 免得把 JSON 里的 ``C:\\Users\\`` 当成 UNC
_BEFORE = r"""(^|["'\s=(\[{,：])"""
_UNC = re.compile(rf"""{_BEFORE}(\\{{4}}|\\\\)([^\\/"'\s?.<>|:*][^\\/"'\s?<>|:*]*)(?=\\)""", re.MULTILINE)
_UNC_LONG = re.compile(r"""(\\+\?\\+UNC\\+)([^\\/"'\s<>|:*?]+)""", re.IGNORECASE)
# ``//主机/共享`` (正斜杠): 只认不带点的主机名, 带点的是省略协议的网址
_UNC_SLASH = re.compile(rf"""{_BEFORE}//([A-Za-z0-9_$-]+)(?=/)""", re.MULTILINE)
_UNC_URL = re.compile(r"""\b(smb|file|nfs|cifs)://([^/\\"'\s:@<>\[]+)""", re.IGNORECASE)  # ``[`` 开头的是上面换好的盘符

# 网址里不带点的主机名 (``http://nas:8096``); localhost 不换. 只认联网的协议: ``r18dev://番号`` 这类内部地址不是主机名
_URL_HOST = re.compile(
    r"""(?:(?<=http://)|(?<=https://)|(?<=ws://)|(?<=wss://)|(?<=ftp://)|(?<=rtsp://)|(?<=socks5://)|(?<=socks5h://)|(?<=postgresql://))([^/@\s"'<>]+@)?(?!localhost(?![\w.-]))([A-Za-z][A-Za-z0-9_-]*)(?=[:/?#"'\s\\]|$)""",
    re.IGNORECASE | re.MULTILINE,
)
# 局域网常见后缀的主机名; 后面还跟着 ``.字母`` 的不是 (``settings.local.json``)
_LAN_DOMAIN = re.compile(
    r"(?<![\w.-])(?:[A-Za-z0-9-]+\.)+(?:local|lan|home\.arpa|internal|localdomain)(?![\w-]|\.\w)", re.IGNORECASE
)


def _ip(match: re.Match[str]) -> str:
    try:
        address = ipaddress.ip_address(match.group(0))
    except ValueError:
        return match.group(0)
    return LAN_IP if any(address in net for net in _LAN_NETWORKS) else match.group(0)


def _home(match: re.Match[str]) -> str:
    name = match.group(2)
    return match.group(0) if name.lower() in _PUBLIC_PROFILES else match.group(1) + USER


class Redactor:
    """一次导出用一个: 本机的用户名与机器名开头读一次."""

    def __init__(self, *, user: str | None = None, host: str | None = None) -> None:
        user = Path.home().name if user is None else user
        host = socket.gethostname() if host is None else host
        self._drives: dict[str, str] = {}
        self._words: list[tuple[re.Pattern[str], str]] = []
        # 太短或太通用的名字按词替换会把正常内容改花, 只靠上面按路径认
        if len(host) >= 4 and host.lower() != "localhost":
            self._words.append((re.compile(rf"(?<![\w-]){re.escape(host)}(?![\w-])", re.IGNORECASE), THIS_HOST))
        if len(user) >= 4 and user.lower() not in {"root", "user", "admin", "administrator", "runner"}:
            # 目录名之外单独出现的 (日志里的 ``owner=名``、``DOMAIN\名``)
            self._words.append((re.compile(rf"(?<![\w-]){re.escape(user)}(?![\w-])"), USER))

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
        text = _UNC_LONG.sub(lambda m: m.group(1) + UNC_HOST, text)
        text = _UNC.sub(lambda m: m.group(1) + m.group(2) + UNC_HOST, text)
        text = _UNC_SLASH.sub(lambda m: m.group(1) + "//" + UNC_HOST, text)
        text = _UNC_URL.sub(lambda m: f"{m.group(1)}://{UNC_HOST}", text)
        text = _IPV4.sub(_ip, text)
        text = _IPV6.sub(LAN_IP, text)
        text = _URL_HOST.sub(lambda m: (m.group(1) or "") + LAN_HOST, text)
        text = _LAN_DOMAIN.sub(LAN_HOST, text)
        for pattern, replacement in self._words:
            text = pattern.sub(replacement, text)
        return text

    def data(self, data: bytes) -> bytes:
        """文件内容: 是文本 (UTF-8) 的才处理, 图片等二进制原样返回."""
        if b"\x00" in data[:4096]:
            return data
        try:
            text = data.decode("utf-8")
        except UnicodeDecodeError:
            return data
        redacted = self(text)
        return data if redacted == text else redacted.encode("utf-8")

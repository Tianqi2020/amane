"""下载物解析 (纯函数): 从论坛附件 (zip 或纯文本) 里抽出链接、解压密码与百度二维码图片.

**下载物是不可信数据**: 来自论坛用户上传的帖子. 所以这里
- 不把压缩包解到磁盘上的任何路径, 只在内存里读 ``.txt`` 与 ``.png`` / ``.jpg`` / ``.jpeg``, 其余条目一律忽略;
- 限制条目数、单个文件解压后的大小与总大小, 超限的整包拒绝 (``ArchiveRejected``) 或跳过该文件, 不受压缩包自己声明的大小摆布 (读取按上限截断);
- 名字里带路径穿越 (``..``、绝对路径、盘符) 的条目忽略; 图片只返回字节与清洗过的文件名, 由调用方写到自己决定的目录;
- 不执行、不打开任何链接, 只用正则抽出文本.
"""

from __future__ import annotations

import io
import re
import zipfile
from dataclasses import dataclass, field
from pathlib import PurePosixPath
from urllib.parse import unquote

from ..enums import ForumSource
from .torrent import MAX_TORRENT_BYTES, TorrentError, parse_torrent

MAX_ENTRIES = 50
MAX_FILE_BYTES = 1024 * 1024
MAX_TOTAL_BYTES = 5 * 1024 * 1024
"""zip 条目数、单个文件解压后大小、全部条目解压后总大小的上限."""
MAX_PLAIN_TEXT_BYTES = MAX_FILE_BYTES
_EOCD_SIGNATURE = b"PK\x05\x06"
_EOCD_SEARCH_BYTES = 22 + 65535

_TEXT_SUFFIXES = frozenset({".txt"})
_TORRENT_SUFFIX = ".torrent"
SUBTITLE_SUFFIXES = frozenset({".srt", ".ass", ".ssa", ".vtt", ".sub"})
"""外挂字幕文件 (``.sub`` 不要求同包有 ``.idx``, 直接收)."""
_IMAGE_SUFFIXES = frozenset({".png", ".jpg", ".jpeg"})
_IMAGE_MAGIC = {".png": (b"\x89PNG\r\n\x1a\n",), ".jpg": (b"\xff\xd8\xff",), ".jpeg": (b"\xff\xd8\xff",)}

_MAGNET = re.compile(r"magnet:\?xt=urn:btih:[0-9A-Za-z]{32,40}(?:&[^\s\"'<>]*)?")
_ED2K = re.compile(r"ed2k://\|file\|(?P<name>[^|\r\n]+)\|(?P<size>\d+)\|(?P<hash>[0-9A-Fa-f]{32})\|(?:[^|\s]+\|)*/")
_FICHIER = re.compile(r"https?://1fichier\.com/\?[A-Za-z0-9]+")
_BAIDU = re.compile(r"https?://pan\.baidu\.com/s/[A-Za-z0-9_-]+(?:\?pwd=(?P<pwd>[A-Za-z0-9]{4}))?")
_CODE_NEAR = re.compile(r"(?:提取碼|提取码|密碼|密码|pwd)\s*[:：=]?\s*([A-Za-z0-9]{4})(?![A-Za-z0-9])", re.IGNORECASE)
_UNZIP_PASSWORD = re.compile(r"解[壓压]密[碼码]\s*[:：]\s*(\S[^\r\n]*)")
_QR_CODE_NAME = re.compile(r"[:：]\s*([A-Za-z0-9]{4})\s*\.(?:png|jpe?g)$", re.IGNORECASE)
_QR_NAME_HINT = ("百度", "二維碼", "二维码", "baidu", "qr")

_VIDEO_SUFFIXES = (".mp4", ".mkv", ".avi", ".wmv", ".mov", ".ts", ".m2ts", ".flv")
_ARCHIVE_SUFFIXES = (".rar", ".zip", ".7z", ".tar", ".gz")
_VIDEO_SECTION = ("視頻格式", "视频格式", "視頻", "视频")
_ARCHIVE_SECTION = ("壓縮包", "压缩包", "壓縮", "压缩")

_BAIDU_LOOKAHEAD = 80


class ArchiveRejected(Exception):
    """整个附件不可信或太大, 不解析. ``reason`` 是固定类别 (``too_many_entries`` / ``too_large`` / ``bad_archive``)."""

    def __init__(self, reason: str) -> None:
        self.reason = reason
        super().__init__(reason)


@dataclass(frozen=True, slots=True)
class ExtractedLink:
    source: ForumSource
    value: str
    extract_code: str | None = None


@dataclass(frozen=True, slots=True)
class ExtractedImage:
    """压缩包里的百度二维码图片; ``filename`` 已清洗 (只含安全字符), ``data`` 通过了文件头校验."""

    filename: str
    data: bytes
    extract_code: str | None = None


@dataclass(frozen=True, slots=True)
class ExtractedSubtitle:
    """外挂字幕文件; ``filename`` 只是原名的 basename (落盘前由 ``ingest`` 再清洗), ``data`` 不超过单文件上限."""

    filename: str
    data: bytes


@dataclass(slots=True)
class Extraction:
    links: list[ExtractedLink] = field(default_factory=list)
    images: list[ExtractedImage] = field(default_factory=list)
    subtitles: list[ExtractedSubtitle] = field(default_factory=list)
    unzip_password: str | None = None
    skipped: int = 0
    """被忽略的条目数 (不认识的类型、路径穿越、超过单文件上限、加密)."""

    @property
    def empty(self) -> bool:
        return not self.links and not self.images and not self.subtitles


_DECODE_MARKERS = (
    "提取碼",
    "提取码",
    "解壓密碼",
    "解压密码",
    "視頻格式",
    "视频格式",
    "壓縮包",
    "压缩包",
    "密碼",
    "密码",
    "ed2k",
    "magnet",
    "百度",
)


def decode_text(data: bytes) -> str:
    """UTF-8 (含 BOM) 优先; 不是 UTF-8 时 GBK 与 Big5 各解一遍, 挑命中已知字样 (提取碼 / 解壓密碼 / 視頻格式 ...) 多的.

    GB18030 几乎能解任何 Big5 字节流 (得到乱码), 所以不能「先成功先用」; 都没命中字样时按 GBK 在前.
    """
    try:
        return data.decode("utf-8-sig")
    except UnicodeDecodeError:
        pass
    best: str | None = None
    best_score = -1
    for encoding in ("gb18030", "big5"):
        try:
            text = data.decode(encoding)
        except UnicodeDecodeError:
            continue
        score = sum(text.count(marker) for marker in _DECODE_MARKERS)
        if score > best_score:
            best, best_score = text, score
    return best if best is not None else data.decode("utf-8", errors="replace")


def _entry_name(info: zipfile.ZipInfo) -> str:
    """条目名. 没标 UTF-8 的条目 Python 按 cp437 解, 国内工具打的包多是 GBK: 能还原就还原."""
    name = info.filename
    if not info.flag_bits & 0x800:
        try:
            raw = name.encode("cp437")
        except UnicodeEncodeError:
            return name
        for encoding in ("utf-8", "gb18030", "big5"):
            try:
                return raw.decode(encoding)
            except UnicodeDecodeError:
                continue
    return name


def _unsafe_name(name: str) -> bool:
    """路径穿越 / 绝对路径 / 盘符 / 空字节."""
    normalized = name.replace("\\", "/")
    if "\x00" in normalized or normalized.startswith("/") or re.match(r"^[A-Za-z]:", normalized):
        return True
    return ".." in PurePosixPath(normalized).parts


def _base(name: str) -> str:
    return PurePosixPath(name.replace("\\", "/")).name


def _classify_ed2k(name: str, section: str) -> ForumSource:
    lowered = unquote(name).casefold()
    if lowered.endswith(_VIDEO_SUFFIXES):
        return ForumSource.ED2K_115_VIDEO
    if lowered.endswith(_ARCHIVE_SUFFIXES):
        return ForumSource.ED2K_115_ARCHIVE
    if any(word in section for word in _VIDEO_SECTION):
        return ForumSource.ED2K_115_VIDEO
    return ForumSource.ED2K_115_ARCHIVE


def _section_of(line: str) -> str | None:
    """小节标题行 (「115 視頻格式離綫下載地址：」这类以冒号结尾、本身不含链接的行)."""
    text = line.strip()
    if text and text.endswith((":", "：")) and "://" not in text and "magnet:" not in text:
        return text
    return None


def _nearby_code(text: str, match: re.Match[str]) -> str | None:
    window = text[match.end() : match.end() + _BAIDU_LOOKAHEAD]
    found = _CODE_NEAR.search(window)
    if found is None:
        line_start = text.rfind("\n", 0, match.start()) + 1
        found = _CODE_NEAR.search(text[line_start : match.start()])
    return found.group(1) if found else None


def extract_text(text: str) -> tuple[list[ExtractedLink], str | None]:
    """文本 → (链接, 解压密码). 链接按出现顺序、同类同值去重."""
    links: dict[tuple[ForumSource, str], ExtractedLink] = {}

    def add(link: ExtractedLink) -> None:
        links.setdefault((link.source, link.value), link)

    section = ""
    for line in text.splitlines():
        heading = _section_of(line)
        if heading is not None:
            section = heading
        for match in _ED2K.finditer(line):
            add(ExtractedLink(_classify_ed2k(match["name"], section), match.group(0)))
    for match in _MAGNET.finditer(text):
        add(ExtractedLink(ForumSource.MAGNET, match.group(0).rstrip(".,;)")))
    for match in _FICHIER.finditer(text):
        add(ExtractedLink(ForumSource.FICHIER, match.group(0)))
    for match in _BAIDU.finditer(text):
        add(ExtractedLink(ForumSource.BAIDU_LINK, match.group(0), match["pwd"] or _nearby_code(text, match)))
    password = _UNZIP_PASSWORD.search(text)
    return list(links.values()), password.group(1).strip() if password else None


def _qr_image(name: str, data: bytes) -> ExtractedImage | None:
    base = _base(name)
    suffix = PurePosixPath(base).suffix.casefold()
    magic = _IMAGE_MAGIC.get(suffix)
    if magic is None or not data.startswith(magic):
        return None
    code = _QR_CODE_NAME.search(base)
    if code is None and not any(hint in base.casefold() for hint in _QR_NAME_HINT):
        return None  # 不是百度二维码 (封面图之类): 不收
    return ExtractedImage(f"qr{suffix}", data, code.group(1) if code else None)


def _read_limited(archive: zipfile.ZipFile, info: zipfile.ZipInfo) -> bytes | None:
    """读一个条目, 最多 ``MAX_FILE_BYTES``; 超过 (含声明与实际不符的压缩炸弹) 返回 ``None``."""
    if info.file_size > MAX_FILE_BYTES:
        return None
    with archive.open(info) as stream:
        data = stream.read(MAX_FILE_BYTES + 1)
    return None if len(data) > MAX_FILE_BYTES else data


def _check_entry_count(data: bytes) -> None:
    """打开前先读文件尾的 EOCD 记录里的条目数, 太多直接拒绝, 不让 ``ZipFile`` 去解析巨大的中央目录."""
    index = data.rfind(_EOCD_SIGNATURE, max(0, len(data) - _EOCD_SEARCH_BYTES))
    if index < 0 or index + 22 > len(data):
        raise ArchiveRejected("bad_archive")
    entries = int.from_bytes(data[index + 10 : index + 12], "little")
    if entries > MAX_ENTRIES:  # 0xFFFF 是 Zip64 的占位值, 同样拒绝
        raise ArchiveRejected("too_many_entries")


def extract_zip(data: bytes) -> Extraction:
    """zip → 抽取结果. 条目数超过 ``MAX_ENTRIES`` 或声明的总大小超过 ``MAX_TOTAL_BYTES`` 整包拒绝; 单个文件超过 ``MAX_FILE_BYTES`` 只跳过它."""
    _check_entry_count(data)
    try:
        archive = zipfile.ZipFile(io.BytesIO(data))
    except Exception as exc:  # 损坏的压缩包什么异常都可能出 (名字解码、偏移越界、Zip64 ...): 一律当坏包
        raise ArchiveRejected("bad_archive") from exc
    with archive:
        infos = archive.infolist()
        if len(infos) > MAX_ENTRIES:
            raise ArchiveRejected("too_many_entries")
        if sum(info.file_size for info in infos) > MAX_TOTAL_BYTES:
            raise ArchiveRejected("too_large")
        result = Extraction()
        total = 0
        for info in infos:
            name = _entry_name(info)
            suffix = PurePosixPath(_base(name)).suffix.casefold()
            if (
                info.is_dir()
                or info.flag_bits & 0x1
                or _unsafe_name(name)
                or suffix not in _TEXT_SUFFIXES | _IMAGE_SUFFIXES | SUBTITLE_SUFFIXES
            ):
                if not info.is_dir():
                    result.skipped += 1
                continue
            try:
                content = _read_limited(archive, info)
            except Exception:  # 单个条目损坏 (坏 deflate / lzma / CRC / 不支持的压缩法): 只丢这一条
                content = None
            if content is None:
                result.skipped += 1
                continue
            total += len(content)
            if total > MAX_TOTAL_BYTES:
                raise ArchiveRejected("too_large")
            if suffix in _TEXT_SUFFIXES:
                links, password = extract_text(decode_text(content))
                for link in links:
                    if link not in result.links:
                        result.links.append(link)
                result.unzip_password = result.unzip_password or password
            elif suffix in SUBTITLE_SUFFIXES:
                result.subtitles.append(ExtractedSubtitle(_base(name), content))
            else:
                image = _qr_image(name, content)
                if image is None:
                    result.skipped += 1
                else:
                    result.images.append(image)
    return result


def extract_attachment(filename: str, data: bytes) -> Extraction:
    """附件 (zip / 种子 / 纯文本) → 抽取结果. 其它类型 (rar / 7z / 视频等) 不解析: 抛 ``ArchiveRejected("unsupported")``.

    ``.torrent`` 取 infohash 拼成磁力链接 (``torrent.parse_torrent``); 解析不了抛 ``ArchiveRejected("torrent_unparsable")``.
    """
    if data.startswith((b"PK\x03\x04", b"PK\x05\x06")):
        return extract_zip(data)
    suffix = PurePosixPath(_base(filename)).suffix.casefold()
    if suffix in SUBTITLE_SUFFIXES:
        if len(data) > MAX_FILE_BYTES:
            raise ArchiveRejected("too_large")
        return Extraction(subtitles=[ExtractedSubtitle(_base(filename), data)])
    if suffix == _TORRENT_SUFFIX:
        try:
            if len(data) > MAX_TORRENT_BYTES:
                raise TorrentError("too_large")
            info = parse_torrent(data)
        except TorrentError as exc:
            raise ArchiveRejected("torrent_unparsable") from exc
        return Extraction(links=[ExtractedLink(ForumSource.MAGNET, info.magnet)])
    if suffix in _TEXT_SUFFIXES:
        if len(data) > MAX_PLAIN_TEXT_BYTES:
            raise ArchiveRejected("too_large")
        links, password = extract_text(decode_text(data))
        return Extraction(links=links, unzip_password=password)
    raise ArchiveRejected("unsupported")

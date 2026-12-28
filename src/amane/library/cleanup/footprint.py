"""显式来源的清单展开: 由选中项求出该作品的完整足迹.

删除文件 = 媒体文件自身 + 按库路径模板反解出的刮削产物 + 同目录同名字幕;
删除文件与作品文件夹 = 该作品文件夹下的全部内容, 只在该目录 (含子目录) 仅含这一条媒体索引、本片独占 (见下) 且不是库根时提供.
展开只收库根内的路径: 配置链接模板时产物落在库外的链接树, 那些不归本功能管;
工作目录里的目录链接 (Windows 的 junction 与挂载点) 同样不展开, 它由用户布置.

归属口径 (删除侧: 留下残留可以, 删到别的影片的文件不行)
--------------------------------------------------------

模板只说明「本片的产物会写在哪」, 不说明「这个位置上现有的文件属于谁」: poster.jpg / fanart.jpg / extrafanart 这类
不带片名的名字, 落在库根、片商目录或收件夹里时, 可能是别的影片 (或目录本身) 的. 所以产物进清单要另有归属依据, 只有两种:

- **按位置归属**: 产物在本片视频目录 V 之下, 且 V 由本片**独占**. V 独占 ⇔ V 在库根内且不是库根, 并且 V 的**整棵子树**里
  没有别的影片: 没有本片文件之外的索引文件 (不论绑哪个条目, 未绑定的也算); 磁盘上没有本片文件、本片产物之外的影片文件
  (扩展名取设置里的视频扩展名并上常见视频扩展名, 宁可多认); 没有目录链接 (junction / 符号链接目录, 看不透里面);
  没有读不到的子目录. 只看一层会漏掉「片商目录里直接放着本片、子目录里是别的片」这类布局: V 子树里任何位置的影片
  都可能把 V 当成自己的上级目录. 产物落在 V 的子目录里时 (模板 ``{link_dir}/art/poster.jpg``), 那个子目录也在这棵子树里,
  V 独占即它独占, 不必另判.
- **按名字归属**: V 不独占时, 只收文件名以本片视频名 (去扩展名) 开头、紧接分隔符 (非字母数字) 或就此结束的文件,
  并且同目录里没有别的影片, 它的名字同样是这个文件名的前缀且不比本片的短 (``ABC-123.mp4`` 与别的片 ``ABC-123.mkv``
  并排时 ``ABC-123.nfo`` 说不清是谁的; 本片 ``fan.mp4`` 不认领 ``fanart.jpg``). 目录类产物 (剧照目录) 没有名字可依,
  V 不独占时一律不收.

「本片文件」是这次一起选中删除、且绑同一条目的视频: 同一部片的多段 (CD1 / CD2) 一起删时互不算别的影片; 只删其中一段时,
留下的那段还在用 poster / fanart, 按共用处理. 「本片产物」是按模板为这些视频渲染出的路径 (如 trailer.mp4), 它们带视频扩展名,
但不是别的影片.

V 独占还要过两道兜底 (扩展名清单不可能穷尽): 子树里有下载进行中的文件 (``DOWNLOAD_EXTENSIONS``, 不论大小), 或有本片文件 / 产物之外、
体积不小于 ``foreign_file_size_floor`` 的任何文件 (别的片下载到一半的残片、少见容器格式), 都按「别的影片」处理, V 判为共用.
原因写进 ``FootprintNotice.detail``.

不论哪种归属, 另有几条硬性限制: 产物必须严格在 V 之下 (V 自身与 V 之外一概不收); V 到产物之间经过目录链接的不收;
产物自身是目录链接的不收; 剧照目录里有影片文件或目录链接的不收; 产物恰好是别的影片的索引文件的不收.
同名字幕按名字归属判断. 整目录删除要求 V 独占.
"""

from __future__ import annotations

import os
from collections.abc import Callable, Collection, Iterable, Mapping, Sequence
from dataclasses import dataclass, replace
from datetime import UTC, datetime
from enum import StrEnum
from pathlib import Path, PurePath
from typing import TYPE_CHECKING

import structlog

from ... import task_issues  # (fork)
from ...enums import ActorGender
from ...organize.path_templates import resolve_companion_paths
from ...parsing import media_file_info
from ...utils.path import existing_disk_path, is_name_surrogate_dir, path_is_under, path_key
from ...utils.threads import in_thread
from ..rules import (
    DEFAULT_SUBTITLE_EXTENSIONS,
    MEDIA_EXTENSIONS,
    foreign_file_size_floor,
    is_archive,
    is_download_in_progress,
)
from .inventory import (
    MAX_INVENTORY_ENTRIES,
    CleanupInventory,
    InventoryEntry,
    InventoryEntryKind,
    InventoryReason,
    InventorySource,
    new_inventory_id,
)
from .tree_check import SnapshotUnreadable, snapshot_tree

if TYPE_CHECKING:
    from ...db.models import Library, MediaFile, Metadata

logger = structlog.get_logger()

_Add = Callable[[Path], None]

LIKELY_VIDEO_EXTENSIONS = frozenset(
    {
        ".3g2",
        ".3gp",
        ".asf",
        ".avi",
        ".divx",
        ".dv",
        ".f4v",
        ".flv",
        ".iso",
        ".m2t",
        ".m2ts",
        ".m2v",
        ".m4v",
        ".mk3d",
        ".mkv",
        ".mov",
        ".mp4",
        ".mpe",
        ".mpeg",
        ".mpg",
        ".mts",
        ".mxf",
        ".ogm",
        ".ogv",
        ".qt",
        ".rm",
        ".rmvb",
        ".strm",
        ".tp",
        ".trp",
        ".ts",
        ".vob",
        ".webm",
        ".wmv",
        ".wtv",
    }
)
"""判断「这里还有别的影片」时认作影片的扩展名, 再并上设置里的视频扩展名. 宁可多认: 多认只会留下残留."""


class FootprintNoticeKind(StrEnum):
    """未能纳入清单的项. 只给码与参数, 文案由面板按界面语言给出."""

    MISSING = "missing"
    OUTSIDE_ROOT = "outside_root"
    WORK_DIR_IS_ROOT = "work_dir_is_root"
    WORK_DIR_MULTIPLE = "work_dir_multiple"
    WORK_DIR_SHARED = "work_dir_shared"
    """作品目录 (含子目录) 里还有没进索引的别的影片、下载进行中的文件、体积很大的未识别文件, 或有目录链接、读不到的子目录: 不能确认整个目录都属于本片."""
    SNAPSHOT_UNREADABLE = "snapshot_unreadable"
    """目录里有读不到的地方 (权限、占用、盘掉线): 拿不到内容快照, 没法确认预览之后有没有变, 不提供该目录的删除."""
    TEMPLATE_ERROR = "template_error"


@dataclass(frozen=True, slots=True)
class FootprintNotice:
    kind: FootprintNoticeKind
    path: Path | None = None
    count: int | None = None
    detail: str | None = None
    """原因: 模板解析失败时是解析器给出的, 作品目录共用时是不独占的原因 (含文件名)."""


@dataclass(frozen=True, slots=True)
class FootprintOutcome:
    """展开结果与未能纳入的部分 (面板据此提示用户)."""

    inventory: CleanupInventory
    notices: list[FootprintNotice]


@in_thread
def build_footprint(
    *,
    library: Library,
    items: Sequence[MediaFile],
    indexed: Sequence[MediaFile],
    metas: Mapping[int, Metadata],
    include_work_dir: bool,
    media_extensions: Collection[str] = (),
    limit: int = MAX_INVENTORY_ENTRIES,
    actor_genders: Mapping[int, Mapping[str, ActorGender]] | None = None,
) -> FootprintOutcome:
    """由选中的媒体文件展开显式来源清单; 只读磁盘, 不访问数据库.

    ``indexed`` 是本库全部索引文件, 归属判定 (见模块文档) 据此认别的影片; ``media_extensions`` 是设置里的视频扩展名.
    展开含整目录递归与逐项 stat, 因此与其他库内 I/O 一样经 ``in_thread``.
    """
    assert library.id is not None
    root = Path(library.path)
    entries: list[InventoryEntry] = []
    notices: list[FootprintNotice] = []
    seen: set[str] = set()
    dropped = 0

    def add(path: Path, *, indexed_file: bool = False) -> None:
        nonlocal dropped
        # 去重按比较键: 逐条目两两比较在万级规模下是平方.
        key = path_key(path)
        if key in seen:
            return
        seen.add(key)
        disk = existing_disk_path(path, follow_symlinks=False)
        if disk is None:
            notices.append(FootprintNotice(FootprintNoticeKind.MISSING, path=path))
            return
        if not path_is_under(disk, root):
            if indexed_file:
                # 索引里的文件本该在库根内: 落在这里说明库路径与索引写法不一致 (旧库的符号链接别名).
                notices.append(FootprintNotice(FootprintNoticeKind.OUTSIDE_ROOT, path=disk))
            # 模板产物落在库外链接树是正常的, 那些不归本功能管.
            return
        try:
            entry = _entry(disk)
        except SnapshotUnreadable as exc:
            # 目录里有读不到的地方: 没法确认预览之后有没有变, 明确拒绝整目录删除 (而不是退化成不复核).
            notices.append(FootprintNotice(FootprintNoticeKind.SNAPSHOT_UNREADABLE, path=disk, detail=str(exc)))
            return
        except OSError:
            # 存在性检查与 stat 之间文件消失, 或挂载盘掉线: 与不在磁盘上同样是这次展开拿不到.
            notices.append(FootprintNotice(FootprintNoticeKind.MISSING, path=path))
            return
        # 上限判断放在这里: 只有真会进清单的路径才算「未纳入」, 库外产物与不存在的路径不计入.
        if len(entries) >= limit:
            dropped += 1
            return
        entries.append(entry)

    rendered = [_render_products(library, item, metas, actor_genders) for item in items]
    attribution = _Attribution(
        root=root,
        items=items,
        indexed=indexed,
        products=[products for products, _notice in rendered],
        film_extensions=frozenset(ext.lower() for ext in media_extensions) | MEDIA_EXTENSIONS | LIKELY_VIDEO_EXTENSIONS,
        size_floor=foreign_file_size_floor(library.min_file_size),
    )

    for item, (products, template_notice) in zip(items, rendered, strict=True):
        video = Path(item.path)
        add(video, indexed_file=True)
        if template_notice is not None:
            notices.append(template_notice)
        for product in products:
            # 模板产物本来就可能没写过, 只收磁盘上已有的, 缺失不值得提示.
            disk = existing_disk_path(product, follow_symlinks=False)
            if disk is not None and attribution.claims(item, disk):
                add(disk)
        if not include_work_dir:
            _add_subtitles(library, video, add=add, rivals=attribution.rival_stems(video.parent, item))
            continue
        refusal = attribution.work_dir_refusal(item)
        if refusal is not None:
            notices.append(refusal)
            _add_subtitles(library, video, add=add, rivals=attribution.rival_stems(video.parent, item))
            continue
        _add_tree_contents(video.parent, add=add)

    inventory = CleanupInventory(
        inventory_id=new_inventory_id(),
        library_id=library.id,
        root=root,
        scope_path=None,
        recursive=True,
        patterns=(),
        source=InventorySource.EXPLICIT,
        created_at=datetime.now(UTC),
        entries=entries,
        truncated=bool(dropped),
        dropped=dropped,
    )
    logger.info(
        "selection expanded",
        library_id=library.id,
        entries=len(inventory.entries),
        dropped=inventory.dropped,
        notices=len(notices),
    )
    return FootprintOutcome(inventory=inventory, notices=notices)


def _entry(disk: Path) -> InventoryEntry:
    st = disk.lstat()
    if disk.is_symlink():
        kind = InventoryEntryKind.SYMLINK
    elif disk.is_dir():
        kind = InventoryEntryKind.DIR
    else:
        kind = InventoryEntryKind.FILE
    is_file = kind is not InventoryEntryKind.DIR
    return InventoryEntry(
        path=disk,
        kind=kind,
        reason=InventoryReason.EXPLICIT,
        size=st.st_size if is_file else None,
        mtime_ns=st.st_mtime_ns if is_file else None,
        snapshot=None if is_file else snapshot_tree(disk),
        dev=st.st_dev if is_file else None,
        ino=st.st_ino if is_file else None,
        nlink=st.st_nlink if is_file else None,
    )


def _render_products(
    library: Library,
    item: MediaFile,
    metas: Mapping[int, Metadata],
    actor_genders: Mapping[int, Mapping[str, ActorGender]] | None = None,
) -> tuple[list[Path], FootprintNotice | None]:
    """按路径模板反解刮削产物: 模板按视频**当前位置**渲染 (已整理的文件, 产物跟着现有视频走; 同号两部片各在各的目录).

    ``actor_genders`` 是写出用性别表 (``Repository.get_films_actor_genders``), 模板的 ``{actress}`` 按它跳过男优.
    这里只给出模板说的位置; 哪些真的进清单由归属判定决定 (见模块文档).
    """
    metadata = metas.get(item.metadata_id) if item.metadata_id is not None else None
    if metadata is None:
        return [], None
    source = Path(item.path)
    try:
        paths = resolve_companion_paths(
            library,
            metadata,
            source,
            file_info=replace(
                media_file_info(
                    item.path,
                    has_subtitle=item.has_subtitle,
                    mosaic=item.mosaic,
                    content_type=metadata.content_type,
                ),
                definition=item.definition,
            ),
            safe_dirs=None,
            actor_genders=(actor_genders or {}).get(metadata.id or 0),
        )
    except ValueError as exc:
        return [], FootprintNotice(FootprintNoticeKind.TEMPLATE_ERROR, path=source, detail=str(exc))
    return [paths.nfo, paths.thumb, paths.poster, paths.fanart, paths.trailer, paths.extrafanart_dir], None


def _film_group(item: MediaFile) -> str:
    """同一部片的分组键: 绑定的条目; 未绑定的文件自成一组."""
    return f"m{item.metadata_id}" if item.metadata_id is not None else f"f{path_key(item.path)}"


@dataclass(frozen=True, slots=True)
class _Listing:
    """一个目录的直接子项里带影片扩展名的文件: (比较键, 去扩展名的名字). 读不到时 ``readable`` 为假."""

    films: list[tuple[str, str]]
    readable: bool


class _Attribution:
    """本次展开里「磁盘上的文件归不归本片」的判定, 口径见模块文档. 目录事实按目录缓存, 选中项多时不重复遍历."""

    def __init__(
        self,
        *,
        root: Path,
        items: Sequence[MediaFile],
        indexed: Sequence[MediaFile],
        products: Sequence[Sequence[Path]],
        film_extensions: frozenset[str],
        size_floor: int,
    ) -> None:
        self._root = root
        self._size_floor = size_floor
        self._root_key = path_key(root)
        self._film_extensions = film_extensions
        # 本片文件 / 本片产物, 按同一部片分组.
        self._own: dict[str, set[str]] = {}
        self._own_products: dict[str, set[str]] = {}
        for item, item_products in zip(items, products, strict=True):
            group = _film_group(item)
            self._own.setdefault(group, set()).add(path_key(item.path))
            self._own_products.setdefault(group, set()).update(path_key(p) for p in item_products)
        # 索引: 全部比较键、每个目录直接含的文件、选中项视频目录整棵子树里的文件.
        self._indexed_keys: set[str] = set()
        self._indexed_in_dir: dict[str, list[str]] = {}
        self._indexed_under: dict[str, list[str]] = {path_key(Path(item.path).parent): [] for item in items}
        for media in indexed:
            key = path_key(media.path)
            self._indexed_keys.add(key)
            # 比较键已归一, 它的各级父路径就是各级祖先的比较键 (与 ``handlers/delete.py`` 找容器同一做法);
            # 不必为每一级再归一一次 (万级索引 x 目录深度).
            parents = PurePath(key).parents
            self._indexed_in_dir.setdefault(os.fspath(parents[0]), []).append(key)
            for parent in parents:
                bucket = self._indexed_under.get(os.fspath(parent))
                if bucket is not None:
                    bucket.append(key)
        self._shared_reason: dict[tuple[str, str], str | None] = {}
        self._listings: dict[str, _Listing] = {}

    def claims(self, item: MediaFile, product: Path) -> bool:
        """磁盘上已有的模板产物 ``product`` 是否归本片."""
        video = Path(item.path)
        directory = video.parent
        key = path_key(product)
        if key == path_key(directory) or not path_is_under(product, directory):
            return False
        group = _film_group(item)
        if key in self._indexed_keys and key not in self._own[group]:
            return False
        if _link_between(directory, product) or is_name_surrogate_dir(product):
            return False
        if product.is_dir() and not product.is_symlink():
            return self.exclusive(item) and self._tree_block_reason(product, excluded=frozenset()) is None
        if self.exclusive(item):
            return True
        # 别片名取产物所在目录与本片视频目录两处: 产物在子目录 (如 ``{link_dir}/art/{video_name}-poster.jpg``) 时,
        # 视频目录里的同名别片也会渲染到同一个产物上. 任一处读不到就不收.
        rivals = self.rival_stems(product.parent, item)
        if rivals is not None and path_key(product.parent) != path_key(directory):
            beside = self.rival_stems(directory, item)
            rivals = None if beside is None else [*rivals, *beside]
        return rivals is not None and _claims_name(product.name, video.stem, rivals)

    def exclusive(self, item: MediaFile) -> bool:
        """本片视频目录由本片独占 (见模块文档)."""
        return self.shared_reason(item) is None

    def shared_reason(self, item: MediaFile) -> str | None:
        """本片视频目录不独占的原因; 独占时为 None."""
        directory = Path(item.path).parent
        cache_key = (path_key(directory), _film_group(item))
        if cache_key not in self._shared_reason:
            self._shared_reason[cache_key] = self._judge_shared(directory, cache_key[1])
        return self._shared_reason[cache_key]

    def _judge_shared(self, directory: Path, group: str) -> str | None:
        key = path_key(directory)
        if key == self._root_key or not path_is_under(directory, self._root):
            return "目录是库根或不在库内"
        own = self._own[group]
        # 先看索引 (便宜, 且覆盖暂时不在磁盘上的文件), 再走磁盘 (没进索引的影片).
        if any(indexed not in own for indexed in self._indexed_under.get(key, ())):
            return "索引里还有别的影片"
        return self._tree_block_reason(directory, excluded=own | self._own_products[group])

    def work_dir_refusal(self, item: MediaFile) -> FootprintNotice | None:
        """整目录删除的拒绝原因; 可以整目录删除时返回 None."""
        directory = Path(item.path).parent
        key = path_key(directory)
        if key == self._root_key:
            return FootprintNotice(FootprintNoticeKind.WORK_DIR_IS_ROOT)
        count = len(self._indexed_under.get(key, ()))
        if count > 1:
            return FootprintNotice(FootprintNoticeKind.WORK_DIR_MULTIPLE, path=directory, count=count)
        reason = self.shared_reason(item)
        if reason is not None:
            return FootprintNotice(FootprintNoticeKind.WORK_DIR_SHARED, path=directory, detail=reason)
        return None

    def rival_stems(self, directory: Path, item: MediaFile) -> list[str] | None:
        """``directory`` 里别的影片的名字 (去扩展名, casefold): 索引里的与磁盘上的都算. 目录读不到时返回 None."""
        listing = self._listing(directory)
        if not listing.readable:
            return None
        group = _film_group(item)
        own = self._own.get(group, {path_key(item.path)})
        excluded = own | self._own_products.get(group, set())
        stems = [stem.casefold() for key, stem in listing.films if key not in excluded]
        stems.extend(
            Path(key).stem.casefold() for key in self._indexed_in_dir.get(path_key(directory), ()) if key not in own
        )
        return stems

    def _listing(self, directory: Path) -> _Listing:
        key = path_key(directory)
        cached = self._listings.get(key)
        if cached is not None:
            return cached
        try:
            with os.scandir(directory) as scanned:
                children = list(scanned)
        except OSError:
            cached = _Listing(films=[], readable=False)
        else:
            films: list[tuple[str, str]] = []
            for child in children:
                path = Path(child.path)
                if path.suffix.lower() not in self._film_extensions:
                    continue
                try:
                    is_dir = child.is_dir()
                except OSError:
                    is_dir = False
                if not is_dir:
                    films.append((path_key(path), path.stem))
            cached = _Listing(films=films, readable=True)
        self._listings[key] = cached
        return cached

    def _tree_block_reason(self, directory: Path, *, excluded: Collection[str]) -> str | None:
        """子树里有 ``excluded`` 之外的影片、下载进行中的文件、体积不小于下限的文件、目录链接或读不到的目录 (遇到即停).

        返回原因 (含文件名, 面板直接展示); 没有则 None.
        """
        stack = [directory]
        while stack:
            current = stack.pop()
            try:
                with os.scandir(current) as scanned:
                    children = list(scanned)
            except OSError:
                return f"读不到目录: {current.name}"
            for child in children:
                path = Path(child.path)
                try:
                    real_dir = child.is_dir(follow_symlinks=False)
                    dir_link = child.is_symlink() and child.is_dir()
                except OSError:
                    return f"读不到子项: {path.name}"
                if dir_link or (real_dir and is_name_surrogate_dir(path)):
                    return f"有目录链接: {path.name}"
                if real_dir:
                    stack.append(path)
                    continue
                if is_download_in_progress(path):
                    return f"有下载进行中的文件: {path.name}"
                if path_key(path) in excluded:
                    continue
                if is_archive(path):
                    return f"有压缩包 (按别的影片处理): {path.name}"
                if path.suffix.lower() in self._film_extensions:
                    return f"有别的影片: {path.name}"
                try:
                    size = child.stat(follow_symlinks=False).st_size
                except OSError:
                    return f"读不到子项: {path.name}"
                if size >= self._size_floor:
                    return f"有体积很大的未识别文件 (按别的影片处理): {path.name}"
        return None


def _link_between(directory: Path, product: Path) -> bool:
    """从 ``directory`` (不含) 到 ``product`` (不含) 之间有目录链接: 经过它删到的是链接那头的内容."""
    stop = path_key(directory)
    for parent in product.parents:
        if path_key(parent) == stop:
            return False
        if parent.is_symlink() or is_name_surrogate_dir(parent):
            return True
    return False


def _bound(name: str, stem: str) -> bool:
    """``name`` 以 ``stem`` 开头且紧接分隔符 (非字母数字) 或就此结束; 两者都已 casefold."""
    if not stem or not name.startswith(stem):
        return False
    rest = name[len(stem) :]
    return not rest or not rest[0].isalnum()


def _claims_name(name: str, stem: str, rivals: Iterable[str]) -> bool:
    """文件名按名字归属本片: 绑在本片视频名上, 且没有不比它短的别的影片名同样绑得上 (见模块文档)."""
    folded, own = name.casefold(), stem.casefold()
    if not _bound(folded, own):
        return False
    return not any(len(rival) >= len(own) and _bound(folded, rival) for rival in rivals)


def _add_subtitles(library: Library, video: Path, *, add: _Add, rivals: Sequence[str] | None) -> None:
    """同目录内与视频同名或 `视频名.语言` 形式的字幕; 扩展名取库设置.

    同目录里别的影片的名字同样认领得了这份字幕 (同名不同扩展名的另一部片, 或 ``ABC-123.5.mp4`` 之于
    ``ABC-123.5.srt``) 时不收; 目录读不到 (``rivals`` 为 None) 时一份都不收.
    """
    if rivals is None:
        return
    extensions = {ext.lower() for ext in (library.subtitle_extensions or DEFAULT_SUBTITLE_EXTENSIONS)}
    own = video.stem.casefold()
    try:
        children = list(video.parent.iterdir())
    except OSError as exc:
        task_issues.warn("列字幕 (字幕没进删除清单, 会留在原处)", video.name, exc)  # (fork)
        return
    for child in children:
        if child.suffix.lower() not in extensions:
            continue
        stem = child.stem
        if not (stem == video.stem or stem.startswith(f"{video.stem}.")):
            continue
        folded = stem.casefold()
        if any(len(rival) >= len(own) and (folded == rival or folded.startswith(f"{rival}.")) for rival in rivals):
            continue
        add(child)


def _add_tree_contents(directory: Path, *, add: _Add) -> None:
    """整目录删除按内容逐条展开: 面板给用户看的就是将被删除的全部路径.

    空目录自身也是一个条目: 它没有子项, 只按内容展开就会漏掉它, 而剪枝只处理本次删除项的祖先,
    于是「删除所在目录」会因为残留的空目录而不成立.
    """
    try:
        children = list(directory.iterdir())
    except OSError:
        return
    if not children:
        add(directory)
        return
    for child in children:
        if child.is_dir() and not child.is_symlink():
            if is_name_surrogate_dir(child):
                # 目录链接 (Windows 的 junction 与挂载点): 不展开也不删除 — 它由用户布置,
                # 而展开会把库外内容列进删除集合.
                continue
            _add_tree_contents(child, add=add)
            continue
        add(child)

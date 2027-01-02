"""115 网盘整理的几张表 (fork 自有; 业务见 ``amane.cloud115``).

- ``cloud115_files``: 115 文件索引, 每个文件或目录一行 (根目录 id 为 ``"0"``), 由盘点写入. 不对 ``metadata`` 建外键:
  文件与影片按番号的比对键 (``match_key``) 在查询时对上, 片库里还没有的番号同样要留着.
- ``cloud115_marks``: 每个文件要一直留着的事 (归档前的位置、用户的标注). 索引行会随重新盘点、改名、改范围删掉重建, 这里不会.
- ``cloud115_scans``: 每次盘点一行; 没做完的盘点下次接着列.
- ``cloud115_ops``: 整理时对 115 做的每一步 (新建目录、移动、改名、删到回收站), 按批次 (任务 id) 撤销.
- ``cloud115_originals``: 后台重新打包的原档, 一份一行 (分卷合成一份): 做到哪一步、核实没有、什么问题.
- ``cloud115_jobs``: 要与 115 传输的事 (弃置包上传、取回本机等), 一部片的一件事一行.
- ``discard_key_exports``: 打包钥匙的导出时间. 换包后删旧文件以新包的钥匙导出过为前提.
- ``cloud115_key_holds``: 钥匙没导出而留着没删的旧文件 (待确认清单), 以及用户确认删除的记录.
"""

from datetime import UTC, datetime
from enum import StrEnum

import sqlalchemy as sa
from sqlmodel import Field, SQLModel


def _utcnow() -> datetime:
    return datetime.now(UTC)


class Cloud115OpKind(StrEnum):
    MKDIR = "mkdir"
    MOVE = "move"
    RENAME = "rename"
    DELETE = "delete"
    """删到 115 回收站."""
    COPY = "copy"
    """复制一份; ``file_id`` 做成后记新文件的 id, ``path_before`` 是原件."""
    CANCEL_TASK = "cancel_task"
    """(fork) 撤离线任务: ``file_id`` 是任务编号, ``path_before`` 是链接, 批次 0, 不能撤销."""


class Cloud115OpReason(StrEnum):
    """一步操作出自哪类整理; 前九个与 ``cloud115.plan.Cloud115PlanKind`` 同值."""

    JUNK = "junk"
    IDENTICAL = "identical"
    ORGANIZE_LIBRARY = "organize_library"
    ORGANIZE_OTHER = "organize_other"
    ORGANIZE_UNVERIFIED = "organize_unverified"
    REVIEW = "review"
    APPROVED = "approved"
    NUMBER_PACKS = "number_packs"
    RESTORE_ORIGINALS = "restore_originals"
    ORGANIZE = "organize"
    """为归档新建的文件夹."""
    EMPTY_DIR = "empty_dir"
    """整理后变空的文件夹."""
    REPACK = "repack"
    """重新打包后换掉旧文件."""
    UPLOAD = "upload"
    """弃置的包传上来归位."""
    CLOUD_MOVE = "cloud_move"
    """云下载的文件夹换了位置, 里面的跟着搬."""
    CLOUD_TASK = "cloud_task"
    """(fork) 撤掉挡住重下的旧离线任务."""
    STAGING_ORPHAN = "staging_orphan"
    """(fork, Q511) 用户确认后清掉「打包暂存」里没人认领的包; 批次 0, 不进整理批次."""


class Cloud115OpStatus(StrEnum):
    PENDING = "pending"
    """将做: 已记账, 接口调没调成还不知道."""
    DONE = "done"
    UNDONE = "undone"
    UNDO_FAILED = "undo_failed"


class Cloud115OriginalStatus(StrEnum):
    PENDING = "pending"
    WORKING = "working"
    """做了一部分. 中断后接着 ``step`` 往下做."""
    VERIFIED = "verified"
    PACKED = "packed"
    """打包换好了, 但用户让跳过的检查没过, 不算核实."""
    PROBLEM = "problem"
    """有问题, 旧文件没动, 等用户处理."""
    IGNORED = "ignored"
    """用户说不再管."""


class Cloud115OriginalStep(StrEnum):
    """已经做完的最后一步."""

    NEW = "new"
    DOWNLOADED = "downloaded"
    UNPACKED = "unpacked"
    PACKED = "packed"
    UPLOADED = "uploaded"
    """新包在 115 的暂存文件夹里, 核对过大小与 SHA-1."""
    PLACED = "placed"
    """新包已经在影片文件夹里, 旧文件还没删完."""
    SWAPPED = "swapped"


class Cloud115OriginalProblem(StrEnum):
    NO_NUMBER = "no_number"
    NUMBER_MISMATCH = "number_mismatch"
    """里面的视频认出的是另一个番号."""
    MISSING_VOLUME = "missing_volume"
    UNSUPPORTED = "unsupported"
    """解不开的格式."""
    WRONG_PASSWORD = "wrong_password"
    BAD_ARCHIVE = "bad_archive"
    BAD_DOWNLOAD = "bad_download"
    NO_VIDEO = "no_video"
    """没有视频, 或视频读不出来."""
    DURATION_MISMATCH = "duration_mismatch"
    SAME_NAME = "same_name"
    """番号、分集、版本、清晰度都相同的另一份已经在了."""
    ALREADY_PACKED = "already_packed"
    """没打包的视频, 同一个文件已经在核实过的新包里."""
    TOO_BIG = "too_big"
    PACK_FAILED = "pack_failed"
    BAD_UPLOAD = "bad_upload"
    CHANGED = "changed"
    """115 上的旧文件和盘点时不一样了."""


class Cloud115File(SQLModel, table=True):
    __tablename__ = "cloud115_files"  # type: ignore[assignment]

    id: str = Field(primary_key=True)
    """115 的文件或目录 id."""
    parent_id: str = Field(index=True)
    is_dir: bool
    name: str
    path: str = Field(index=True)
    """从根目录算起的完整路径 (``/a/b/c.mp4``; 根目录为 ``/``), 盘点时按上级目录拼出."""
    size: int = Field(default=0, sa_type=sa.BigInteger)
    sha1: str | None = Field(default=None, index=True)
    pick_code: str | None = None
    duration_s: int | None = None
    definition: int | None = None
    """115 的清晰度档位 (见 ``cloud115.api.Entry.definition``)."""
    uploaded_at: datetime | None = None
    category: str = Field(default="other", index=True)
    """``cloud115.classify.Cloud115Category``; 规则变了会整表重算."""
    number: str | None = None
    """从文件名或上级文件夹名认出的番号."""
    number_from: str | None = None
    cd: int | None = None
    manual_number: str | None = None
    """用户手动认领的番号, 优先于 ``number``; 空串表示用户确认「这不是影片」."""
    match_key: str | None = Field(default=None, index=True)
    """生效番号的比对键 (``classify.match_key``), 与片库番号对上用."""
    hold: bool = Field(default=False, sa_column_kwargs={"server_default": sa.false()})
    """用户标了「不整理」: 整理清单不动它."""
    excluded: bool = Field(default=False, sa_column_kwargs={"server_default": sa.false()})
    """目录在「不盘点的文件夹」里: 只留这一行, 下面的内容不列."""
    seen_scan: int = Field(default=0, index=True)
    """最近一次列到它的盘点 id; 盘点做完时没列到的行删除."""
    listed_scan: int | None = None
    """目录: 哪一次盘点把它下面全部列完了."""


class Cloud115Mark(SQLModel, table=True):
    """没有要记的就没有行. ``manual_number`` / ``hold`` 在索引行上也有一份 (查询用), 索引行重建时从这里补回去."""

    __tablename__ = "cloud115_marks"  # type: ignore[assignment]

    file_id: str = Field(primary_key=True)
    """115 的文件 id: 改名、移动都不变."""
    origin: str | None = None
    """归档之前的完整路径. 来源、FC2 卖家与系列线索只写在原来的文件夹名里."""
    version: str | None = None
    """用户选的来源或破解模型 (``cloud115.versions.Versions.names``)."""
    manual_number: str | None = None
    hold: bool = Field(default=False, sa_column_kwargs={"server_default": sa.false()})
    updated_at: datetime = Field(default_factory=_utcnow)


SCAN_PAUSED = "paused"
"""用户暂停: 进度留着, 下次接着列."""
SCAN_ABANDONED = "abandoned"
"""用户中止或从头盘点: 这一次不再接着列, 下次从根目录重新列."""


class Cloud115Scan(SQLModel, table=True):
    __tablename__ = "cloud115_scans"  # type: ignore[assignment]

    id: int | None = Field(default=None, primary_key=True)
    started_at: datetime = Field(default_factory=_utcnow)
    finished_at: datetime | None = None
    dirs_listed: int = 0
    entries_seen: int = 0
    stopped: str | None = None
    """最近一次中途停下的原因类别 (``cloud115.api.StopReason``, 另有 ``SCAN_PAUSED`` / ``SCAN_ABANDONED``); 做完后清空."""
    rules_fp: str | None = None
    """写入 ``category`` 时用的分类规则指纹; 与当前规则不一致时整表重算."""

    @property
    def completed(self) -> bool:
        """整个范围都列完了. 中止的那次也有 ``finished_at`` (不再接着列), 但不算做完."""
        return self.finished_at is not None and self.stopped is None


class Cloud115Op(SQLModel, table=True):
    __tablename__ = "cloud115_ops"  # type: ignore[assignment]

    id: int | None = Field(default=None, primary_key=True)
    batch: int = Field(index=True)
    """所属批次: 执行它的 CLOUD115_APPLY 任务 id."""
    kind: str
    """``Cloud115OpKind``."""
    reason: str
    """``Cloud115OpReason``."""
    file_id: str
    name_before: str | None = None
    name_after: str | None = None
    parent_before: str | None = None
    parent_after: str | None = None
    path_before: str | None = None
    path_after: str | None = None
    size: int = Field(default=0, sa_type=sa.BigInteger)
    sha1: str | None = None
    status: str = Cloud115OpStatus.DONE.value
    """``Cloud115OpStatus``."""
    error: str | None = None
    """撤销失败的原因 (115 的错误码与提示)."""
    created_at: datetime = Field(default_factory=_utcnow)
    undone_at: datetime | None = None
    """撤销做成或没做成 (``undo_failed``) 的时刻."""


class Cloud115Original(SQLModel, table=True):
    """一份原档. 旧文件与包内文件的明细存 JSON, 结构见 ``cloud115.repack.records``."""

    __tablename__ = "cloud115_originals"  # type: ignore[assignment]

    id: int | None = Field(default=None, primary_key=True)
    source_id: str = Field(unique=True, index=True)
    """第一卷在 115 上的文件 id, 用来认出同一份."""
    number: str | None = None
    number_picked: bool = False
    """番号是用户填的."""
    match_key: str | None = Field(default=None, index=True)
    cd: int | None = None
    version: str
    """登记表里的来源名 (``Version.name``)."""
    version_folder: str
    origin: str
    """旧文件归档之前的位置."""
    path: str
    """第一卷现在的位置; 换完以后是新包的位置."""
    size: int = Field(default=0, sa_type=sa.BigInteger)
    """旧文件的总字节数."""
    packing: str
    """旧文件现在的样子 (``cloud115.repack.originals.Cloud115Packing``)."""
    sources: list[dict[str, object]] = Field(default_factory=list, sa_column=sa.Column(sa.JSON, nullable=False))
    status: Cloud115OriginalStatus = Field(default=Cloud115OriginalStatus.PENDING, sa_type=sa.String, index=True)
    step: Cloud115OriginalStep = Field(default=Cloud115OriginalStep.NEW, sa_type=sa.String)
    problem: Cloud115OriginalProblem | None = Field(default=None, sa_type=sa.String)
    detail: str | None = None
    accepted: list[str] = Field(default_factory=list, sa_column=sa.Column(sa.JSON, nullable=False))
    """用户看过、让照样往下做的问题 (``Cloud115OriginalProblem``)."""
    contents: list[dict[str, object]] = Field(default_factory=list, sa_column=sa.Column(sa.JSON, nullable=False))
    duration_s: int | None = None
    """里面视频的总时长."""
    duration_checked: bool | None = None
    """时长和标称片长对过 (``repack/runtimes.py``); 假 = 没有可比的."""
    width: int | None = None
    height: int | None = None
    frame_rate: float | None = None
    codec: str | None = None
    pack_name: str | None = None
    pack_size: int | None = Field(default=None, sa_type=sa.BigInteger)
    pack_sha1: str | None = None
    key_id: str | None = None
    remote_id: str | None = Field(default=None, index=True)
    """新包在 115 上的文件 id."""
    uploaded_at: datetime | None = None
    created_at: datetime = Field(default_factory=_utcnow)
    updated_at: datetime = Field(default_factory=_utcnow)


class Cloud115RepackState(SQLModel, table=True):
    """后台重新打包的开关, 只有一行; 没有行 = 还没开始过. 重启后照这里的接着做或接着停着."""

    __tablename__ = "cloud115_repack_state"  # type: ignore[assignment]

    id: int = Field(default=1, primary_key=True)
    running: bool = False
    trial_left: int | None = None
    """试做还剩几份; 做完就停. 空 = 一直做."""
    stopped: str | None = None
    """自己停下的原因 (``cloud115.repack.service.Cloud115PauseReason``); 用户停的为空."""
    error: str | None = None
    folder: str | None = None
    """中间文件现在放在哪; 设置里换了位置时据此清掉旧的."""
    updated_at: datetime = Field(default_factory=_utcnow)


class Cloud115JobKind(StrEnum):
    UPLOAD = "upload"
    """一部弃置片的几个包传到 115."""
    TRANSCODED = "transcoded"
    """换进片库的转码成品打包传到 115."""
    UNDISCARD = "undiscard"
    """本机没有的弃置包从 115 取回来, 再撤销弃置."""
    FETCH = "fetch"
    """115 上的一份原档取回本机."""
    RELOCATE = "relocate"
    """取回的影片搬到新设的文件夹, 不经过 115."""
    CLOUD = "cloud"
    """论坛找到的链接交给 115 云下载, 下好后接着取回."""
    CLOUD_MOVE = "cloud_move"
    """云下载的文件夹换了位置, 在 115 上把里面的搬过去."""


class Cloud115JobStatus(StrEnum):
    PENDING = "pending"
    WORKING = "working"
    """做了一部分, 中断后接着做."""
    WAITING = "waiting"
    """现在做不了, 到 ``wait_until`` 再看; 原因在 ``problem``."""
    PROBLEM = "problem"
    """做不下去, 等用户处理."""
    DONE = "done"
    CANCELED = "canceled"


class Cloud115JobProblem(StrEnum):
    BUSY = "busy"
    """这部片的弃置、撤销等任务还没做完."""
    NOT_DISCARDED = "not_discarded"
    """影片已经不是弃置状态."""
    NO_FOLDER = "no_folder"
    """没有设置放到本机哪个文件夹, 或那个文件夹不可用."""
    NO_PASSWORD = "no_password"
    """没有设置压缩包的密码."""
    PACK_MISSING = "pack_missing"
    """本机和 115 上都找不到包."""
    PACK_CHANGED = "pack_changed"
    """包和登记的不一样."""
    BAD_ARCHIVE = "bad_archive"
    """解不开, 或内容核对不上."""
    WRONG_PASSWORD = "wrong_password"
    """设置里的密码都打不开它."""
    NUMBER_MISMATCH = "number_mismatch"
    """里面的视频是另一个番号."""
    TARGET_TAKEN = "target_taken"
    """要放的位置已有别的同名文件."""
    GONE = "gone"
    """115 上的文件不在了或变了."""
    REJECTED = "rejected"
    """115 拒绝了某一步."""
    NO_SPACE = "no_space"
    CLOUD_RUNNING = "cloud_running"
    """115 正在下载, 过一会再看进度. 不算出了问题."""
    NO_LINKS = "no_links"
    """论坛找到的链接里没有能交给 115 的."""
    LINKS_FAILED = "links_failed"
    """能交的链接都试过了, 115 都没下成."""
    NO_QUOTA = "no_quota"
    """这个月的云下载配额用完了."""
    NOTHING_TO_FETCH = "nothing_to_fetch"
    """撤销弃置要用的包都在本机, 没有要从 115 取回的."""
    OLD_TASK = "old_task"
    """(fork) 115 上早有的离线任务挡住了重下, 等用户确认撤掉它."""


class Cloud115Job(SQLModel, table=True):
    """要与 115 传输的一件事. ``plan`` 随 ``kind`` 不同, 结构见 ``cloud115.jobs.records``."""

    __tablename__ = "cloud115_jobs"  # type: ignore[assignment]

    id: int | None = Field(default=None, primary_key=True)
    kind: Cloud115JobKind = Field(sa_type=sa.String)
    status: Cloud115JobStatus = Field(default=Cloud115JobStatus.PENDING, sa_type=sa.String, index=True)
    number: str
    variant: str = ""
    match_key: str = Field(index=True)
    metadata_id: int | None = None
    """片库条目; 条目删了也留着这一行, 不建外键."""
    plan: dict[str, object] = Field(default_factory=dict, sa_column=sa.Column(sa.JSON, nullable=False))
    problem: Cloud115JobProblem | None = Field(default=None, sa_type=sa.String)
    detail: str | None = None
    size: int = Field(default=0, sa_type=sa.BigInteger)
    """要传的总字节数; 0 = 还不知道."""
    wait_until: datetime | None = None
    created_at: datetime = Field(default_factory=_utcnow)
    updated_at: datetime = Field(default_factory=_utcnow)
    finished_at: datetime | None = None


class Cloud115JobState(SQLModel, table=True):
    """传输的开关, 只有一行; 没有行 = 照常进行."""

    __tablename__ = "cloud115_job_state"  # type: ignore[assignment]

    id: int = Field(default=1, primary_key=True)
    paused: bool = False
    stopped: str | None = None
    """自己停下的原因 (``cloud115.stops.Cloud115PauseReason``); 用户停的为空."""
    error: str | None = None
    updated_at: datetime = Field(default_factory=_utcnow)


class Cloud115KeyHold(SQLModel, table=True):
    """换包后因为钥匙没导出过而留着的一个旧文件. ``confirmed_at`` 有值 = 用户确认过不导出也删; 记录一直留着."""

    __tablename__ = "cloud115_key_holds"  # type: ignore[assignment]

    file_id: str = Field(primary_key=True)
    key_id: str = Field(primary_key=True)
    """装着它内容的新包用的钥匙; 查不到是哪把时为空串."""
    pack_id: str
    original_id: int | None = Field(default=None, index=True)
    """``cloud115_originals.id``."""
    number: str | None = None
    name: str
    path: str
    size: int
    sha1: str | None = None
    held_at: datetime = Field(default_factory=_utcnow)
    confirmed_at: datetime | None = None
    confirmed_by: str | None = None
    """谁: ``ui`` 是界面里点的, 脚本是自报的名字 (``amane.operator_context``)."""
    statement: str | None = None
    """按的哪个按钮, 或脚本带来的用户同意原话."""


class DiscardKeyExport(SQLModel, table=True):
    __tablename__ = "discard_key_exports"  # type: ignore[assignment]

    key_id: str = Field(primary_key=True)
    exported_at: datetime = Field(default_factory=_utcnow)
    """最近一次导出的时间."""

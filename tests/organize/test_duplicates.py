"""重复影片的版本规则: 同条目 + 版本相同 (Amane 写的 NFO > 片源文件夹设置 > 文件标记 > 条目类型) + 分段相容 + 不是同一物理文件.

版本标记只读 Amane 自己写的 NFO (用户 2026-12-19 定): 本文件的多数用例用 ``amane_nfo`` 夹具把视频旁的 NFO 当成 Amane 写的;
旧 NFO 与 ``.nfo.bak`` 不读的行为单独在文末用例里测, 不用夹具.
"""

import os
from pathlib import Path

import pytest

from amane.config.manager import ColdSettings, ConfigManager, HotSettings, NfoConfig, VersionFolder
from amane.db.models import MediaFile
from amane.organize import duplicates as duplicates_module
from amane.organize.duplicates import (
    ContentDifference,
    DuplicateVersion,
    FileVersion,
    NfoSummary,
    VersionSource,
    are_duplicates,
    compare_content,
    file_version,
    nfo_mosaic,
)
from amane.parsing import ContentType, Mosaic, file_phase_from_path, version_folders
from amane.parsing.nfo_files import is_nfo_backup
from amane.utils.path import path_key

pytestmark = pytest.mark.usefixtures("amane_nfo")


@pytest.fixture
def amane_nfo(monkeypatch: pytest.MonkeyPatch) -> None:
    """视频旁的 (非备份) NFO 都当成 Amane 写的; 判断「是不是 Amane 写的」本身在文末单独测."""
    monkeypatch.setattr(duplicates_module, "is_amane_nfo", lambda path: not is_nfo_backup(path))


def _mf(
    ident: int,
    name: str,
    *,
    metadata_id: int | None = 1,
    mosaic: Mosaic | None = None,
    has_external_subtitle: bool = False,
    definition: str | None = None,
    library_id: int = 1,
) -> MediaFile:
    return MediaFile(
        id=ident,
        path=f"/lib/{name}",
        path_key=path_key(f"/lib/{name}"),
        library_id=library_id,
        metadata_id=metadata_id,
        mosaic=mosaic,
        has_external_subtitle=has_external_subtitle,
        definition=definition,
    )


@pytest.mark.parametrize(
    ("left", "right", "content_type", "expected"),
    [
        # 版本: 相同才算重复, 无标记的有码条目文件是普通版.
        (_mf(1, "ABC-123.mp4"), _mf(2, "ABC-123 (1).mp4"), ContentType.CENSORED, True),
        (_mf(1, "ABC-123.mp4"), _mf(2, "ABC-123-U.mp4", mosaic=Mosaic.CRACKED), ContentType.CENSORED, False),
        (
            _mf(1, "ABC-123-U.mp4", mosaic=Mosaic.CRACKED),
            _mf(2, "ABC-123-LTX.mp4", mosaic=Mosaic.CRACKED),
            ContentType.CENSORED,
            True,
        ),
        (
            _mf(1, "ABC-123.mp4", mosaic=Mosaic.LEAKED),
            _mf(2, "ABC-123.mkv", mosaic=Mosaic.CRACKED),
            ContentType.CENSORED,
            False,
        ),
        (_mf(1, "ABC-123.mp4"), _mf(2, "ABC-123.mkv", mosaic=Mosaic.UNCENSORED), ContentType.CENSORED, False),
        # (fork) 有码条目上记着无码的是无码流出 (单写无码的记下时已分成破解).
        (
            _mf(1, "ABC-123.mp4", mosaic=Mosaic.CRACKED),
            _mf(2, "ABC-123.mkv", mosaic=Mosaic.UNCENSORED),
            ContentType.CENSORED,
            False,
        ),
        (
            _mf(1, "ABC-123.mp4", mosaic=Mosaic.LEAKED),
            _mf(2, "ABC-123.mkv", mosaic=Mosaic.UNCENSORED),
            ContentType.CENSORED,
            False,
        ),
        # 无码条目: 无标记文件与带无码标记的文件版本都是无码.
        (_mf(1, "ABC-123.mp4"), _mf(2, "ABC-123.mkv", mosaic=Mosaic.UNCENSORED), ContentType.UNCENSORED, True),
        # 有码与类型未知都是普通版.
        (_mf(1, "ABC-123.mp4"), _mf(2, "ABC-123.mkv"), ContentType.WESTERN, True),
        (_mf(1, "ABC-123.mp4"), _mf(2, "ABC-123.mkv"), None, True),
        # 分段: 相等或任一侧不分段算重复, CD1 与 CD2 不算.
        (_mf(1, "ABC-123-CD1.mp4"), _mf(2, "ABC-123-CD1.mkv"), ContentType.CENSORED, True),
        (_mf(1, "ABC-123-CD1.mp4"), _mf(2, "ABC-123.mp4"), ContentType.CENSORED, True),
        (_mf(1, "ABC-123.mp4"), _mf(2, "ABC-123-CD2.mp4"), ContentType.CENSORED, True),
        (_mf(1, "ABC-123-CD1.mp4"), _mf(2, "ABC-123-CD2.mp4"), ContentType.CENSORED, False),
        # 中文字幕与分辨率不区分版本.
        (
            _mf(1, "ABC-123.mp4", definition="1080p"),
            _mf(2, "ABC-123-C.mp4", has_external_subtitle=True, definition="4k"),
            ContentType.CENSORED,
            True,
        ),
        # 条目: 不同条目、未绑定条目、同一个文件行都不算.
        (_mf(1, "ABC-123.mp4"), _mf(2, "ABC-123.mkv", metadata_id=2), ContentType.CENSORED, False),
        (_mf(1, "ABC-123.mp4", metadata_id=None), _mf(2, "ABC-123.mkv", metadata_id=None), None, False),
        (_mf(1, "ABC-123.mp4"), _mf(1, "ABC-123.mp4"), ContentType.CENSORED, False),
    ],
    ids=lambda v: v.id if isinstance(v, MediaFile) else None,
)
def test_version_rules(left: MediaFile, right: MediaFile, content_type: ContentType | None, expected: bool) -> None:
    assert are_duplicates(left, right, content_type) is expected
    assert are_duplicates(right, left, content_type) is expected


def test_same_physical_file_is_not_duplicate(tmp_path: Path) -> None:
    original = tmp_path / "ABC-123.mp4"
    original.write_bytes(b"v")
    link = tmp_path / "ABC-123 copy.mp4"
    os.link(original, link)
    other = tmp_path / "ABC-123 other.mp4"
    other.write_bytes(b"v")
    mf = lambda ident, path: MediaFile(id=ident, path=str(path), path_key=path_key(path), library_id=1, metadata_id=1)  # noqa: E731
    assert not are_duplicates(mf(1, original), mf(2, link), ContentType.CENSORED)
    assert are_duplicates(mf(1, original), mf(3, other), ContentType.CENSORED)


def _video(tmp_path: Path, name: str = "ABC-123.mp4") -> Path:
    video = tmp_path / name
    video.write_bytes(b"v")
    return video


def _write_nfo(path: Path, body: str) -> None:
    path.write_text(f"<movie><title>t</title>{body}</movie>", encoding="utf-8")


@pytest.mark.parametrize(
    ("body", "expected"),
    [
        ("<tag>流出</tag>", Mosaic.LEAKED),
        ("<genre>Leaked</genre>", Mosaic.LEAKED),
        ("<tag> 破解 </tag>", Mosaic.CRACKED),
        ("<genre>CRACKED</genre>", Mosaic.CRACKED),
        ("<tag>无码</tag>", Mosaic.UNCENSORED),
        ("<tag>無碼</tag>", Mosaic.UNCENSORED),
        ("<genre>Uncensored</genre>", Mosaic.UNCENSORED),
        # 一项里或多项之间同时命中: 破解 > 流出 > 无码.
        ("<tag>无码流出</tag>", Mosaic.UNCENSORED),  # (fork, D1265) 无码流出归无码
        ("<tag>无码破解</tag>", Mosaic.CRACKED),
        ("<tag>无码</tag><genre>破解</genre>", Mosaic.CRACKED),
        ("<tag>无码</tag><tag>破解</tag><tag>流出</tag>", Mosaic.CRACKED),
        ("<tag>破解流出</tag>", Mosaic.CRACKED),
        # 「AI破解」标签是整部片的, 不当作这一份的马赛克标记.
        ("<tag>AI破解</tag>", None),
        # 片商 / 发行商项不算, 写法宽松.
        ("<tag>片商: 无码工房</tag>", None),
        ("<tag>片商：Uncensored Studio</tag>", None),
        ("<tag>  发行商 ： 流出社</tag>", None),
        ("<tag>片商: 无码工房</tag><tag>破解</tag>", Mosaic.CRACKED),
        # 只看 tag 与 genre.
        ("<title>流出</title><plot>无码</plot>", None),
        ("<tag>中文字幕</tag>", None),
    ],
)
def test_nfo_version_table(tmp_path: Path, body: str, expected: Mosaic | None) -> None:
    video = _video(tmp_path)
    _write_nfo(video.with_suffix(".nfo"), body)
    assert nfo_mosaic(video) is expected


def test_nfo_locating(tmp_path: Path) -> None:
    """目录里只有一个视频时认唯一的 .nfo (movie.nfo); 平铺目录里别人的 NFO 不算; 预告片不算视频."""
    folder = tmp_path / "ABC-123"
    folder.mkdir()
    video = _video(folder)
    _write_nfo(folder / "movie.nfo", "<tag>流出</tag>")
    assert nfo_mosaic(video) is Mosaic.LEAKED
    (folder / "ABC-123-trailer.mp4").write_bytes(b"t")
    assert nfo_mosaic(video, r"(?i)trailer") is Mosaic.LEAKED
    assert nfo_mosaic(video) is None  # 预告片规则缺省时它算另一个视频
    (folder / "ABC-123-2.mp4").write_bytes(b"v")
    assert nfo_mosaic(video, r"(?i)trailer") is None


@pytest.mark.parametrize(
    "raw", ["<movie><tag>流出".encode(), b"", b"\xff\xfe not xml", b"<movie><tag>&bogus;</tag></movie>"]
)
def test_broken_nfo_does_not_raise(tmp_path: Path, raw: bytes) -> None:
    video = _video(tmp_path)
    video.with_suffix(".nfo").write_bytes(raw)
    assert nfo_mosaic(video) is None
    assert nfo_mosaic(tmp_path / "missing.mp4") is None


def test_version_priority_and_source(tmp_path: Path) -> None:
    video = _video(tmp_path)
    cracked_name = _mf(1, "x.mp4", mosaic=Mosaic.CRACKED)
    cracked_name.path = str(video)
    # 无 NFO: 文件标记优先于条目类型, 再其次条目类型, 最后普通版.
    assert file_version(cracked_name, ContentType.UNCENSORED) == FileVersion(
        DuplicateVersion.CRACKED, VersionSource.FILENAME
    )
    plain = _mf(2, "x.mp4")
    plain.path = str(video)
    assert file_version(plain, ContentType.UNCENSORED) == FileVersion(
        DuplicateVersion.NORMAL, VersionSource.CONTENT_TYPE
    )
    assert file_version(plain, ContentType.CENSORED) == FileVersion(DuplicateVersion.NORMAL, VersionSource.NONE)
    # NFO 优先于文件名.
    _write_nfo(video.with_suffix(".nfo"), "<tag>流出</tag>")
    assert file_version(cracked_name, ContentType.UNCENSORED) == FileVersion(DuplicateVersion.LEAKED, VersionSource.NFO)


@pytest.mark.parametrize(
    ("left_meta", "right_meta", "left_number", "right_number", "by_number", "expected"),
    [
        # 两边都未绑定、番号相同: 默认不算重复 (整理阶段只认同一条目); 只有扫描阶段的提醒显式按番号比.
        (None, None, "ABC-123", "ABC-123", False, False),
        (None, None, "ABC-123", "abc-123", True, True),
        (None, 5, "ABC-123", "ABC-123", True, True),
        (None, None, "ABC-123", "ABC-124", True, False),
        (None, None, None, "ABC-123", True, False),
        # 两边都已绑定: 一律看条目, 兄弟条目 (同号不同片) 不算.
        (1, 2, "ABC-123", "ABC-123", True, False),
        (1, 1, "ABC-123", "ABC-123", True, True),
    ],
)
def test_unbound_by_number(
    left_meta: int | None,
    right_meta: int | None,
    left_number: str | None,
    right_number: str | None,
    by_number: bool,
    expected: bool,
) -> None:
    left = MediaFile(
        id=1,
        path="/lib/a/ABC-123.mp4",
        path_key=path_key("/lib/a/ABC-123.mp4"),
        library_id=1,
        metadata_id=left_meta,
        number=left_number,
    )
    right = MediaFile(
        id=2,
        path="/lib/b/ABC-123.mkv",
        path_key=path_key("/lib/b/ABC-123.mkv"),
        library_id=1,
        metadata_id=right_meta,
        number=right_number,
    )
    assert are_duplicates(left, right, ContentType.CENSORED, unbound_by_number=by_number) is expected
    if not by_number:
        assert are_duplicates(left, right, ContentType.CENSORED) is expected


def test_are_duplicates_reads_nfo(tmp_path: Path) -> None:
    left, right = _video(tmp_path, "ABC-123.mp4"), _video(tmp_path, "ABC-123 b.mp4")
    mf = lambda ident, path: MediaFile(id=ident, path=str(path), path_key=path_key(path), library_id=1, metadata_id=1)  # noqa: E731
    a, b = mf(1, left), mf(2, right)
    assert are_duplicates(a, b, ContentType.CENSORED)  # 都无标记
    _write_nfo(left.with_suffix(".nfo"), "<tag>流出</tag>")
    assert not are_duplicates(a, b, ContentType.CENSORED)
    assert not are_duplicates(b, a, ContentType.CENSORED)
    _write_nfo(right.with_suffix(".nfo"), "<genre>Leaked</genre>")
    assert are_duplicates(a, b, ContentType.CENSORED)
    # 中文字幕不影响版本.
    _write_nfo(left.with_suffix(".nfo"), "<tag>流出</tag><tag>中文字幕</tag>")
    assert are_duplicates(a, b, ContentType.CENSORED)


def _summary(**kwargs: object) -> NfoSummary:
    return NfoSummary.model_validate(kwargs)


def _full_nfo(
    path: Path, *, actors: tuple[str, ...] = (), premiered: str = "", studio: str = "", publisher: str = ""
) -> None:
    body = "".join(f"<actor><name>{a}</name></actor>" for a in actors)
    for tag, value in (("premiered", premiered), ("studio", studio), ("publisher", publisher)):
        if value:
            body += f"<{tag}>{value}</{tag}>"
    _write_nfo(path, body + "<runtime>120</runtime>")


def _mf_at(path: Path) -> MediaFile:
    return MediaFile(id=1, path=str(path), path_key=path_key(path), library_id=1, metadata_id=1)


D = ContentDifference.DURATION


@pytest.mark.parametrize(
    ("left_seconds", "right_seconds", "differences"),
    [
        # 时长: 超过 10 分钟且超过较长一方的 15%.
        (7200, 5400, (D,)),
        (7200, 6700, ()),  # 差 8 分多, 不到 10 分钟
        (8000, 7300, ()),  # 差 11 分多, 但不到较长一方的 15% (20 分钟)
        (7200, None, ()),  # 缺一边不判
        (None, None, ()),
    ],
)
def test_compare_content_uses_measured_duration_only(
    left_seconds: float | None, right_seconds: float | None, differences: tuple[ContentDifference, ...]
) -> None:
    result = compare_content(left_seconds, right_seconds)
    assert result.differences == differences
    assert result.looks_different is bool(differences)
    assert compare_content(right_seconds, left_seconds).differences == differences


def test_compare_content_uses_web_runtimes_and_amane_nfo_products() -> None:
    """内容比对还看库里网上刮到的各商品片长 (一份吻合、另一份都不吻合 -> 不同) 和两份 Amane NFO 的商品编号 / 来源地址."""
    web = [127, 130]  # 同号两个商品: 配信 / DVD
    assert compare_content(7620, 7800, web_runtimes=web).differences == ()  # 都吻合: 同一部
    assert compare_content(7620, 9600, web_runtimes=web).differences == (D, ContentDifference.WEB_RUNTIME)
    only_one = compare_content(7620, 8300, web_runtimes=web)  # 差不到 15% 的时长差: 只靠网上片长分出
    assert only_one.differences == (ContentDifference.WEB_RUNTIME,) and only_one.looks_different
    assert compare_content(7620, 8300).differences == ()  # 没有网上片长不判
    assert compare_content(7620, None, web_runtimes=web).differences == ()
    a = NfoSummary(product_ids={"dmmid": "a1"}, source_url="https://x/1")
    assert compare_content(left_nfo=a, right_nfo=NfoSummary(product_ids={"dmmid": "a2"})).differences == (
        ContentDifference.PRODUCT,
    )
    assert compare_content(left_nfo=a, right_nfo=NfoSummary(source_url="https://x/2")).differences == (
        ContentDifference.PRODUCT,
    )
    assert compare_content(left_nfo=a, right_nfo=NfoSummary(product_ids={"mgstageid": "z"})).differences == ()
    assert (
        compare_content(
            left_nfo=a, right_nfo=NfoSummary(product_ids={"dmmid": "a1"}, source_url="https://x/1")
        ).differences
        == ()
    )


def test_different_version_but_very_different_duration_is_duplicate(tmp_path: Path) -> None:
    """版本不同但实测时长差很多: 内容明显不同, 照旧交给人工确认 (算重复); 演员 / 年份 / 片商不再比."""
    left, right = _video(tmp_path, "ABC-123.mp4"), _video(tmp_path, "ABC-123 b.mp4")
    a, b = _mf_at(left), _mf_at(right)
    b.id = 2
    # NFO 里演员完全不同也不算内容不同 (NFO 内容不参与比对)
    _full_nfo(left.with_suffix(".nfo"), actors=("甲",))
    _write_nfo(right.with_suffix(".nfo"), "<actor><name>乙</name></actor><tag>流出</tag>")
    assert not are_duplicates(a, b, ContentType.CENSORED)
    assert not are_duplicates(b, a, ContentType.CENSORED)
    # 时长差得很多: 内容不同, 算重复 (人工确认)
    a.duration, b.duration = 7200, 3000
    assert are_duplicates(a, b, ContentType.CENSORED)
    assert are_duplicates(b, a, ContentType.CENSORED)
    # 时长差在窗口内: 不算
    b.duration = 6900
    assert not are_duplicates(a, b, ContentType.CENSORED)
    # 分段不相容时, 内容再不同也不算.
    cd1, cd2 = _video(tmp_path, "ABC-123-CD1.mp4"), _video(tmp_path, "ABC-123-CD2.mp4")
    c, d = _mf_at(cd1), _mf_at(cd2)
    d.id, d.mosaic = 3, Mosaic.LEAKED
    c.duration, d.duration = 7200, 3000
    assert not are_duplicates(c, d, ContentType.CENSORED)


# --- 特典版: NFO 带「特典版」标签的文件是单独的内容版次 (Q157) ---


@pytest.mark.parametrize(
    ("left_body", "right_body", "left_min", "right_min", "expected"),
    [
        # 一边是特典版、另一边不是, 实测时长差超过 max(3 分, 3%): 不同的内容版次, 不算重复 (SDDE-733: 164 vs 149)
        ("<tag>特典版</tag>", "<tag>x</tag>", 164, 149, False),
        ("<tag>x</tag>", "<genre>特典版</genre>", 149, 164, False),
        ("<tag>特典版</tag>", "", 164, 149, False),
        # 时长差在窗口内 (3 分 / 3% 取大): 判断不了, 照原规则 (版本相同即重复)
        ("<tag>特典版</tag>", "<tag>x</tag>", 150, 148, True),
        ("<tag>特典版</tag>", "<tag>x</tag>", 152, 149, True),  # 差 3 分, 在 4.47 分的窗口内
        ("<tag>特典版</tag>", "<tag>x</tag>", 154, 149, False),  # 差 5 分 > 3% x 149 = 4.47 分
        ("<tag>特典版</tag>", "<tag>x</tag>", 309, 300, True),  # 3% 窗口 9 分: 差 9 分不超过
        ("<tag>特典版</tag>", "<tag>x</tag>", 309.5, 300, False),
        # 任一份时长缺失: 判断不了, 照原规则
        ("<tag>特典版</tag>", "<tag>x</tag>", None, 149, True),
        ("<tag>特典版</tag>", "<tag>x</tag>", 164, None, True),
        # 两份都是特典版 (时长相同) 或都不是: 照普通规则
        ("<tag>特典版</tag>", "<tag>特典版</tag>", 164, 164, True),
        ("<tag>特典版</tag>", "<tag>特典版</tag>", 164, 149, True),
        ("<tag>x</tag>", "<tag>x</tag>", 164, 149, True),
        # 特典版里的流出 / 破解版本照旧区分
        ("<tag>特典版</tag><tag>流出</tag>", "<tag>特典版</tag>", 164, 164, False),
        ("<tag>特典版</tag><tag>流出</tag>", "<tag>特典版</tag><tag>流出</tag>", 164, 164, True),
        # 带标签的那份反而更短: 不是「多出特典影像」, 判断不了, 照原规则
        ("<tag>特典版</tag>", "<tag>x</tag>", 149, 164, True),
        # 标签不是整项等于「特典版」(只是含有这几个字) 不算
        ("<tag>特典版风格</tag>", "<tag>x</tag>", 164, 149, True),
    ],
)
def test_special_edition_is_its_own_version_for_duplicates(
    tmp_path: Path, left_body: str, right_body: str, left_min: float | None, right_min: float | None, expected: bool
) -> None:
    left, right = _video(tmp_path, "ABC-123.mp4"), _video(tmp_path, "ABC-123 b.mp4")
    for video, body in ((left, left_body), (right, right_body)):
        if body:
            _write_nfo(video.with_suffix(".nfo"), body)
    a = MediaFile(
        id=1,
        path=str(left),
        path_key=path_key(left),
        library_id=1,
        metadata_id=1,
        duration=None if left_min is None else left_min * 60,
    )
    b = MediaFile(
        id=2,
        path=str(right),
        path_key=path_key(right),
        library_id=1,
        metadata_id=1,
        duration=None if right_min is None else right_min * 60,
    )
    assert are_duplicates(a, b, ContentType.CENSORED) is expected
    assert are_duplicates(b, a, ContentType.CENSORED) is expected


def test_special_edition_does_not_change_version_or_priority(tmp_path: Path) -> None:
    video = _video(tmp_path)
    media = MediaFile(id=1, path=str(video), path_key=path_key(video), library_id=1, metadata_id=1)
    _write_nfo(video.with_suffix(".nfo"), "<tag>特典版</tag>")
    assert file_version(media, ContentType.CENSORED) == FileVersion(
        DuplicateVersion.NORMAL, VersionSource.NONE, special_edition=True
    )
    _write_nfo(video.with_suffix(".nfo"), "<tag>特典版</tag><tag>流出</tag>")
    found = file_version(media, ContentType.CENSORED)
    assert (found.version, found.source, found.special_edition) == (DuplicateVersion.LEAKED, VersionSource.NFO, True)
    assert nfo_mosaic(video) is Mosaic.LEAKED


@pytest.mark.parametrize(
    ("left_name", "right_name", "expected"),
    [
        ("ABC-123.mp4", "ABC-123-CD1.mp4", True),  # 整片对 CD1: 时长差来自分段, 照原规则算重复
        ("ABC-123-CD1.mp4", "ABC-123.mp4", True),
        ("ABC-123-CD1.mp4", "ABC-123-CD1 b.mp4", False),  # 分段号相同: 照常比时长
        ("ABC-123.mp4", "ABC-123 b.mp4", False),  # 都不分段: 照常比时长
    ],
)
def test_special_edition_duration_gap_ignores_split_parts(
    tmp_path: Path, left_name: str, right_name: str, expected: bool
) -> None:
    left, right = _video(tmp_path, left_name), _video(tmp_path, right_name)
    _write_nfo(left.with_suffix(".nfo"), "<tag>特典版</tag>")
    _write_nfo(right.with_suffix(".nfo"), "<tag>x</tag>")
    a = MediaFile(id=1, path=str(left), path_key=path_key(left), library_id=1, metadata_id=1, duration=164 * 60)
    b = MediaFile(id=2, path=str(right), path_key=path_key(right), library_id=1, metadata_id=1, duration=60 * 60)
    assert are_duplicates(a, b, ContentType.CENSORED) is expected
    assert are_duplicates(b, a, ContentType.CENSORED) is expected


def test_amane_nfo_products_and_web_runtimes_decide_content_for_different_versions(tmp_path: Path) -> None:
    """版本不同时: 两份 Amane NFO 商品编号不同, 或网上片长只与一份吻合, 也算内容不同 (交人工确认); 否则不算."""
    left, right = _video(tmp_path, "ABC-123.mp4"), _video(tmp_path, "ABC-123 b.mp4")
    a, b = _mf_at(left), _mf_at(right)
    b.id = 2
    a.duration = b.duration = 7200
    _write_nfo(left.with_suffix(".nfo"), "<dmmid>cid_a</dmmid>")
    _write_nfo(right.with_suffix(".nfo"), "<dmmid>cid_a</dmmid><tag>流出</tag>")
    assert not are_duplicates(a, b, ContentType.CENSORED)  # 版本不同, 商品相同、时长相同: 不算
    _write_nfo(right.with_suffix(".nfo"), "<dmmid>cid_b</dmmid><tag>流出</tag>")
    assert are_duplicates(a, b, ContentType.CENSORED)  # 商品编号不同
    _write_nfo(right.with_suffix(".nfo"), "<dmmid>cid_a</dmmid><tag>流出</tag>")
    b.duration = 7900  # 差 11 分多, 不到 15%: 单靠时长差分不出
    assert not are_duplicates(a, b, ContentType.CENSORED)
    assert are_duplicates(a, b, ContentType.CENSORED, web_runtimes=[120])  # 网上片长 120 分: 只有 a 吻合


def test_web_runtimes_and_year_come_from_current_web_snapshots() -> None:
    from amane.organize.duplicates import web_runtimes_of, web_year_of

    raw = {
        "dmm": {"runtime": 127, "release": "2009-05-01"},
        "mgstage": {"runtime": 160, "release": "2005-01-01"},
        "local_nfo": {"runtime": 90, "release": "1999-01-01"},  # 旧 NFO 不是网上资料
    }
    assert web_runtimes_of(raw) == [127, 160]
    assert web_year_of(raw, 127 * 60.0, 160 * 60.0) == 2009
    assert web_year_of(raw, 90 * 60.0, 160 * 60.0) is None  # 只有旧 NFO 吻合: 不取
    assert web_year_of(raw, None) is None
    close = {**raw, "mgstage": {"runtime": 130, "release": "2005-01-01"}}
    assert web_year_of(close, 128.5 * 60, 200 * 60.0) is None  # 两个商品都吻合且年份不同: 不猜


def test_web_year_needs_the_blocked_file_to_match_and_the_library_file_not_to() -> None:
    """条目 raw 记的是已在库那份所属的片: 两份都吻合时返回它的年份会选回原片, 所以返回 None; 只取被拦文件独有吻合的商品年份."""
    from amane.organize.duplicates import web_year_of

    raw = {
        "dmm": {"runtime": 120, "release": "2009-05-01"},
        "mgstage": {"runtime": 90, "release": "2005-01-01", "_identity": {"state": "demoted"}},  # 同作品不同商品
    }
    assert web_year_of(raw, 120 * 60.0, 120 * 60.0) is None  # 两份都吻合: 让用户补
    assert web_year_of(raw, 90 * 60.0, 120 * 60.0) == 2005  # 被拦文件独有吻合 (被降级的站里找到另一个商品)
    assert web_year_of(raw, 120 * 60.0, 90 * 60.0) == 2009
    disputed = {"x": {"runtime": 90, "release": "2005-01-01", "_identity": {"state": "disputed"}}}
    assert web_year_of(disputed, 90 * 60.0, 120 * 60.0) is None  # 存疑的站不算


def test_web_runtimes_include_other_products_of_the_same_work() -> None:
    from amane.organize.duplicates import web_runtimes_of

    raw = {
        "dmm": {"runtime": 120, "release": "2009-05-01"},
        "mgstage": {"runtime": 128, "_identity": {"state": "demoted"}},  # 配信版
        "x": {"runtime": 77, "_identity": {"state": "disputed"}},
        "local_nfo": {"runtime": 50},
    }
    assert web_runtimes_of(raw) == [120, 128]


def test_product_difference_compares_ids_or_normalized_same_site_urls_only() -> None:
    from amane.organize.duplicates import product_differences

    a = NfoSummary(product_ids={"dmmid": "a1"}, source_url="https://www.Site.com/p/1/?x=1")
    assert product_differences(a, NfoSummary(product_ids={"dmmid": "a2"}, source_url="https://other.com/q")) == [
        "dmmid"
    ]
    # 有同名商品编号且相同: 地址写法不同不算
    assert product_differences(a, NfoSummary(product_ids={"dmmid": "a1"}, source_url="https://other.com/q")) == []
    b = NfoSummary(source_url="https://site.com/p/1")
    c = NfoSummary(source_url="https://site.com/p/1/#top")
    assert product_differences(b, c) == []  # 规范化后相同
    assert product_differences(b, NfoSummary(source_url="https://site.com/p/2")) == ["website"]
    assert product_differences(b, NfoSummary(source_url="https://elsewhere.net/p/2")) == []  # 不同站只是挑了不同来源


def test_web_year_is_none_when_the_library_file_duration_is_unknown() -> None:
    from amane.organize.duplicates import web_year_of

    raw = {"dmm": {"runtime": 120, "release": "2019-05-01"}}
    assert web_year_of(raw, 118 * 60.0, None) is None  # 分不出对上的是不是已在库那部: 让用户补年份


def test_excluded_snapshots_are_not_references_but_do_give_the_other_films_year() -> None:
    """被站级核对排除 (excluded / held) 的快照是判为另一部片的: 不是内容比对的参照片长; 但是找「另一部片的年份」的线索."""
    from amane.organize.duplicates import web_runtimes_of, web_year_of

    raw = {
        "dmm": {"runtime": 120, "release": "2019-05-01"},
        "javbus": {"runtime": 135, "release": "2012-03-01", "_identity": {"state": "excluded"}},
    }
    assert web_runtimes_of(raw) == [120]
    assert web_year_of(raw, 135 * 60.0, 120 * 60.0) == 2012
    # 两份文件 120 / 135: 只有 120 吻合参照 -> 内容比对判不同 (135 不是参照片长, 吻合一边不吻合另一边)
    diff = compare_content(120 * 60.0, 135 * 60.0, web_runtimes=web_runtimes_of(raw))
    assert ContentDifference.WEB_RUNTIME in diff.differences and diff.looks_different


def _sourced(ident: int, path: str, *, metadata_id: int = 1, definition: str | None = None) -> MediaFile:
    """来源文件夹里还没整理的文件: 版本标记按入库时同一条路径解析得出."""
    return MediaFile(
        id=ident,
        path=path,
        path_key=path_key(path),
        library_id=1,
        metadata_id=metadata_id,
        mosaic=file_phase_from_path(path)["mosaic"],
        definition=definition,
    )


@pytest.mark.parametrize(
    ("folder", "version"),
    [
        ("普通", DuplicateVersion.NORMAL),
        ("破解", DuplicateVersion.CRACKED),
        ("流出", DuplicateVersion.LEAKED),
        ("无码流出", DuplicateVersion.UNCENSORED),
        ("[無碼流出]", DuplicateVersion.UNCENSORED),
        ("无码", DuplicateVersion.CRACKED),
    ],
)
def test_version_from_source_folder_name_without_project_nfo(folder: str, version: DuplicateVersion) -> None:
    media = _sourced(1, f"/src/{folder}/ABC-123.mp4")
    assert file_version(media, ContentType.CENSORED, disk=False).version is version
    plain = _sourced(2, "/src/other/ABC-123.mp4")
    assert are_duplicates(media, plain, ContentType.CENSORED, disk=False) is (version is DuplicateVersion.NORMAL)


@pytest.mark.parametrize(
    ("left_folder", "right_folder", "expected"),
    [("a", "b", True), ("破解", "破解", True), ("无码流出", "b", False), ("破解", "无码流出", False)],
)
def test_resolution_is_a_separate_dimension(left_folder: str, right_folder: str, expected: bool) -> None:
    """同版本的 4K 与 1080p 算重复; 不同版本的不因分辨率算重复."""
    left = _sourced(1, f"/src/{left_folder}/ABC-123.mp4", definition="4K")
    right = _sourced(2, f"/src/{right_folder}/ABC-123.mkv", definition="1080p")
    assert are_duplicates(left, right, ContentType.CENSORED, disk=False) is expected


def test_compilation_is_not_duplicate_of_normal_release() -> None:
    """总集编 / 精选是另一个番号、另一个条目: 与普通版分辨率不同也不算重复."""
    normal = _sourced(1, "/src/a/ABC-123.mp4", definition="1080p")
    compilation = _sourced(2, "/src/a/ABCD-456.mp4", metadata_id=2, definition="4K")
    assert not are_duplicates(normal, compilation, ContentType.CENSORED, disk=False)


def test_four_versions() -> None:
    assert [v.value for v in DuplicateVersion] == ["normal", "uncensored", "cracked", "leaked"]


def test_ai_tag_of_the_film_is_not_a_file_mark(tmp_path: Path) -> None:
    """「AI破解」标签写进整部片每一份的 NFO: 正常发行的那份不因此算破解. 文件名写着 AI破解 的是破解."""
    video = _video(tmp_path)
    _write_nfo(video.with_suffix(".nfo"), "<tag>AI破解</tag><tag>L2DX</tag>")
    plain = _mf(1, "x.mp4")
    plain.path = str(video)
    assert file_version(plain, ContentType.CENSORED) == FileVersion(DuplicateVersion.NORMAL, VersionSource.NONE)
    named = _sourced(2, "/src/a/ABC-123-AI破解.mp4")
    assert file_version(named, ContentType.CENSORED, disk=False).version is DuplicateVersion.CRACKED


@pytest.fixture
def folders(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setattr(version_folders, "_folders", ())
    version_folders.register_version_folders(
        [("/src/c", "cracked"), ("/src/l", "leaked"), ("/src/l/n", "normal"), ("/src/u", "uncensored")]
    )


@pytest.mark.parametrize(
    ("path", "content_type", "version", "conflict"),
    [
        ("/src/c/ABC-123.mp4", ContentType.CENSORED, DuplicateVersion.CRACKED, None),
        ("/src/c/x/ABC-123-AI破解.mp4", ContentType.CENSORED, DuplicateVersion.CRACKED, None),
        ("/src/c/ABC-123-流出.mp4", ContentType.CENSORED, DuplicateVersion.CRACKED, DuplicateVersion.LEAKED),
        ("/src/l/ABC-123.mp4", ContentType.CENSORED, DuplicateVersion.LEAKED, None),
        ("/src/l/n/ABC-123.mp4", ContentType.CENSORED, DuplicateVersion.NORMAL, None),
        ("/src/l/n/ABC-123-破解.mp4", ContentType.CENSORED, DuplicateVersion.NORMAL, DuplicateVersion.CRACKED),
        # 文件夹名上的字让位给设置.
        ("/src/c/流出/ABC-123.mp4", ContentType.CENSORED, DuplicateVersion.CRACKED, None),
        ("/src/u/ABC-123-无码.mp4", ContentType.UNCENSORED, DuplicateVersion.NORMAL, None),
        # 有码番号放在标「无码」的文件夹: 按破解.
        ("/src/u/ABC-123.mp4", ContentType.CENSORED, DuplicateVersion.CRACKED, None),
        ("/src/u/ABC-123-无码.mp4", ContentType.CENSORED, DuplicateVersion.CRACKED, None),
        ("/src/u/ABC-123-流出.mp4", ContentType.CENSORED, DuplicateVersion.CRACKED, DuplicateVersion.LEAKED),
    ],
)
@pytest.mark.usefixtures("folders")
def test_source_folder_setting(
    path: str, content_type: ContentType, version: DuplicateVersion, conflict: DuplicateVersion | None
) -> None:
    found = file_version(_sourced(1, path), content_type, disk=False)
    assert (found.version, found.source, found.conflict) == (version, VersionSource.FOLDER, conflict)


@pytest.mark.usefixtures("folders")
def test_project_nfo_wins_over_folder_setting(tmp_path: Path) -> None:
    video = _video(tmp_path)
    version_folders.register_version_folders([(str(tmp_path), "cracked")])
    _write_nfo(video.with_suffix(".nfo"), "<tag>流出</tag>")
    media = _mf(1, "x.mp4")
    media.path = str(video)
    assert file_version(media, ContentType.CENSORED) == FileVersion(DuplicateVersion.LEAKED, VersionSource.NFO)


def test_version_folders_setting(monkeypatch: pytest.MonkeyPatch, tmp_path: Path) -> None:
    """设置里给片源文件夹定的版本决定查重的版本; 改设置随之改变."""
    monkeypatch.setattr(version_folders, "_folders", ())
    media = _sourced(1, "/src/a/ABC-123.mp4")
    seen: list[DuplicateVersion] = []
    for version in ("cracked", "leaked"):
        hot = HotSettings(nfo=NfoConfig(version_folders=[VersionFolder(path="/src/a", version=version)]))
        ConfigManager(ColdSettings(data_dir=tmp_path), hot)
        seen.append(file_version(media, ContentType.CENSORED, disk=False).version)
    assert seen == [DuplicateVersion.CRACKED, DuplicateVersion.LEAKED]


@pytest.mark.parametrize(
    "content_type",
    [ContentType.FC2, ContentType.WESTERN, ContentType.CHINESE, ContentType.AMATEUR, ContentType.HENTAI, None],
)
def test_uncensored_mark_is_uncensored_outside_censored(
    content_type: ContentType | None, monkeypatch: pytest.MonkeyPatch
) -> None:
    """本来无码的类型与未绑定的文件标「无码」就是无码: 文件夹定无码、文件名写无码不算冲突."""
    monkeypatch.setattr(version_folders, "_folders", ())
    version_folders.register_version_folders([("/src/un", "uncensored")])
    named = _mf(1, "ABC-1-无码.mp4", mosaic=Mosaic.UNCENSORED)
    named.path = "/src/un/ABC-1-无码.mp4"
    found = file_version(named, content_type, disk=False)
    assert (found.version, found.conflict) == (DuplicateVersion.UNCENSORED, None)
    elsewhere = _mf(2, "ABC-1-无码.mp4", mosaic=Mosaic.UNCENSORED)
    assert file_version(elsewhere, content_type, disk=False).version is DuplicateVersion.UNCENSORED

"""(fork, 2026-12-19) 防回归: 旧 NFO 不是可信来源, 只有白名单里的地方可以碰它.

用户规矩:
- 12-15「旧NFO并不能作为可靠的信息源」(12-16「库里已有的生日算一票 => 旧NFO不能算哦」);
- 12-19「NFO里面的数据不是可信的源，不能用来反查网络数据」「本地的NFO不能否定片长的判断」;
- 12-19「版本标记不按照旧NFO来」: 查重的版本标记只认 Amane 自己写的 NFO (``organize.duplicates.is_amane_nfo``).

旧 NFO 只允许两种用法: (1) 网上完全没有某个字段的值时兜底 (来源记 ``local_nfo``); (2) 导入记录本身 (读文件、存成第一层快照).
其余一律不行: 不比对、不投票、不当线索、不反查、不触发待审.

本测试扫描 ``src/amane`` 里碰旧 NFO 的三类写法, 每类只允许下面登记的文件出现. 新文件 (或旧文件新增这类写法) 报错时:
先确认它真的只是兜底 / 导入记录 / 只读展示 / 排除它; 是的话在对应白名单里登记并写清理由; 不是就改掉, 不要加白名单了事.
白名单里的文件不再出现这类写法时也报错 (登记过期), 保持名单与现状一致.
"""

from __future__ import annotations

import re
from pathlib import Path

import pytest

from amane.crawlers.models import MediaMetadata

SRC = Path(__file__).resolve().parents[1] / "src" / "amane"

RULE = (
    "规矩来源: 用户 12-15「旧NFO并不能作为可靠的信息源」、12-19「NFO里面的数据不是可信的源，不能用来反查网络数据」、"
    "12-19「版本标记不按照旧NFO来」. 旧 NFO 只允许 网上完全没有该字段时兜底 / 导入记录 / 只读展示 / 被排除; "
    "其它用法 (比对、投票、线索、反查、版本标记) 一律不行."
)

# 角色: 兜底 = 网上完全没有值时才取; 导入记录 = 读文件存成 local_nfo 快照; 展示 = 只读接口 / 说明文字;
# 排除 = 只为让它不参与 (过滤、排除集合、不算来源); 收紧 = 只用来少建 / 少采用 (不加值); 备份 = 写 NFO 前备份 / 还原 / 清理, 不读内容判断.

# 一、读磁盘上的旧 NFO 文件 (解析 / 找文件 / .nfo.bak)
DISK_READERS: dict[str, str] = {
    "crawlers/sites/local_nfo.py": "导入记录: 读旧 NFO 的爬虫本身 (find_legacy_nfo / parse_nfo / is_own_output)",
    "handlers/scrape.py": "导入记录: 带文件刮削时读旧 NFO 存成 local_nfo 快照, 供兜底",
    "handlers/sources_backfill.py": "导入记录: 补存量时读旧 NFO 落成快照",
    "organize/duplicates.py": "只读 Amane 自己写的 NFO (is_amane_nfo 把关, .nfo.bak 一律不读): 查重版本标记 / 展示",
    "media/nfo_backup.py": "备份: 覆盖 NFO 前改名 .nfo.bak / 还原, 不读内容判断",
    "media/nfo_marks.py": "备份: 写 NFO 前保留原件",
    "parsing/nfo_files.py": "备份: 文件名判定 (.nfo / .nfo.bak)",
    "organize/legacy_cleanup.py": "备份: 整理后清理旧 NFO 文件 (只删, 不读)",
    "api/models/media.py": "展示: 还原备份请求的说明",
    "config/manager.py": "展示: 设置项说明 (覆盖前备份)",
    "library/outputs_check.py": "展示: 注释里提到 .nfo.bak 的根目录口径",
}

# 二、用 local_nfo 这个来源键 / 常量
KEY_USERS: dict[str, str] = {
    "aggregate/latest_stage_name.py": "排除: 旧 NFO 的名字不算来源、不计数、不当第二来源, 它的内容也不能用来否掉别的来源给的名字",
    "aggregate/barred.py": "排除: 找「被判为另一部片的站供过的图片」时, 旧 NFO 快照不当作还在用的来源",
    "handlers/preferred_content_id.py": "排除: 数认过身份的网上来源时不算旧 NFO",
    "handlers/online_check.py": "被排除: 列能给某一项的站时不含旧 NFO",
    "handlers/source_gap_detail.py": "被排除: 列问过的站时不含旧 NFO",
    "handlers/source_gap_classify.py": "排除: 取自旧 NFO 的简介仍按缺判, 旧 NFO 快照不算网上给过值 (清单 A-16 / A-17, 网上一给就换)",
    "handlers/source_gaps.py": "排除: 旧 NFO 兜底的简介不算「找到了」",
    "db/repos/tag_translations.py": "排除: 给撤回映射用的在线原文里滤掉旧 NFO 快照 (online_raw_tags / source_raw_tags 不含它)",
    "db/repos/source_gaps.py": "兜底: 挑出简介取自旧 NFO 的片, 好让网上来源照常补问 (不读旧 NFO 的值)",
    "db/repos/compilations.py": "排除: 片名来源是旧 NFO 时合集判定不用库里的片名",
    "handlers/legacy_nfo.py": "兜底: 网上没有值时取旧 NFO 的值 (fill_missing)",
    "handlers/scrape.py": "兜底 + 导入记录: 兜底入口与 local_nfo 快照的存取",
    "handlers/sources_backfill.py": "导入记录: 补存量的 local_nfo 快照",
    "aggregate/engine.py": "兜底: 取值链最后才轮到它, 系列 / 片长 / 抓取线索都不取它",
    "db/repos/costars.py": "被排除: 「库里出演 >=2 部」只数网上来源的名单, 旧 NFO 并进来的不算",
    "db/repos/facets.py": "被排除: 「库里出演 >=5 部」(established) 只数网上来源的名单; 演员影片侧佐证跳过旧 NFO 快照",
    "organize/duplicates.py": "被排除: 查重内容比对只用网上资料与 Amane 自己写的 NFO, 旧 NFO 不参与",
    "aggregate/rating.py": "兜底: 评分只有它时才采用, 有别的来源不参与",
    "crawlers/sites/local_nfo.py": "导入记录: 爬虫自己的站名",
    "enums.py": "展示: 站名枚举",
    "lineage/recorder.py": "展示: 来源类别标注 (取自旧 NFO)",
    "lineage/recompute.py": "只读比对: 库里字段来源记着旧 NFO 的, 重算后改成了网上来源就算差异 (不参与任何取值判断)",
    "sources/backfill.py": "展示: 来源时间记录",
    "api/routes/unmask_records.py": "展示: 打码还原记录里把旧 NFO 标成不算来源",
    "api/routes/sources.py": "展示: 补存量接口的说明文字",
    "reviews/rejudge/costar.py": "展示: 重审共演时识别「名单只来自旧 NFO」",
    "handlers/recompute.py": "展示: 离线重算识别「只有旧 NFO、网上没有任何来源」",
    "config/manager.py": "排除: 来源顺序校验, 旧 NFO 放哪里都排最后",
    "aggregate/models.py": "排除: 不走网络的站集合",
    "aggregate/identity.py": "排除: 站与站比对不含旧 NFO",
    "aggregate/identity_corroboration.py": "排除: 多站片长旁证不含旧 NFO",
    "aggregate/label_guard.py": "排除: 「别的来源另有厂牌」不把旧 NFO 算来源",
    "handlers/translation_rejudge.py": "排除: 简介取自旧 NFO 的不拿它当原文对照",
    "sources/answered.py": "排除: 读本机的来源不记「没有」",
    "aggregate/edition_decision.py": "排除: 版次日期证据不含旧 NFO",
    "aggregate/special_edition.py": "排除: 特典版判断不含旧 NFO",
    "aggregate/rescue.py": "排除: 兜底来源参照不含旧 NFO",
    "aggregate/unmask.py": "排除: 打码还原不把旧 NFO 当来源",
    "aggregate/tag_fallback.py": "排除: 标签收敛后为空时换站, 不换到旧 NFO",
    "aggregate/unmask_tags.py": "排除: 打码标签不把旧 NFO 当证据",
    "aggregate/actor_basis.py": "排除: 演员资料依据不含旧 NFO",
    "handlers/actor_known_person.py": "排除: 按名字查人时, 旧 NFO 的生日不用来核对",
    "handlers/actor_kept_birthday.py": "排除: 旧 NFO 写了同一个占位生日不算有站给出",
    "aggregate/actor_dup.py": "排除: 演员合并共演证据不含旧 NFO",
    "aggregate/actor_identity.py": "排除: 演员身份比对不含旧 NFO",
    "handlers/actor_cast_namesake.py": "排除: 单人片署名投票跳过旧 NFO 快照",
    "handlers/actor_borrowed_name.py": "排除: 影片名单与资料页依据都跳过旧 NFO",
    "db/alias_films.py": "排除: 别名改认看的署名、片商与资料页都不含旧 NFO",
    "aggregate/actor_second_evidence.py": "排除: 第二证据不含旧 NFO",
    "aggregate/actor_merge.py": "排除 + 收紧: 投票 / 独立来源不含旧 NFO; 只在旧 NFO 里的名字不新建演员实体",
    "db/facet_names.py": "排除: 分类写法的来源不含旧 NFO",
    "db/repos/facet_dedup_reviews.py": "排除: 分类重名的证据不含旧 NFO",
    "db/repos/facet_helpers.py": "排除: 来源标签里旧 NFO 不算核实",
    "db/repos/identity_reviews.py": "排除: 身份待审不看旧 NFO 快照",
    "db/series_census.py": "排除: 系列统计跳过旧 NFO 快照, 只数网上来源",
    "handlers/series_official_names.py": "排除: 写明系列名来自哪些网站时跳过旧 NFO 快照",
    "handlers/pinned_urls.py": "排除: 钉住地址不适用旧 NFO",
    "performer_flag/library.py": "排除: 演员标记不看旧 NFO",
    "compilation/service.py": "排除: 合集识别只读各站快照, 跳过旧 NFO",
    "release_version/detect.py": "排除: 版本识别不看旧 NFO",
    "reviews/rejudge/identity.py": "排除: 身份重审不看旧 NFO",
    "sources/pages_check.py": "排除: 来源页检查跳过旧 NFO",
    "utils/script_lang.py": "排除: 文字语种判断跳过旧 NFO 来源",
    "handlers/rule_targets.py": "撤下: 只挑出库里取自旧 NFO 的标签 (清单 A-41), 重算时不再保持",
}

# 三、带旧 NFO 导入的任务标志 (legacy_nfo / read_nfo_files): 只是把「要不要读文件」传下去、记下来
FLAG_PLUMBING: dict[str, str] = {
    "api/models/lineage.py": "展示: 来源类别说明",
    "api/models/tasks.py": "导入记录: 刮削任务请求的标志",
    "api/routes/metadata.py": "导入记录: 刮削请求带标志",
    "api/routes/nfo_reviews.py": "展示: 重审接口 (引用 handlers.legacy_nfo 的取值函数, 审核页用)",
    "api/routes/sources.py": "导入记录: 补存量请求的标志",
    "api/routes/tasks.py": "导入记录: 重试沿用排队任务的标志",
    "handlers/image_missing.py": "导入记录: 只重做图片时清掉带旧 NFO 的标志",
    "handlers/site_failures.py": "导入记录: 只重做连不上的站时清掉带旧 NFO 的标志",
    "api/support/provenance_redo.py": "导入记录: 来历重做按阶段带标志",
    "db/repos/facet_dedup_reviews.py": "排除: SQL 里排除 legacy_nfo 来源",
    "db/repos/facet_helpers.py": "排除: 来源标签",
    "db/repos/identity_reviews.py": "展示: 引用判定内容类型",
    "db/repos/sources_backfill.py": "展示: 读来历里的 legacy_nfo 阶段时间",
    "db/repos/tasks.py": "导入记录: 合并排队任务时的标志",
    "handlers/file_witness.py": "排除: 说明文字 (文件证人不看旧 NFO)",
    "handlers/identity.py": "展示: 引用身份判定内容类型",
    "handlers/models.py": "导入记录: 刮削 / 补存量载荷与结果的标志",
    "handlers/review_retry.py": "排除: 重刮不带旧 NFO 标志",
    "handlers/scrape.py": "导入记录: 带文件刮削时是否读旧 NFO",
    "handlers/sources_backfill.py": "导入记录: 补存量是否读磁盘 NFO",
    "handlers/untouched_context.py": "展示: 引用字段列映射",
    "handlers/translation_rejudge.py": "展示: 引用来源常量",
    "lineage/recorder.py": "展示: 来历阶段名",
    "observability/provenance.py": "展示: 来历阶段名",
    "reviews/rejudge/costar.py": "展示: 引用来源常量",
    "scheduler/auto_retranslate.py": "导入记录: 自动重译沿用排队任务的标志",
    "sources/backfill.py": "展示: 来源时间记录",
}

_DISK = re.compile(
    r"\b(find_legacy_nfo|parse_nfo|nfo_backup_path|is_nfo_backup)\b|\.nfo\.bak|crawlers\.sites\.local_nfo import"
)
_KEY = re.compile(
    r"[\"']local_nfo[\"']"
    r"|\b(NFO_SOURCE|LEGACY_NFO_KEY|LEGACY_NFO_SOURCE|NFO_SITE|_NFO_SITE|_NFO_SOURCE|_LOCAL_SITE|LOCAL_NFO)\b"
)
_FLAG = re.compile(r"\blegacy_nfo\b|\bread_nfo_files\b")


def _scan(pattern: re.Pattern[str]) -> set[str]:
    found: set[str] = set()
    for path in SRC.rglob("*.py"):
        for line in path.read_text(encoding="utf-8").splitlines():
            if line.lstrip().startswith("#"):
                continue
            if pattern.search(line):
                found.add(path.relative_to(SRC).as_posix())
                break
    return found


@pytest.mark.parametrize(
    ("label", "pattern", "allowed"),
    [
        ("读旧 NFO 文件 / .nfo.bak", _DISK, DISK_READERS),
        ("用 local_nfo 来源键", _KEY, KEY_USERS),
        ("带旧 NFO 导入的任务标志", _FLAG, FLAG_PLUMBING),
    ],
)
def test_legacy_nfo_only_in_whitelisted_modules(label: str, pattern: re.Pattern[str], allowed: dict[str, str]) -> None:
    found = _scan(pattern)
    extra = sorted(found - allowed.keys())
    assert not extra, f"这些模块新出现了「{label}」, 不在白名单里: {extra}\n{RULE}"
    stale = sorted(allowed.keys() - found)
    assert not stale, f"白名单里这些文件已不再有「{label}」, 请从名单里删掉: {stale}"


def test_no_tag_list_that_mixes_in_legacy_nfo() -> None:
    """经「所有来源的标签原文」间接用旧 NFO (键扫描扫不到): 不许有 ``raw_tags`` 这种含旧 NFO 的字段或读法 (Q571)."""
    bad = sorted(_scan(re.compile(r"(?<![a-z_])raw_tags\b")))
    assert not bad, f"这些模块用了含旧 NFO 的标签原文 (改用 online_raw_tags): {bad}\n{RULE}"


def test_duplicate_version_marks_never_read_backups() -> None:
    """查重只认 Amane 自己写的 NFO: duplicates.py 不再定位 .nfo.bak 备份、不留读旧 NFO 摘要的入口."""
    text = (SRC / "organize" / "duplicates.py").read_text(encoding="utf-8")
    for banned in ("nfo_backup_path(", "locate_beside_video(", "def nfo_summary(", "def _nfo_candidates("):
        assert banned not in text, f"organize/duplicates.py 不应再有 {banned}\n{RULE}"
    assert "is_amane_nfo(nfo)" in text


def test_judgment_modules_never_parse_nfo_files() -> None:
    """判断模块 (聚合 / 身份 / 分类 / 审核) 不直接读 NFO 文件: 读文件只在导入记录的几个入口里."""
    judging = ("aggregate/", "reviews/", "db/", "release_version/", "performer_flag/")
    bad = sorted(f for f in _scan(_DISK) if f.startswith(judging) and f not in DISK_READERS)
    assert not bad, f"判断模块读了 NFO 文件: {bad}\n{RULE}"


# ---------------------------------------------------------------- 判断模块: 函数级 / AST 级

import ast  # noqa: E402

# 判断模块: 站与站身份核对、同号选片、跨站一致性、文件时长初筛; engine.py 只放行下面登记的函数 (选片 / 一致性段不在其中).
JUDGMENT_MODULES = (
    "aggregate/identity*.py",
    "crawlers/same_number*.py",
    "aggregate/same_number_consensus.py",
    "aggregate/same_number_cache.py",
    "aggregate/engine.py",
)
_NFO_NAMES = frozenset(
    {
        "local_nfo",
        "NFO_SOURCE",
        "LEGACY_NFO_KEY",
        "LEGACY_NFO_SOURCE",
        "NFO_SITE",
        "_NFO_SITE",
        "_NFO_SOURCE",
        "_LOCAL_SITE",
        "LOCAL_NFO",
    }
)
# (文件, 函数限定名) -> 理由. ``<module>`` 是模块顶层. 只能是「排除它」或「网上完全没有值时才取」, 不能是比对 / 投票 / 线索.
JUDGMENT_ALLOWED: dict[tuple[str, str], str] = {
    ("aggregate/identity.py", "<module>"): "排除: 常量 LOCAL_NFO, 用来在比对前去掉旧 NFO",
    ("aggregate/identity.py", "build_views"): "排除: 旧 NFO 的快照不生成比对视图",
    ("aggregate/engine.py", "_series_gate_for"): "排除: 系列闸的候选不含旧 NFO",
    ("aggregate/engine.py", "_resolve_scalars"): "排除: 系列不取旧 NFO, 网上没有就留空",
    ("aggregate/engine.py", "_contradicts_hint"): "排除: 旧 NFO 站点的结果不拿线索丢弃 (它不参与判断)",
    ("aggregate/engine.py", "_fetch_one"): "排除: 同号复查只看网上快照 / 旧 NFO 快照不规范化网址",
    ("aggregate/engine.py", "_collect_rescue"): "排除: 兜底来源参照的片长不含旧 NFO",
    ("aggregate/engine.py", "_keep_stored_refs"): "排除: 沿用快照链接时跳过旧 NFO",
    ("aggregate/engine.py", "_rule_cast"): "排除: 出演名单裁定只看网上快照",
    ("aggregate/engine.py", "_web_snapshots"): "排除: 共演保护判断只取网上快照, 旧 NFO 的标签 / 标题 / 演员标记不算",
    ("aggregate/engine.py", "_fill_foreign_only_plot"): "排除: 简介只剩罗马字候选时的兜底不取旧 NFO",
    ("aggregate/engine.py", "_judge_unfetched_stale"): "排除: 旧快照与主群比对时跳过旧 NFO",
    ("aggregate/engine.py", "_other_film_sites"): "排除: 同番号另一部片的来源里不算旧 NFO",
    ("aggregate/engine.py", "_title_candidates"): "排除: 补全片名的候选不含旧 NFO",
    (
        "aggregate/engine.py",
        "_correct_maker_title_typo",
    ): "排除: 核对片商官网片名笔误时跳过旧 NFO, 它不算同意也不算反对票",
    ("aggregate/engine.py", "_first_phase_title"): "排除: 给第二段检索用的片名不取旧 NFO",
    ("aggregate/identity_corroboration.py", "_views"): "排除: 旧 NFO 的快照不生成旁证视图",
    ("aggregate/engine.py", "<module>"): "排除: 常量 (MGS 片长站或旧 NFO 都不当文件片长的反证)",
}


def _references_legacy_nfo(node: ast.AST) -> bool:
    if isinstance(node, ast.Constant):
        return isinstance(node.value, str) and node.value in _NFO_NAMES
    if isinstance(node, ast.Name):
        return node.id in _NFO_NAMES
    if isinstance(node, ast.Attribute):
        return node.attr in _NFO_NAMES
    if isinstance(node, ast.ImportFrom):
        return bool(node.module and "local_nfo" in node.module) or any(
            a.name in _NFO_NAMES or "local_nfo" in a.name for a in node.names
        )
    if isinstance(node, ast.Import):
        return any("local_nfo" in a.name for a in node.names)
    return False


def _nfo_references(path: Path) -> list[tuple[str, int]]:
    """文件里每处碰旧 NFO 的写法 -> (所在函数限定名, 行号); 含 ``from ..crawlers.sites import local_nfo`` 这类导入写法."""
    tree = ast.parse(path.read_text(encoding="utf-8"))
    out: list[tuple[str, int]] = []

    def walk(node: ast.AST, stack: tuple[str, ...]) -> None:
        for child in ast.iter_child_nodes(node):
            inner = (
                (*stack, child.name)
                if isinstance(child, ast.FunctionDef | ast.AsyncFunctionDef | ast.ClassDef)
                else stack
            )
            if _references_legacy_nfo(child) and not (isinstance(child, ast.Constant) and _is_docstring(node, child)):
                out.append((".".join(stack) or "<module>", child.lineno))
            walk(child, inner)

    walk(tree, ())
    return out


def _is_docstring(parent: ast.AST, child: ast.Constant) -> bool:
    body = getattr(parent, "body", None)
    return bool(body) and isinstance(body[0], ast.Expr) and body[0].value is child


def _judgment_files() -> list[Path]:
    files: set[Path] = set()
    for pattern in JUDGMENT_MODULES:
        files.update(SRC.glob(pattern))
    return sorted(files)


def test_judgment_functions_reference_legacy_nfo_only_where_whitelisted() -> None:
    """判断模块里碰旧 NFO (含 ``from ..crawlers.sites import local_nfo`` 这类导入) 的函数必须在白名单里 (函数级); 名单里的登记过期也报错."""
    found: set[tuple[str, str]] = set()
    for path in _judgment_files():
        rel = path.relative_to(SRC).as_posix()
        for qualname, _line in _nfo_references(path):
            found.add(
                (rel, qualname.split(".")[0] if rel == "aggregate/engine.py" and qualname != "<module>" else qualname)
            )
    extra = sorted(found - JUDGMENT_ALLOWED.keys())
    assert not extra, f"判断模块里这些函数新出现了旧 NFO 写法, 不在白名单里: {extra}\n{RULE}"
    stale = sorted(JUDGMENT_ALLOWED.keys() - found)
    assert not stale, f"判断模块白名单里这些函数已不再碰旧 NFO, 请从名单里删掉: {stale}"


def test_no_module_imports_the_legacy_nfo_crawler_module_outside_the_whitelist() -> None:
    """导入写法也算 (正则只认 ``crawlers.sites.local_nfo import``, 认不出 ``from ..crawlers.sites import local_nfo``): 全仓库按 AST 查."""
    importers: set[str] = set()
    for path in SRC.rglob("*.py"):
        tree = ast.parse(path.read_text(encoding="utf-8"))
        if any(isinstance(n, ast.ImportFrom | ast.Import) and _references_legacy_nfo(n) for n in ast.walk(tree)):
            importers.add(path.relative_to(SRC).as_posix())
    allowed = (
        DISK_READERS.keys() | KEY_USERS.keys() | FLAG_PLUMBING.keys() | {"crawlers/sites/__init__.py"}
    )  # 站点注册表
    extra = sorted(importers - allowed)
    assert not extra, f"这些模块导入了旧 NFO 的来源模块 / 常量, 不在白名单里: {extra}\n{RULE}"
    judging = ("aggregate/", "reviews/", "db/", "release_version/", "performer_flag/", "crawlers/same_number")
    leaking = sorted(f for f in importers if f.startswith(judging) and f not in KEY_USERS)
    assert not leaking, f"判断模块导入了旧 NFO 的来源模块: {leaking}\n{RULE}"


# ---------------------------------------------------------------- 行为: 判断函数收到含 local_nfo 的输入, 结果不变


def _nfo_snapshot_meta() -> MediaMetadata:
    return MediaMetadata.model_validate(
        {
            "number": "ABF-083",
            "title": "旧 NFO 的标题",
            "release": "2001-01-01",
            "runtime": 130,
            "actors": ["旧 NFO 的演员"],
            "studio": "旧片商",
            "source_url": "file:///x.nfo",
        }
    )


def test_identity_judgement_ignores_legacy_nfo_input() -> None:
    from amane.aggregate.identity import FileWitness, build_views, duration_screen, judge_sites
    from amane.aggregate.same_number_consensus import judge_consensus
    from amane.crawlers.models import FileDuration
    from tests.aggregate.test_same_number_cross_site import NEW, OLD, _film

    fd = FileDuration(153.3 * 60, 15.0, 10.0)
    witness = FileWitness(file_duration=fd)
    base = [
        ("dmm", _film(2015, 150, *OLD, "dmm")),
        ("javlibrary", _film(2015, 150, *OLD, "javlibrary")),
        ("mgstage", _film(2024, 150, *NEW, "mgstage")),
        ("javbus", _film(2024, 150, *NEW, "javbus")),
        ("javdb", _film(2024, 150, *NEW, "javdb")),
    ]
    with_nfo = [*base, ("local_nfo", _nfo_snapshot_meta())]
    assert build_views(with_nfo) == build_views(base)
    views = build_views(with_nfo)
    assert judge_sites(views, "dmm", witness) == judge_sites(build_views(base), "dmm", witness)
    assert duration_screen(views, witness) == duration_screen(build_views(base), witness)
    assert judge_consensus(views, fd) == judge_consensus(build_views(base), fd)


@pytest.mark.asyncio
async def test_same_number_recheck_ignores_the_legacy_nfo_snapshot() -> None:
    """旧 NFO 的快照 (片长贴合、年份差一年以上) 不能让网上站点的缓存快照被判成「可能是另一部片」而重新请求."""
    from collections import defaultdict

    from amane.aggregate import aggregate
    from amane.crawlers.models import FileDuration, SearchQuery
    from tests.aggregate.test_engine import MockCrawler
    from tests.aggregate.test_same_number_cross_site import OLD, PickingCrawler, _film

    fd = FileDuration(130 * 60, 15.0, 10.0)
    dmm_snapshot = _film(2015, 135, *OLD, "dmm").model_dump()  # 在容差内、但不贴合, 没有「按文件挑过」的记号
    nfo_snapshot = _nfo_snapshot_meta().model_dump()
    for cache, expected in (({"dmm": dmm_snapshot, "local_nfo": nfo_snapshot}, 0), ({"dmm": dmm_snapshot}, 0)):
        crawler = PickingCrawler(_film(2015, 135, *OLD, "dmm"), [])
        await aggregate(
            SearchQuery("ABF-083", file_duration=fd),
            {"dmm": crawler, "local_nfo": MockCrawler(None)},
            defaultdict(lambda: ["dmm"]),
            cache=cache,
        )
        assert len(crawler.fetch_calls) == expected

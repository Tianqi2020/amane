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
    "handlers/legacy_nfo.py": "兜底: 网上没有值时取旧 NFO 的值 (fill_missing)",
    "handlers/scrape.py": "兜底 + 导入记录: 兜底入口与 local_nfo 快照的存取",
    "handlers/sources_backfill.py": "导入记录: 补存量的 local_nfo 快照",
    "aggregate/engine.py": "兜底: 取值链最后才轮到它, 系列 / 片长 / 抓取线索都不取它",
    "db/repos/costars.py": "被排除: 「库里出演 >=2 部」只数网上来源的名单, 旧 NFO 并进来的不算",
    "organize/duplicates.py": "被排除: 查重内容比对只用网上资料与 Amane 自己写的 NFO, 旧 NFO 不参与",
    "aggregate/rating.py": "兜底: 评分只有它时才采用, 有别的来源不参与",
    "crawlers/sites/local_nfo.py": "导入记录: 爬虫自己的站名",
    "enums.py": "展示: 站名枚举",
    "lineage/recorder.py": "展示: 来源类别标注 (取自旧 NFO)",
    "sources/backfill.py": "展示: 来源时间记录",
    "api/routes/unmask_records.py": "展示: 打码还原记录里把旧 NFO 标成不算来源",
    "api/routes/sources.py": "展示: 补存量接口的说明文字",
    "reviews/rejudge/costar.py": "展示: 重审共演时识别「名单只来自旧 NFO」",
    "handlers/recompute.py": "展示: 离线重算识别「只有旧 NFO、网上没有任何来源」",
    "config/manager.py": "排除: 来源顺序校验, 旧 NFO 放哪里都排最后",
    "aggregate/models.py": "排除: 不走网络的站集合",
    "aggregate/identity.py": "排除: 站与站比对不含旧 NFO",
    "aggregate/edition_decision.py": "排除: 版次日期证据不含旧 NFO",
    "aggregate/special_edition.py": "排除: 特典版判断不含旧 NFO",
    "aggregate/rescue.py": "排除: 兜底来源参照不含旧 NFO",
    "aggregate/unmask.py": "排除: 打码还原不把旧 NFO 当来源",
    "aggregate/unmask_tags.py": "排除: 打码标签不把旧 NFO 当证据",
    "aggregate/actor_basis.py": "排除: 演员资料依据不含旧 NFO",
    "aggregate/actor_dup.py": "排除: 演员合并共演证据不含旧 NFO",
    "aggregate/actor_identity.py": "排除: 演员身份比对不含旧 NFO",
    "aggregate/actor_second_evidence.py": "排除: 第二证据不含旧 NFO",
    "aggregate/actor_merge.py": "排除 + 收紧: 投票 / 独立来源不含旧 NFO; 只在旧 NFO 里的名字不新建演员实体",
    "db/facet_names.py": "排除: 分类写法的来源不含旧 NFO",
    "db/repos/facet_dedup_reviews.py": "排除: 分类重名的证据不含旧 NFO",
    "db/repos/facet_helpers.py": "排除: 来源标签里旧 NFO 不算核实",
    "db/repos/identity_reviews.py": "排除: 身份待审不看旧 NFO 快照",
    "handlers/pinned_urls.py": "排除: 钉住地址不适用旧 NFO",
    "performer_flag/library.py": "排除: 演员标记不看旧 NFO",
    "release_version/detect.py": "排除: 版本识别不看旧 NFO",
    "reviews/rejudge/identity.py": "排除: 身份重审不看旧 NFO",
    "sources/pages_check.py": "排除: 来源页检查跳过旧 NFO",
    "utils/script_lang.py": "排除: 文字语种判断跳过旧 NFO 来源",
}

# 三、带旧 NFO 导入的任务标志 (legacy_nfo / read_nfo_files): 只是把「要不要读文件」传下去、记下来
FLAG_PLUMBING: dict[str, str] = {
    "api/models/lineage.py": "展示: 来源类别说明",
    "api/models/tasks.py": "导入记录: 刮削任务请求的标志",
    "api/routes/metadata.py": "导入记录: 刮削请求带标志",
    "api/routes/nfo_reviews.py": "展示: 重审接口 (引用 handlers.legacy_nfo 的取值函数, 审核页用)",
    "api/routes/sources.py": "导入记录: 补存量请求的标志",
    "api/routes/tasks.py": "导入记录: 重试沿用排队任务的标志",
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

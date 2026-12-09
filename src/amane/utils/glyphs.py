"""目标语言字形转换: 日文新字体 → 中文, 再按目标简繁转换.

只用于词级文本 (标签). 句子级翻译走 LLM 翻译器的 zhconv 分支, 不经此处.
"""

from ..enums import Language
from . import zhconv

# 日文新字体里 zhconv 不认的写法 (它们既不是繁体字也不是简体字) → 简体. 只收字形差异, 不收词义转换.
# zhconv 只转换繁体字, 新字体不在其字表内: 不先折叠, 「単体作品」会原样留下.
_SHINJITAI_PAIRS = (
    "亜亚 悪恶 圧压 囲围 為为 隠隐 営营 栄荣 衛卫 円圆 艶艳 塩盐 縁缘 応应 桜樱 穏稳 仮假 価价 禍祸 絵绘 壊坏 懐怀 拡扩 殻壳 覚觉 楽乐 渇渴 巻卷 陥陷 "
    "勧劝 寛宽 関关 歓欢 観观 気气 偽伪 戯戏 郷乡 響响 暁晓 勲勋 薫熏 恵惠 掲揭 渓溪 経经 継继 蛍萤 軽轻 鶏鸡 芸艺 撃击 県县 倹俭 剣剑 険险 検检 権权 "
    "顕显 験验 厳严 広广 効效 鉱矿 済济 砕碎 斎斋 剤剂 雑杂 桟栈 賛赞 糸丝 歯齿 児儿 実实 釈释 従从 渋涩 獣兽 縦纵 粛肃 処处 焼烧 証证 乗乘 浄净 剰剩 "
    "畳叠 縄绳 壌壤 譲让 醸酿 変变 豊丰 帯带 単单 弾弹 遅迟 沢泽 浜滨 歩步 図图 売卖 薬药 総总 続续 臓脏 輪轮 隣邻 猟猎 犠牺 発发 悩恼 択择 払拂 緑绿 "
    "練练 転转 伝传 読读 徳德 騒骚 臨临 両两 戦战 閲阅 鉄铁 録录 駆驱 駐驻 麺面 竜龙 亀龟 労劳 揺摇 摂摄 斉齐 蔵藏 黒黑 窓窗 曽曾 辺边 "
)

_SHINJITAI_TO_SIMPLIFIED: dict[str, str] = {pair[0]: pair[1] for pair in _SHINJITAI_PAIRS.split()}

SHINJITAI_FOLD = str.maketrans(_SHINJITAI_TO_SIMPLIFIED)
"""新字体 → 简体字的逐字替换表, 供 ``str.translate``."""

_ZHCONV_LOCALE: dict[Language, str] = {Language.ZH_CN: "zh-cn", Language.ZH_TW: "zh-tw"}


def is_chinese_target(target: Language) -> bool:
    return target in _ZHCONV_LOCALE


def to_target_glyphs(text: str, target: Language) -> str:
    """文本转成目标语言的字形; 目标不是中文时原样返回.

    中文目标: 先把日文新字体折成简体, 再按目标简繁经 zhconv 转换 (含地区词). 假名、拉丁字母与符号不动.
    已经是目标字形的文本转换后不变, 因此可以直接用 ``to_target_glyphs(x, t) == x`` 判定「已是目标字形」.
    """
    locale = _ZHCONV_LOCALE.get(target)
    if locale is None or not text:
        return text
    return zhconv.convert(text.translate(SHINJITAI_FOLD), locale)

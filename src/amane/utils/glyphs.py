"""目标语言字形转换: 日文新字体 → 中文, 再按目标简繁转换.

只用于词级文本 (标签). 句子级翻译走 LLM 翻译器的 zhconv 分支, 不经此处.
"""

from ..enums import Language
from . import zhconv
from .language import has_kana, is_chinese_target

# 日文新字体里 zhconv 不认的写法 (它们既不是繁体字也不是简体字) → 简体. 只收字形差异, 不收词义转换.
# zhconv 只转换繁体字, 新字体不在其字表内: 不先折叠, 「単体作品」会原样留下.
_SHINJITAI_PAIRS = (
    "亜亚 悪恶 圧压 囲围 為为 隠隐 営营 栄荣 衛卫 円圆 艶艳 塩盐 縁缘 応应 桜樱 穏稳 仮假 価价 禍祸 絵绘 壊坏 懐怀 拡扩 殻壳 覚觉 楽乐 渇渴 巻卷 陥陷 "
    "勧劝 寛宽 関关 歓欢 観观 気气 偽伪 戯戏 郷乡 響响 暁晓 勲勋 薫薰 恵惠 掲揭 渓溪 経经 継继 蛍萤 軽轻 鶏鸡 撃击 県县 倹俭 剣剑 険险 検检 権权 "
    "顕显 験验 厳严 広广 効效 鉱矿 済济 砕碎 斎斋 剤剂 雑杂 桟栈 賛赞 糸丝 歯齿 児儿 実实 釈释 従从 渋涩 獣兽 縦纵 粛肃 処处 焼烧 証证 乗乘 浄净 剰剩 "
    "畳叠 縄绳 壌壤 譲让 醸酿 変变 豊丰 帯带 単单 弾弹 遅迟 沢泽 歩步 図图 売卖 薬药 総总 続续 臓脏 輪轮 隣邻 猟猎 犠牺 発发 悩恼 択择 払拂 緑绿 "
    "練练 転转 伝传 読读 徳德 騒骚 臨临 両两 戦战 閲阅 鉄铁 録录 駆驱 駐驻 麺面 竜龙 亀龟 労劳 揺摇 摂摄 斉齐 蔵藏 黒黑 窓窗 曽曾 辺边 捜搜 "
)

_SHINJITAI_TO_SIMPLIFIED: dict[str, str] = {pair[0]: pair[1] for pair in _SHINJITAI_PAIRS.split()}

SHINJITAI_FOLD = str.maketrans(_SHINJITAI_TO_SIMPLIFIED)
"""新字体 → 简体字的逐字替换表, 供 ``str.translate``."""

_SHINJITAI_TO_TRADITIONAL_PAIRS = (
    "亜亞 悪惡 圧壓 囲圍 隠隱 営營 栄榮 円圓 艶艷 塩鹽 縁緣 応應 桜櫻 穏穩 仮假 価價 絵繪 壊壞 懐懷 拡擴 殻殼 覚覺 楽樂 渇渴 陥陷 勧勸 寛寬 関關 歓歡 観觀 "
    "気氣 戯戲 郷鄉 響響 暁曉 勲勳 薫薰 恵惠 掲揭 渓溪 経經 継繼 蛍螢 軽輕 鶏雞 撃擊 県縣 倹儉 剣劍 険險 検檢 権權 顕顯 験驗 厳嚴 広廣 効效 鉱鑛 済濟 砕碎 "
    "斎齋 剤劑 雑雜 桟棧 賛贊 糸絲 歯齒 児兒 実實 釈釋 従從 渋澀 獣獸 縦縱 粛肅 処處 焼燒 証證 浄淨 畳疊 縄繩 壌壤 譲讓 醸釀 変變 豊豐 帯帶 単單 弾彈 遅遲 "
    "沢澤 図圖 売賣 薬藥 総總 続續 臓臟 隣鄰 猟獵 犠犧 発發 悩惱 択擇 払拂 緑綠 練練 転轉 伝傳 読讀 徳德 騒騷 戦戰 閲閱 鉄鐵 録錄 駆驅 麺麵 竜龍 亀龜 労勞 "
    "揺搖 摂攝 斉齊 蔵藏 黒黑 窓窗 曽曾 辺邊 "
)

# 繁体目标: 下表列出的字直接映射 (同形异义字不能先折简体再转繁, 如 臓 → 脏 → 髒); 简体表里其余的字取简体字的繁体.
_SHINJITAI_TO_TRADITIONAL = str.maketrans(
    {
        **{old: zhconv.convert(simplified, "zh-tw") for old, simplified in _SHINJITAI_TO_SIMPLIFIED.items()},
        **{pair[0]: pair[1] for pair in _SHINJITAI_TO_TRADITIONAL_PAIRS.split()},
    }
)

_ZHCONV_LOCALE: dict[Language, str] = {Language.ZH_CN: "zh-cn", Language.ZH_TW: "zh-tw"}


def to_target_glyphs(text: str, target: Language) -> str:
    """文本转成目标语言的字形; 目标不是中文时原样返回.

    中文目标: 先把日文新字体折成简体, 再按目标简繁经 zhconv 转换 (含地区词). 假名、拉丁字母与符号不动.
    已经是目标字形的文本转换后不变, 因此可以直接用 ``to_target_glyphs(x, t) == x`` 判定「已是目标字形」.
    """
    locale = _ZHCONV_LOCALE.get(target)
    if locale is None or not text:
        return text
    # 繁体目标直接映射到繁体字: 先折成简体再转繁会得到同形异义字 (臓 → 脏 → 髒).
    fold = _SHINJITAI_TO_TRADITIONAL if target == Language.ZH_TW else SHINJITAI_FOLD
    return zhconv.convert(text.translate(fold), locale)


def is_target_glyph(text: str, target: Language) -> bool:
    """文本是否已是目标字形. 目标是中文时, 含假名的写法不算 (它还没译成中文); 其它目标语言一律算."""
    if not is_chinese_target(target):
        return True
    return not has_kana(text) and to_target_glyphs(text, target) == text

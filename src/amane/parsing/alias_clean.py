"""演员别名的格式校验与清洗: 把 wiki / 资料站解析出来的垃圾别名挡在入库之前.

别名会反过来替页面作证 (别名撞上别人的名字就把别人的片挂到这位演员名下), 所以脏别名比多一条空别名严重.
本模块是 ``ActorMetadata`` 的 ``aliases`` 校验器的内核, 新抓的页面与库里存着的旧站点快照 (``Actor.raw``) 重新校验时同样经过它,
因此存量靠「重新跑一次演员刮削 (走缓存, 不联网)」清掉, 不写删库迁移.

``clean_actor_alias`` 的规则, 依次:

1. 末尾脚注号 (``田中華恋*1``, ``*2``) 去掉; 整条只有脚注号 (``*1``) 丢弃.
2. 括号不成对: 末尾多出来的右括号去掉, 没闭合的左括号连后面的内容截掉 (``内藤斐奈（ないとうあやな`` -> ``内藤斐奈``);
   中间多出右括号 (``おばさんレンタル」サービス…``, 标题残片) 整条丢弃.
3. wiki 分区标题 / 角色名标注 (「その他作品」「アダルトサイト」「役名」「イメージ」) 不是名字, 含它们的整条丢弃
   (解析层 ``crawlers/actor/sites/sougouwiki.py::split_title_names`` 已先把括号里的真名取出来, 这里是兜底).
4. 占位值 (空、纯符号、纯数字、``不明`` 等, 见 ``parsing/placeholder.py``) 丢弃.
5. 像作品标题 / 角色备注的 (``ママ友喰い無限ループvol.17じゅん``、``タダマンFile23とわ``、``ラグジュTV1727``、含 ``!!`` 或「歳」的长句、
   过长) 丢弃. 这条是启发式: 宁可漏掉也不误删真名, 因此只认带编号的系列标题与明显的句子.

保留: 单字艺名、``@LISA`` 这类带符号的名字、``神乃るな（かみのるな）`` 这类成对括号的写法 (由 ``split_actor_aliases`` 拆读音)、
``〜2世`` 这类名字里的数字 (数字只在紧挨「vol / file / # / TV / 発禁」之类系列词时才算标题).
"""

import re

from .placeholder import is_placeholder

_FOOTNOTE = re.compile(r"\s*[*＊]\s*[0-9０-９]+\s*$")
_OPENERS = {"(": ")", "（": "）", "[": "]", "［": "］", "【": "】", "「": "」", "『": "』"}
_CLOSERS = {v: k for k, v in _OPENERS.items()}
#: wiki 分区标题与角色名标注: 括号里是别人 (角色) 或另一组名字, 不是这位演员的别名.
SECTION_LABELS: tuple[str, ...] = ("その他作品", "アダルトサイト", "役名", "同音異字", "異体字", "その他")
_SECTION_EXACT = frozenset({"イメージ", "出演作品", "出演作"})
_IMAGE_LABEL = ("イメージ（", "イメージ(")
_TITLE_LIKE = re.compile(
    r"(?:vol\.?|file|no\.|#|発禁|ＴＶ|TV)\s*[0-9０-９]|[0-9０-９]+(?:歳|発目|号|話)|レーベル|[!！?？]{2}|\([0-9０-９]+\)",
    re.IGNORECASE,
)
_MAX_ALIAS_LENGTH = 30
#: 同名区分年份的别名 ``名字(2013)`` / ``名字（2013）``: 年份括号不当成作品标题里的 ``(数字)``.
_YEAR_SUFFIX = re.compile(r"[（(]\s*(?:19|20)\d{2}\s*[）)]\s*$")


def _balance(text: str) -> str:
    """去掉末尾多余的右括号; 没闭合的左括号连后面的内容截掉; 中间多出的右括号返回空串 (整条丢弃)."""
    stack: list[tuple[str, int]] = []
    drop: set[int] = set()
    for i, ch in enumerate(text):
        if ch in _OPENERS:
            stack.append((ch, i))
        elif ch in _CLOSERS:
            if stack and _OPENERS[stack[-1][0]] == ch:
                stack.pop()
            else:
                drop.add(i)
    if stack:
        text = text[: stack[0][1]]
        drop = {i for i in drop if i < len(text)}
    kept = text
    for i in sorted(drop, reverse=True):
        if text[i + 1 :].strip(" ）)］]】」』"):
            return ""
        kept = kept[:i] + kept[i + 1 :]
    return kept.strip()


def has_section_label(value: str) -> bool:
    """名字里带 wiki 分区标题 / 角色名标注."""
    text = value.strip()
    return text in _SECTION_EXACT or text.startswith(_IMAGE_LABEL) or any(label in text for label in SECTION_LABELS)


def clean_actor_alias(value: str) -> str | None:
    """一条别名 → 清洗后的别名; 判为垃圾时 ``None``. 幂等."""
    text = value.strip()
    while (stripped := _FOOTNOTE.sub("", text)) != text:
        text = stripped
    if has_section_label(text):
        return None
    text = _balance(text)
    if not text or is_placeholder(text) or text.isdigit():
        return None
    if len(text) > _MAX_ALIAS_LENGTH or _TITLE_LIKE.search(_YEAR_SUFFIX.sub("", text)):
        return None
    return text

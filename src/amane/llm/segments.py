"""(fork) 长简介分段翻译: 整段译不出 (太长、作品名太多) 时, 按句子分成几段 (每段 3~4 句) 分别译再拼起来."""

from __future__ import annotations

__all__ = ["split_segments", "split_sentences"]

_PER_SEGMENT = 4
_ENDS = "。！？!?…♪"
_OPENERS = "「『（(《【〈“"
_CLOSERS = "」』）)》】〉”"


def _sentences(text: str) -> list[tuple[str, str]]:
    """``(句子, 后面的换行)``; 引号、括号里的句末标点不断句."""
    out: list[tuple[str, str]] = []
    begin = depth = 0
    for i, char in enumerate(text):
        if char in _OPENERS:
            depth += 1
        elif char in _CLOSERS:
            depth = max(0, depth - 1)
        following = text[i + 1 : i + 2]
        ends = char in _ENDS and depth == 0 and (not following or following not in _ENDS)
        ends = ends or (char == "." and depth == 0 and following == " " and text[max(0, i - 2) : i].isalpha())
        if ends or char == "\n":
            piece = text[begin : i + 1].strip()
            begin = i + 1
            depth = 0
            if piece:
                out.append((piece, "\n" if char == "\n" else ""))
            elif out:
                out[-1] = (out[-1][0], out[-1][1] + "\n")
    if text[begin:].strip():
        out.append((text[begin:].strip(), ""))
    return out


def split_sentences(text: str) -> list[tuple[str, str]]:
    """``(句子, 后面的换行)``, 引号、括号里不断句."""
    return _sentences(text)


def split_segments(text: str) -> list[tuple[str, str]]:
    """``(段, 段后的分隔)``; 多于 4 句才分, 否则为空列表. 各段句数匀开 (3~4 句)."""
    sentences = _sentences(text)
    if len(sentences) <= _PER_SEGMENT:
        return []
    count = -(-len(sentences) // _PER_SEGMENT)
    size, extra = divmod(len(sentences), count)
    out: list[tuple[str, str]] = []
    at = 0
    for index in range(count):
        group = sentences[at : at + size + (index < extra)]
        at += len(group)
        body = "".join(sentence + gap for sentence, gap in group[:-1]) + group[-1][0]
        out.append((body, group[-1][1]))
    return out

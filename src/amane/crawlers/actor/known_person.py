"""(fork) 按名字查人的来源 (``wikipedia``、``tmdb``) 用库里已知的生日排除同名的别人.

只有名没有姓的短别名 (``なな``)、罗马字别名 (``Momoka``) 同名的人多, 检索又不分字种 (罗马字能命中汉字名的别人), 只凭名字相同会取到
别人的档案. 演员刮削在请求之前设好 ``known_person`` (``handlers/actor_known_person.py``); 没设时一律放行.
"""

from __future__ import annotations

from contextvars import ContextVar
from dataclasses import dataclass

from ..parsing import is_same_name

FAR_YEARS = 5
"""生日普遍不真实, 名字够具体时只有年份差到这么多才算另一个人 (与身份核对的 ``BIRTHDAY_CONTRADICTION_YEARS`` 同值)."""


@dataclass(frozen=True)
class KnownPerson:
    display_name: str = ""
    birthday: str | None = None
    """完整的 ``YYYY-MM-DD``, 且不是来自维基一系的来源 (那是查人结果自己给的, 不能证明自己); 没有为 ``None``."""
    generic_names: frozenset[str] = frozenset()
    """查找名里同名的人多的那些 (``aggregate/name_strength.py::is_generic_name``)."""

    def _is_generic_alias(self, name: str) -> bool:
        return name in self.generic_names and not is_same_name(name, self.display_name)

    def worth_asking(self, name: str) -> bool:
        """通用别名只有生日能证明是本人: 库里没有可用的生日就不必请求."""
        return self.birthday is not None or not self._is_generic_alias(name)

    def is_far(self, birthday: str | None) -> bool:
        """生日差到不可能是同一人."""
        gap = _years_apart(self.birthday, birthday)
        return gap is not None and gap >= FAR_YEARS

    def may_be(self, name: str, birthday: str | None) -> bool:
        """按 ``name`` 找到的档案, 生日是 ``birthday``, 可不可能是她. 通用别名要生日完全相同; 展示名本身是通用名的要同一年;
        其余的名字只排除差 ``FAR_YEARS`` 年以上的. 任一方没有生日时后两种放行, 交给身份核对."""
        if self._is_generic_alias(name):
            return self.birthday is not None and birthday == self.birthday
        if name in self.generic_names:
            return not _years_apart(self.birthday, birthday)
        return not self.is_far(birthday)


known_person: ContextVar[KnownPerson | None] = ContextVar("actor_known_person", default=None)


def current_person() -> KnownPerson:
    return known_person.get() or KnownPerson()


def _years_apart(left: str | None, right: str | None) -> int | None:
    years = [int(value[:4]) for value in (left, right) if value and value[:4].isdigit() and value[:4] != "0000"]
    return abs(years[0] - years[1]) if len(years) == 2 else None

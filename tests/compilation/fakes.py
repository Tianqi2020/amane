"""avbase 的假页面与假客户端."""

import json
from collections.abc import Sequence


def page(
    *numbers: str,
    children: Sequence[str] = (),
    parents: Sequence[str] = (),
    released: str = "",
    covers: Sequence[str] = (),
) -> str:
    works = [
        {
            "work_id": number,
            "prefix": "",
            "title": "題名",
            "min_date": released,
            "products": [{"image_url": url} for url in covers],
            "relworks": {
                "children": [{"work_id": item} for item in children],
                "parents": [{"work_id": item} for item in parents],
            },
        }
        for number in numbers
    ]
    data = json.dumps({"props": {"pageProps": {"works": works}}}, ensure_ascii=False)
    return f'<script id="__NEXT_DATA__" type="application/json">{data}</script>'


def detail(number: str, *, children: Sequence[str] = (), parents: Sequence[str] = (), dated: str = "") -> str:
    """详情页: 关系写在条目外面并带发售日, 条目里没有."""

    def listed(numbers: Sequence[str]) -> list[dict[str, str]]:
        return [{"work_id": item, "prefix": "", "title": f"{item} の題名", "min_date": dated} for item in numbers]

    work = {"work_id": number, "prefix": "", "title": "題名", "min_date": ""}
    props = {"work": work, "children": listed(children), "parents": listed(parents)}
    data = json.dumps({"props": {"pageProps": props}}, ensure_ascii=False)
    return f'<script id="__NEXT_DATA__" type="application/json">{data}</script>'


class FakeClient:
    def __init__(self, pages: dict[str, str | Exception]) -> None:
        self.web_client = self
        self.exit_router = None
        self.pages = pages
        self.asked: list[str] = []

    async def get_html(self, url: str) -> str:
        term = url.split("?q=", 1)[1]
        self.asked.append(term)
        answer = self.pages.get(term, page())
        if isinstance(answer, Exception):
            raise answer
        return answer

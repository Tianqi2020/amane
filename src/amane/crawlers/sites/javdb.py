import re
from urllib.parse import quote, urljoin

from parsel import Selector

from ...enums import ActorGender, SiteName
from ...net.errors import FailureReason, SourceError
from ..base import Crawler, CrawlerProfile
from ..login_probe import LoginProbe
from ..models import FetchOptions, FilmActor, MediaMetadata, SearchQuery
from ..parsing import extract_all_texts, extract_text, parse_western_number, select_number_index


def _parse_actors(html: Selector) -> list[FilmActor]:
    """演員栏: ``a.actor-female`` 为女优; 同栏无该 class 的 ``a`` 为男优."""
    container = html.xpath('//strong[contains(text(),"演員")]/following-sibling::span[contains(@class,"value")][1]')
    if not container:
        return []
    actors: list[FilmActor] = []
    for node in container[0].xpath("./a"):
        name = (node.xpath("string()").get() or "").strip()
        if not name:
            continue
        classes = (node.root.get("class") or "").split()
        gender = ActorGender.FEMALE if "actor-female" in classes else ActorGender.MALE
        actors.append(FilmActor(name=name, gender=gender))
    return actors


#: 评分文本里的人数: 中文 ``由1074人評價`` 与英文 ``by 1074 users`` 两种界面语言.
_SCORE_COUNT_PATTERN = re.compile(r"(?:由\s*|by\s+)(\d[\d,]*)\s*(?:人|users?)", re.IGNORECASE)

#: 登录面板整页渲染时的表单. 其余页面把同一份表单放进导航的模态框, 两处都带密码框, 只有模态框祖先能区分.
_LOGIN_FORM = (
    '//form[contains(@class, "auth-view")][.//input[@type="password"]][not(ancestor::div[contains(@class, "modal")])]'
)


#: 搜索结果页自带的容器: 演员搜索的 ``#actors``、影片搜索的 ``.movie-list``、空结果的 ``.empty-message``. 结果页即使没有条目
#: (无命中) 也带容器; 登录墙整页换成登录面板, 没有这些容器. 判据只看页面结构, 不看字节数.
_RESULT_CONTAINER = '//*[@id="actors" or contains(@class, "movie-list") or contains(@class, "empty-message")]'


def reject_login_page(html: Selector, *, url: str) -> None:
    """站点要求登录的页面: 无码条目、无码演员档案, 以及按 IP 限次期间的搜索.

    受限时整页渲染登录面板, 状态码与正常页同为 200. 判据取面板自身 (整页渲染的表单), 不取「登入」文案:
    每个页面的导航都带这个词. 搜索结果页 (有结果容器, 有无条目都算) 不是登录墙: 每页的导航模态框里都带登录弹窗,
    无命中页因此长得像登录页, 它应交给调用方得到「未命中」而不是 login_required (2026-12-09 对 1007 份真实页面核对,
    有无结果容器与是否整页登录面板一一对应).
    """
    if html.xpath(_RESULT_CONTAINER):
        return
    if html.xpath(_LOGIN_FORM):
        raise SourceError(
            FailureReason.LOGIN_REQUIRED,
            url=url,
            detail="scraping.site_config.javdb.cookie",
        )


#: 登录探测标记. 依据是公开页面的常见结构 (已登录导航有退出 / 个人页链接, 未登录有登录链接), 未用真实账号验证.
JAVDB_LOGIN_PROBE = LoginProbe(
    path="/", logged_in_markers=("/users/sign_out", "/users/profile"), logged_out_markers=("/login",)
)


class JavDBCrawler(Crawler):
    @classmethod
    def profile(cls) -> CrawlerProfile:
        return CrawlerProfile(name=SiteName.JAVDB, base_url="https://javdb.com", login_probe=JAVDB_LOGIN_PROBE)

    async def _search(self, query: SearchQuery, options: FetchOptions | None = None) -> str | None:
        """结果番号取自条目声明的 ``div.video-title/strong``, 与入参同一部才命中.

        站点的番号恒省略开头的数字段, 由 ``select_number_index`` 的宽松一档承接. 欧美日期号在站内两套
        年份写法并存, 检索词只命中其中一套, 因此未命中时用另一种写法再检索一次.
        """
        number = query.number
        terms = [number]
        western = parse_western_number(number)
        if western is not None and western.alternate != number:
            terms.append(western.alternate)

        for term in terms:
            url = await self._search_term(term, number)
            if url is not None:
                return url
        return None

    async def _search_term(self, term: str, number: str) -> str | None:
        search_url = f"{self.base_url}/search?q={quote(term)}&locale=zh"
        text = await self.client.get_html(search_url, cookies=self.cookies)
        html = Selector(text=text)
        reject_login_page(html, url=search_url)

        candidates = [
            (href, found)
            for item in html.xpath("//a[@class='box']")
            if (href := extract_text(item, "@href"))
            and (found := extract_text(item, "div[@class='video-title']/strong/text()"))
        ]
        index = select_number_index([found for _, found in candidates], number)
        return urljoin(self.base_url, candidates[index][0]) if index is not None else None

    async def _scrape(self, url: str, options: FetchOptions | None = None) -> MediaMetadata | None:
        text = await self.client.get_html(url, cookies=self.cookies)
        html = Selector(text=text)
        reject_login_page(html, url=url)

        number = extract_text(html, '//a[@class="button is-white copy-to-clipboard"]/@data-clipboard-text')
        if not number:
            return None

        title = extract_text(html, 'string(//h2[@class="title is-4"]/strong[@class="current-title"])')

        studio = extract_text(
            html,
            '//strong[contains(text(),"片商:")]/following-sibling::span/a/text()',
            '//strong[contains(text(),"片商:")]/../span/a/text()',
        )
        publisher = extract_text(
            html,
            '//strong[contains(text(),"發行:")]/following-sibling::span/a/text()',
            '//strong[contains(text(),"發行:")]/../span/a/text()',
        )
        runtime_str = extract_text(
            html,
            '//strong[contains(text(),"時長")]/following-sibling::span/text()',
            '//strong[contains(text(),"時長")]/../span/text()',
        )
        runtime = self._parse_runtime(runtime_str)

        release = extract_text(
            html,
            '//strong[contains(text(),"日期:")]/following-sibling::span/text()',
            '//strong[contains(text(),"日期:")]/../span/text()',
        )
        series = extract_text(
            html,
            '//strong[contains(text(),"系列:")]/following-sibling::span/a/text()',
            '//strong[contains(text(),"系列:")]/../span/a/text()',
        )
        directors = extract_all_texts(
            html,
            '//strong[contains(text(),"導演:")]/following-sibling::span/a/text()',
            '//strong[contains(text(),"導演:")]/../span/a/text()',
        )
        tags = extract_all_texts(
            html,
            '//strong[contains(text(),"類別:")]/following-sibling::span/a/text()',
            '//strong[contains(text(),"類別:")]/../span/a/text()',
        )
        tags = [t.strip() for t in tags if t.strip()]

        actors = _parse_actors(html)

        thumb_url = extract_text(html, "//img[@class='video-cover']/@src")

        score_text = extract_text(html, "//span[@class='score-stars']/following-sibling::text()[1]")
        # 站内评分是五分制.
        score = self._parse_score(score_text)
        score_count = self._parse_score_count(score_text)

        extrafanart = extract_all_texts(html, "//div[@class='tile-images preview-images']/a[@class='tile-item']/@href")
        trailer_url = extract_text(html, "//video[@id='preview-video']/source/@src")

        return MediaMetadata(
            number=number,
            title=title,
            actors=actors,
            studio=studio or None,
            publisher=publisher or None,
            release=release or None,
            release_physical=release or None,
            runtime=runtime,
            tags=tags,
            series=series or None,
            directors=directors,
            thumb_urls=[thumb_url] if thumb_url else [],
            score=score,
            score_max=5.0,
            score_count=score_count,
            extrafanart=extrafanart,
            trailer_urls=[trailer_url] if trailer_url else [],
            source_url=url,
            external_id=url,
        )

    @staticmethod
    def _parse_runtime(text: str) -> int | None:
        if not text:
            return None
        match = re.search(r"(\d+)", text)
        return int(match.group(1)) if match else None

    @staticmethod
    def _parse_score_count(text: str) -> int | None:
        """评分人数: 中文界面形如 ``由1074人評價``, 英文界面形如 ``by 1074 users``; 认不出返回 None."""
        match = _SCORE_COUNT_PATTERN.search(text)
        if match is None:
            return None
        count = int(match.group(1).replace(",", ""))
        return count if count > 0 else None

    @staticmethod
    def _parse_score(text: str) -> float | None:
        if not text:
            return None
        match = re.search(r"(\d+\.?\d*)", text)
        return float(match.group(1)) if match else None

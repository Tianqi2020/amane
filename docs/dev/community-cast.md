# FC2 社区记载出演者

(fork) FC2 作品的出演者另有两份网友维护的记载: FC2CMADB (来源 ID `fc2ppvdb`) 作品页的出演者栏、素人系総合 wiki 演员页的 FC2 作品行. 两者都没有依据字段, 只在界面上标「未经核实」显示, **不进影片的出演者、不写 NFO、不参与聚合**. 代码在 `src/amane/community_cast/`, 接口 `api/routes/community_cast.py`, 界面 `web/src/components/community-cast/community-cast.tsx` (影片详情与演员页各一个接入点, 标 `(fork)`).

## 取得

- 只按番号反查片库里已有的 FC2 片, 不整站抓取: 影片详情打开时, 站点设置里有 fc2ppvdb 的 cookie、且没有记录或记录满 30 天 (`service.REFRESH_AFTER`) 才自动查一次 (每部片一次, 失败由用户点刷新); 读接口本身不请求.
- 请求走 `FC2CMADBCrawler.community_actresses`: 与刮削同一道闸 (`guard_site_access`: 账号停用 / 熔断 / 请求预算) 与该站限速; 首屏 `props.auth.user` 不是对象就判登录过期 (`CastState.LOGIN_EXPIRED`), 不发部分重载 (站点只对会员显示这一栏).
- 登录用站点设置里的登录窗口 (`net/login_window.py`), 声明在 `crawlers/sites/fc2cmadb.py::LOGIN_FORM` / `LOGIN_PROBE`. 探测不声明未登录标记, 所以登录过期不会让刮削熔断停掉这个站 (作品页游客可读); 过期只在本功能里提示重新登录.
- wiki 那份不请求: 读演员 `raw` 里 sougouwiki 快照的 `film_numbers` (经 `current_sources`), FC2 行由演员来源解析 (见 [crawlers.md](crawlers.md)).
- 演员页的站内演员 = 本库记录里写法对上这位演员的出演者 (`service.linked_actresses`); 一位也没有时, 由用户点一下才用 wiki 作品里还没查过的几部反查 (`service.discover_numbers`, 对上就停). 站内演员的作品列表 (`FC2CMADBCrawler.actress_works`, 演员页 `?page=N` 的延迟 prop `articles`, 每页 30 部、2 个请求) 只在从没取过时自动取第一页, 其后由用户一页一页点.

## 存储

`community-cast.db` (`community_cast/store.py`, 第一层, 自管表): 每部作品每个来源一行当前记录 (状态、来源网址、首次取到当前内容与最近取得的时间、站内出演者原样); 内容变了旧行整行进 `film_cast_history`. 只有站点给出的结论入库 (`STORED_STATES`: 取到 / 站内没有 / 没有出演者栏), 没登录与登录过期不覆盖已有记录. 站内演员的作品逐部一行 (`actress_work`, 键是站内演员与 FC2 商品号), 字段变了旧行进 `actress_work_history`; 页数、总数与取过的页记在 `actress_works`. 列表只增不删: 站方解除的关联不会从这里消失.

## 艺名对照

读取时现算, 不落库: 站内主名与别名逐个与演员库的展示名或别名精确相等 (`repo.actor_entities_with_ambiguity`), 对上一位非男演员的写法才算艺名并链到这位演员, 同名多人不链; 对不上的多半是卖家起的噱头名, 原样显示并链回站内演员页. 演员页找站内演员用同一口径从本库记录反查. 演员页里片库没有的作品点编号是否打开 FC2 商品页, 由只给前端读的设置 `community_cast.open_fc2_page` 决定.

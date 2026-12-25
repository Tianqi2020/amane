"""简介里的商品说明 (``utils/plot_notices``): 该去的整句去掉, 正文里碰巧出现同一个词的不动."""

import pytest

from amane.utils.plot_notices import strip_plot_notices
from amane.utils.text import strip_promo_boilerplate

BODY = "主人公が部屋を訪れる。"
ZH_BODY = "主人公来到房间。"


@pytest.mark.parametrize(
    ("value", "expected"),
    [
        # 购买通知: 整段只有它时清空 (ABP-466 的 prestige 页), 于是换下一个来源的简介
        ("【通販限定商品！未公開映像収録DVDの特典付き商品です。本数限定となりますのでお早めにお求め下さい！！】", None),
        ("【网购限定商品！附赠7张生写照片的特典商品。数量有限，敬请尽快购买！！】", None),
        (f"{ZH_BODY}【仅限网购！附赠未公开影像DVD，数量有限，欲购从速！！】", ZH_BODY),
        (f"{ZH_BODY}【这是仅在网购限定的DVD附赠未公开影像的特典商品。数量有限，敬请尽早购买！！】", ZH_BODY),
        (f"{ZH_BODY}【网购限定商品！附赠收录未公开影像的DVD特典。数量有限，敬请趁早购买！！】", ZH_BODY),
        # 特典标注
        (f"【MGSだけのおまけ映像付き+20分】 {BODY}", BODY),
        (f"【MGSだけのおまけ映像付き(＋20分)】 {BODY}", BODY),
        (f"【MGSだけの特典映像付】 +40分 {BODY}", BODY),
        (f"【限定特典映像30分付き】\n{BODY}", BODY),
        (f"【附赠MGS独家影像(+20分钟)】 {ZH_BODY}", ZH_BODY),
        (f"【附赠MGS专属特典影像】+40分钟 {ZH_BODY}", ZH_BODY),
        (f"{BODY}\n【特典映像は収録されておりません。】", BODY),
        (f"{ZH_BODY}\n【本产品不含特典影像。】", ZH_BODY),
        # 重制版标注
        (f"【名作復刻 SOD AIリマスター】{BODY}", BODY),
        (f"【AIリマスター】{BODY} この作品は、NHDTA-374のAIリマスター版です。", BODY),
        (f"【名作复刻 SOD AI重制版】{ZH_BODY}", ZH_BODY),
        (f"【AI重制版】{ZH_BODY} 本作品是NHDTA-374的AI重制版。", ZH_BODY),
        (
            f"あの人気作が、AIデジタルリマスターでよみがえる！！最新の超解像技術を駆使した、高画質映像を楽しもう。\n{BODY}",
            BODY,
        ),
        (f"那部人气作品,通过AI数字重制版重获新生!利用最新的超分辨率技术,享受高清视频吧。\n{ZH_BODY}", ZH_BODY),
        (
            f"这部热门作品现已推出 4K 尺寸，并采用 AI 数字重制！ ！使用最新的超分辨率技术欣赏高品质视频。{ZH_BODY}",
            ZH_BODY,
        ),
        # 与另一件商品的内容关系
        (f"※この作品はSVVRT-052【題名！外したら終わり！！】の内容を一部カットした商品です {BODY}", BODY),
        (f"※本作品是将SVVRT-052【片名！失败就结束！！】的部分内容剪辑后制成的商品。{ZH_BODY}", ZH_BODY),
        (f"{BODY}※この作品は2022年11月頃発売予定の1nhdtb000720「題名8」の一部と同じ内容です。", BODY),
        (f"{ZH_BODY}※本作品与2022年11月左右发售的1nhdtb000720「片名8」部分内容相同。", ZH_BODY),
        (f"{BODY}※この作品は「題名」（品番:24vdd017）を高画質化したもので、本編は同じ内容となります。", BODY),
        (f"{ZH_BODY}※本作品是将「片名」(产品编号:24vdd017)高清化的版本,内容与原版相同。", ZH_BODY),
        (
            f"{BODY}複数人収録のリリース済み作品と内容が重複しておりますので既にご購入済みの方はご注意ください。",
            BODY,
        ),
        (f"{ZH_BODY}由于内容与已收录多人作品存在重复，已购买的顾客请注意。", ZH_BODY),
        # 前作链接、账号、耳机、虚构声明
        (f"{BODY}この話の前作はこちら→www.example.com/digital/=/cid=abc00665/★", BODY),
        (f"{BODY}この話の前作はこちら→★\n★", BODY),
        (f"{ZH_BODY}本作的前作请看这里→★https://www.example.com/works/abc568/★", ZH_BODY),
        (f"{ZH_BODY}本作的前作在这里→★\n★", ZH_BODY),
        (f"【@some_account】{ZH_BODY}", ZH_BODY),
        (f"{BODY}※この作品はヘッドホンまたはイヤホンの着用を推奨しております。", BODY),
        (f"{ZH_BODY}※本作品推荐使用头戴式耳机或入耳式耳机。", ZH_BODY),
        (
            f"{BODY}※当作品はフィクションです。実際にこのような行為に及んだ場合、法律により罰せられます。絶対に真似はしないでください。",
            BODY,
        ),
        (
            f"{ZH_BODY}※本作品为虚构故事。如果实际进行此类行为,将受到法律制裁。请绝对不要模仿。",
            ZH_BODY,
        ),
    ],
)
def test_strips_product_notices(value: str, expected: str | None) -> None:
    out = strip_promo_boilerplate(value)
    assert out == expected
    assert strip_promo_boilerplate(out) == out  # 幂等


@pytest.mark.parametrize(
    "value",
    [
        # 说明这部片由哪部片改编而来: 换哪个版次都成立
        "※この作品は「題名」（品番:24vdd00126）を再編集したものです。",
        "※本作品是由「片名」（产品编号：24vdd00126）重新编辑而成。",
        # 正文里碰巧有同样的词
        "一部始終を4K機材で収録。",
        "【圧倒的4K映像でヌク！】主人公が部屋を訪れる。",
        "ラストには引退作の特典映像付き！",
        "这次还附赠了过去作品的总集篇，以豪华的2片装形式呈现。",
        "トップオタクを秘密の特典会へご招待！",
        "如果高潮了，每次将赠送1万日元作为宣传合作费。",
        "@LISAがAV界に降臨したのです！",
        "【贈る最狂のドキュメント風フィクション】主人公が部屋を訪れる。",
        "复刻元祖恶心NTR剧！",
        "必ずヘッドホンかイヤホンをつけてお楽しみください！",
        "※全コーナー、本人の希望で始まります。",
        "店里的商品数量有限，她只好等到明天。",
    ],
)
def test_keeps_story_text(value: str) -> None:
    assert strip_plot_notices(value) == value

"""(fork) 名称中文版: 演员 / 系列 / 片商 / 厂牌 / 片名多一个中文版, 只用于界面显示与写 NFO.

- 原名是查找键: 刮削、查重、映射、系列补全、演员资料等一切按名字查找或比对的地方都用原名, 这里的值不回写原名.
- 取值顺序 手动 > 公认 (``rules.agree``) > 字形转换 (``rules.rule_value``) > 机翻; 生成见 ``handlers/name_localize.py``.
- 当前值在主库 ``localized_names``, 每次变化在 ``lineage.db`` 的 ``localized_name_records`` 追加留痕 (``records``).
- 写出: ``nfo.localize_for_nfo`` 按设置换成中文版; 界面显示由前端按设置取值.

本包的 ``__init__`` 不导入子模块 (``db/repos`` 会导入 ``rules``).
"""

"""JavLibrary 状态同步 (fork): 把片库里的片标成账号上的「已拥有」「看过了」, 并读取「我想要」清单.

分层 (自上而下依赖): ``parse`` 页面解析 → ``plan`` 动作计算 (纯函数) → ``gateway`` 站点读写 (真实现 + 协议)
→ ``executor`` 逐部执行 (间隔、预算、取消、账本) → ``handlers.javlibrary_sync`` 任务入口. 定时入口见 ``auto``.
"""

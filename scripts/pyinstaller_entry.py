import multiprocessing
import sys

if __name__ == "__main__":
    multiprocessing.freeze_support()  # (fork) 离线重算的子进程在打包版里由同一个 exe 启动, 要先认出自己
    # (fork) 翻译服务的日志转写进程在打包版里也由同一个 exe 启动 (没有单独的解释器); 只载入转写用的模块 (在顶层包里, 不带起 amane.llm)
    from amane.log_relay import run_if_requested

    if not run_if_requested(sys.argv[1:]):
        from amane.server import main

        main()

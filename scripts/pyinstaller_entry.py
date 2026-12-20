import multiprocessing

from amane.server import main

if __name__ == "__main__":
    multiprocessing.freeze_support()  # (fork) 离线重算的子进程在打包版里由同一个 exe 启动, 要先认出自己
    main()

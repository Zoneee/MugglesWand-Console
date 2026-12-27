"""Launch the bundled PlatformIO with network access disabled."""
import sys


def block_network(event, args):
    if event in {"socket.connect", "socket.getaddrinfo", "socket.gethostbyname",
                 "socket.gethostbyaddr", "socket.sendto"}:
        raise RuntimeError("离线固件编译需要的 PlatformIO 组件缺失或缓存不兼容；请重新解压完整 ZIP。")


if __name__ == "__main__":
    sys.addaudithook(block_network)
    from platformio.__main__ import main
    main()

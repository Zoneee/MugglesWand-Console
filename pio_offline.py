"""Launch the bundled PlatformIO with network access disabled."""
import os
import sys


def block_network(event, args):
    if event in {"socket.connect", "socket.getaddrinfo", "socket.gethostbyname",
                 "socket.gethostbyaddr", "socket.sendto"}:
        raise RuntimeError("离线固件编译需要的 PlatformIO 组件缺失或缓存不兼容；请重新解压完整 ZIP。")


if __name__ == "__main__":
    # Core 6.1.18 interprets zero as checking after every command once state exists.
    os.environ["PLATFORMIO_SETTING_CHECK_PLATFORMIO_INTERVAL"] = "365"
    os.environ["PLATFORMIO_SETTING_ENABLE_TELEMETRY"] = "false"
    sys.addaudithook(block_network)
    from platformio.__main__ import main
    raise SystemExit(main())

# Console 开发说明

源代码入口为 `python3 main.py`。完整源码模式沿用 MugglesWand 主工程的目录布局。开发 Tk 界面使用 Python 3.12、Tkinter、Pillow 和 websockets。TensorFlow 在独立的训练环境和子进程中使用。Windows 发布使用 Python 3.12.10 和锁定的构建依赖。

| 位置 | 职责 |
| --- | --- |
| `main.py` | Windows 启动和源码脚本入口，支持既有 Python 导入 |
| `console/app/` | 窗口启动、设备会话代次、后台线程和 Tk 结果队列 |
| `console/ui/pages/` | 当前七页控制中心及兼容采集界面 |
| `console/ui/components/`、`console/ui/dialogs/`、`console/ui/themes/` | 共用控件、确认与选择窗口、样式 |
| `console/storage/` | 源码和 ZIP 的路径解析、锁、原子文件写入 |
| `console/device/`、`console/bindings/` | 跨平台发现、分通道能力、身份与启动周期、设备配置和绑定 |
| `console/diagnostics/`、`console/platform/` | 网络与运行日志、有界会话历史和平台网络接口 |
| `console/capture/`、`console/training/`、`console/inference/` | 采集准备、样本快照、训练组件与 CPU 子进程、电脑试练 |
| `console/firmware/`、`console/models/` | 镜像目标及摘要核对、模型安装记录与独立读回 |
| `tests/unit/`、`tests/integration/`、`tests/gui/`、`tests/fixtures/` | 单元、集成、Tk 操作和测试夹具 |
| `release/` | 离线手册生成、Windows 双包构建与验收、合并后的正式发布 |

UI 通过应用层启动工作线程。网络、训练及推理的耗时工作在后台执行，主线程从队列接收结果并操作 Tk。设备地址变动后推进会话代次，旧读回不能覆盖当前状态。用户数据的目录和文件名称沿用已发布格式。

## 测试与依赖检查

```bash
python3 -m pip install pillow==11.3.0 websockets==15.0.1 ruff==0.15.4 numpy==2.0.2
python3 release/check_imports.py
ruff check .
xvfb-run -a python3 release/check_console.py
python3 release/check_console.py --collect
xvfb-run -a python3 release/check_console.py --with-companion
```

`check_console.py` 运行独立 Console 测试并列出需要配套源码的范围。基线 `6888554c78edb984dd39a4b87c3353a416acd204` 的完整测试收集 422 个，独立入口收集 358 个。完整测试按上级目录读取配套固件、C++ 主机测试所需的 ArduinoJson 缓存，以及主工程训练脚本。没有桌面时用虚拟显示运行 GUI 测试。收集命令保留原测试 ID，可用 `--collect --with-companion` 与基线逐项比较。测试用临时样本和模拟设备。

## 离线手册与双包

```bash
python3 release/build_manual.py
python3 release/build_windows.py --check-inputs
```

手册单一源文件为 `docs/user-guide.md`。生成器使用 Markdown 标题、段落、列表、粗体、行内代码、链接以及本地 PNG 截图。生成的 HTML 在浏览器中打开，截图保存在 `docs/user-guide-assets/`。构建指纹包含程序、手册生成脚本、Markdown 和手册引用的图片。

Windows x64 工作流按锁定的输入和校验值构建双包。小 Console ZIP 带独立启动器、手册、脚本与资源。训练 ZIP 独立交付并由 Console 按绑定版本下载和复用。Windows 验收在隔离用户目录运行解压后的候选，覆盖 GUI、缺库引导、下载失败和恢复、离线 CPU 训练、实际模型推理、模型安装协议回环及浏览器离线打开手册。正式发布需要已合并到 `main` 的 PR 和同一提交的验收回执。

[Windows 依赖记录](../release/windows-dependencies.md)

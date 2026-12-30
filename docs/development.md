# Console 开发说明

源代码入口为 `python3 main.py`。完整源码模式沿用 MugglesWand 主工程的目录布局。开发 Tk 界面使用 Python 3.12、Tkinter、Pillow 和 websockets。TensorFlow 在独立的训练环境和子进程中使用。Windows 发布使用 Python 3.12.10 和锁定的构建依赖。

| 位置 | 职责 |
| --- | --- |
| `main.py` | 唯一根级 Python 启动脚本 |
| `console/app/` | 窗口启动、设备会话代次、后台线程和 Tk 结果队列 |
| `console/ui/pages/` | 七页控制中心与训练、素材、设备操作页面逻辑 |
| `console/ui/components/`、`console/ui/dialogs/`、`console/ui/themes/` | 共用控件、确认与选择窗口、样式 |
| `console/storage/` | 路径、旧样本与历史轨迹读取、现行样本事务、整轮备份、锁与原子写入 |
| `console/device/`、`console/bindings/` | 跨平台发现、分通道能力、身份与启动周期、设备配置和绑定 |
| `console/diagnostics/`、`console/platform/` | 网络与运行日志、有界会话历史和平台网络接口 |
| `console/capture/`、`console/training/`、`console/inference/` | 采集准备、样本快照、训练组件与 CPU 子进程、电脑试练 |
| `console/firmware/`、`console/models/` | 镜像目标及摘要核对、模型安装记录与独立读回 |
| `tests/unit/`、`tests/integration/`、`tests/gui/`、`tests/fixtures/` | 单元、集成、Tk 操作和测试夹具 |
| `release/` | 离线手册生成、Windows 双包构建与验收、合并后的正式发布 |

UI 通过应用层启动工作线程。网络、训练及推理的耗时工作在后台执行，主线程从队列接收结果并操作 Tk。切换模式、地址或已核实的设备身份会结束旧会话。同一 IP 换杖也会推进会话代次。旧回调只属于发起任务时的会话。

顶部设备区可切换实体或模拟魔杖。设备调用经 `console/device/access.py` 的 `DeviceAccess` 进入当前后端。扩展场景可给 `GestureApp(simulation_factory=...)` 注入返回 `SimulationDeviceAccess` 子类的无参工厂，从 `app.device_mode` 读取 `real` 或 `simulation`。HTTP 继续使用 `DeviceClient` 的校验与结果格式。发现、通道检查、终端、运动流、采集、试练及固件安装分别提供对应入口。默认场景在内存中提供发现、设备状态和偏好读写。其余设备操作返回未提供错误。模拟模式的 `app.storage`、样本目录、绑定、素材与安装记录位于同一临时目录，在当前应用进程内可重复使用。实体数据沿用已发布路径。

连接和只读任务的迟到结果按会话代次丢弃。切换会取消运动和终端，并丢弃等待的终端命令。真实设备一旦开始关键写入，需等当前写入及回复处理结束才能切换。模型安装锁定到重启读回结束。固件可以在写入前停止，写入结果不明时保留原记录供回读。

## 测试与依赖检查

```bash
python3 -m pip install pillow==11.3.0 websockets==15.0.1 ruff==0.15.4 numpy==2.0.2
python3 release/check_imports.py
ruff check .
xvfb-run -a python3 release/check_console.py
python3 release/check_console.py --collect
xvfb-run -a python3 release/check_console.py --with-companion
```

打包前先运行独立套件。所选矩阵中，测试模块无法加载或选中用例 ID 重复都会使命令失败。独立矩阵在加载前排除整模块级配套用例，并在加载后排除其余按类或方法声明的配套用例。`--with-companion` 还需要主工程的训练脚本、配套固件源码和 C++ 主机检查使用的 ArduinoJson 缓存。基线 `9fb67ad1ab7f56f16c8883150df6eb3fc81e2be0` 独立收集 407 项，全量收集 471 项。清理后比较用例覆盖范围可用 `--collect`，并区分现行会话、旧格式存量行为和已删除的入口。测试使用临时样本及回环或内存模拟设备。

## 配套主工程和进程入口

主工程的 `3.Software/2.TensorFlow/train.py` 以实际的兄弟目录 `3.Software/4.GestureTrainer` 为包导入根。旧 V2 输入校验来自 `console.storage.legacy_dataset.validate_dataset`，共享配方来自 `console.training.training_recipe`，模型包摘要来自 `console.models.model_package.compute_bundle_hash`。主工程内训练脚本可从任意当前目录运行。用户数据目录和已发布格式沿用各自现有的版本标识。

从 Console 根运行 `python3 tools/setup_env.py` 准备主工程源码训练环境。维护通用点阵时，从本目录运行 `python3 -m console.bindings.pov_library --generate-builtins`。这条命令生成 Console 素材库，固件编译使用隔离的源码副本。Windows 嵌入式运行时以包内固定模块启动训练 `console.training.train_offline` 和推理 `console.inference.worker`，由父进程传入绝对包根和参数。同一套进程准备逻辑处理 CPU、UTF-8 和嵌入式路径隔离。


## 离线手册与双包

```bash
python3 release/build_manual.py
python3 release/build_windows.py --check-inputs
```

手册单一源文件为 `docs/user-guide.md`。生成器使用 Markdown 标题、段落、列表、粗体、行内代码、链接以及本地 PNG 截图。生成的 HTML 在浏览器中打开，截图保存在 `docs/user-guide-assets/`。构建指纹包含程序、手册生成脚本、Markdown 和手册引用的图片。

Windows x64 工作流按锁定的输入和校验值构建双包。小 Console ZIP 带独立启动器、冻结 GUI、手册和独立子进程所需的 Python 模块。五份公开素材统一放在 `project/3.Software/4.GestureTrainer/assets`，冻结 GUI 从同一位置读取。训练 ZIP 独立交付并由 Console 按绑定版本下载和复用。Windows 验收在隔离用户目录运行解压后的候选，覆盖 GUI、缺库引导、下载失败和恢复、离线 CPU 训练、冻结 GUI 试练和光绘渲染、模型安装协议回环及浏览器离线打开手册。正式发布需要已合并到 `main` 的 PR 和同一提交的验收回执。

[Windows 依赖记录](../release/windows-dependencies.md)

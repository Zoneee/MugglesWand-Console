# Windows 双包构建与依赖

Windows x64 使用同一提交构建两份 ZIP。Console ZIP 包含根目录原生启动器、`program/` 内的 PyInstaller GUI，以及 `project/3.Software/4.GestureTrainer/` 内的离线手册、五份公开素材和子进程所需源码。冻结程序与源码准备使用同一套素材。训练 ZIP 包含 Python 3.12.10 嵌入式解释器、固定散列的 CPU wheels 和许可证明。Console 首次训练会下载并验证对应组件，已准备的组件可离线使用。配套基础固件由设备提供方单独提供 `.bin`。 [打包器](build_windows.py) [公开输入锁](windows-inputs.json)

## 构建和验证

- GUI 构建依赖见 `windows-gui-requirements.in` 和逐轮包散列锁。解析 PE 普通与延迟导入需要 `pefile`，配方和锁均固定为 2023.2.7。训练轮包以 `windows-requirements.txt` 为准。打包器保留 Python、字体、默认数据和全部 wheel 的许可材料与来源。 [GUI 锁](windows-gui-requirements.txt) [训练锁](windows-requirements.txt)
- 两份 ZIP 使用系统 Visual C++ x64 运行库。启动器在启动 GUI 前核对 System32 中实际所需的 DLL 和导出，缺少或不兼容时可打开微软官方安装包。打包器处理已锁定 wheels 中的 CRT 私有导入并记录原生依赖核对结果。 [原生组件检查](windows_native.py) [微软官方安装包](https://aka.ms/vc14/vc_redist.x64.exe)
- Windows runner 在干净的隔离用户目录和中文、空格解包路径执行软件验收。覆盖启动器与缺库引导、组件下载中断与恢复、重启与离线复用、CPU 训练、冻结 GUI 从「开始电脑试练」触发独立推理、冻结 GUI 渲染随包光绘与杖身线稿、模型安装 v1 回环和离线手册。发布验证核对同一提交、打包输入指纹、两份 ZIP 的实际大小与 SHA-256，以及软件验收回执。合并到 `main` 的正式触发沿用工作流中的合并 PR 检查。 [解包验收](test_windows_zip.ps1) [发布校验](publish_windows.py) [工作流](../.github/workflows/windows-offline.yml)

Console 的语义版本由 [`console/build_info.py`](../console/build_info.py) 定义。构建日期取自所检出提交的 UTC 提交日期，同一提交跨日重跑保持标识。新发行的 ZIP 文件名、Release 标签和两个 Console EXE 的文本版本使用短版本。解压后运行的窗口标题与默认「关于」显示产品名和短版本。验收独立核对日志、BUNDLE 和回执中的完整构建标识，以及两个 EXE 的数字版本和预发行标记。固件版本、模型包摘要、历史训练组件绑定和 Python 运行时各有独立字段。

已发布的同一标签仅接受匹配原验收摘要的 ZIP。重跑产物字节不一致时会停止发布并保留原有附件。跨提交候选拥有各自的标签和 ZIP 文件名。旧版 Console 仍按原标签和文件名获取相同提交的组件。

Windows 干净构建后比较 Console ZIP、解压目录、训练 ZIP、嵌入式 Python 与训练依赖的字节数和 SHA-256，并核对素材只出现一份。Linux 可检查暂存源码、文档生成、锁输入及成员允许列表。Windows 的真实进程、原生运行库和体积数据由 Windows 验收给出。模型安装 v1 回环证据适用于软件协议。

## 历史取证

以下记录属于早期应用本地 CRT 和旧 PlatformIO 离线组件调查。固定 Git 链接保留版本、签名与散列证据。当前双包采用系统 CRT 与单独交付的基础固件。

- 早期 CRT DLL 来源、签名和技术验证。 [官方 x64 包探针](https://github.com/Zoneee/MugglesWand-Console/blob/9fb67ad1ab7f56f16c8883150df6eb3fc81e2be0/release/windows-msvc-probe.json) [Community REDIST 探针](https://github.com/Zoneee/MugglesWand-Console/blob/9fb67ad1ab7f56f16c8883150df6eb3fc81e2be0/release/windows-community-redist-probe.json) [旧 Windows 作业](https://github.com/Zoneee/MugglesWand-Console/actions/runs/52100251015/job/161099258734)
- 搬移后的 PlatformIO 离线构建和配套固件草稿，含归档散列、分区容量及最终镜像检查。 [旧依赖说明](https://github.com/Zoneee/MugglesWand-Console/blob/9fb67ad1ab7f56f16c8883150df6eb3fc81e2be0/release/windows-dependencies.md) [固件镜像证据](https://github.com/Zoneee/MugglesWand-Console/blob/9fb67ad1ab7f56f16c8883150df6eb3fc81e2be0/release/evidence/windows-firmware-draft-d5f66e9.json) [Windows 断网作业](https://github.com/Zoneee/MugglesWand-Console/actions/runs/52106272903/job/161118665303)

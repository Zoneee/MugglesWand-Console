# Windows 离线包依赖验证

当前 Windows 双 ZIP 分别提供 Console 及其运行文件、首次训练下载的 CPU 组件。基础固件由提供方另以本地 `.bin` 交付，训练后使用模型安装 v1。下文的 PlatformIO 和旧合包记录是历史对照与固件侧证据，程序 ZIP 只从自己的输入锁构建。

## 当前双 ZIP 与系统 Visual C++ 运行库

Console ZIP 将启动器放在根目录，GUI 和界面运行文件位于 `program/`。单独的训练 ZIP 保留锁定的 3.12.10 嵌入式 Python 和 CPU wheels。两个 ZIP 都使用系统安装的 x64 Visual C++ 运行库。Win32 启动器仅导入 Windows 自带的 DLL，启动 GUI 之前从 System32 查找打包原生组件实际需要的运行库和导出。缺失或不兼容时，用户可以选择在浏览器打开微软官方安装包，再手动确认安装。 [微软支持说明](https://learn.microsoft.com/en-us/cpp/windows/latest-supported-vc-redist) [x64 官方下载](https://aka.ms/vc14/vc_redist.x64.exe)

打包器检查所有原生组件的普通和延迟导入，并移除 PyInstaller、CPython 和 wheels 携带的 Visual C++ DLL。NumPy、ml_dtypes 和 optree 的四个原生扩展原本导入带哈希的 `msvcp140` 私有名称。打包器将这些 PE 导入改为对应的 `msvcp140.dll`，并在训练包的许可来源清单记录移除的文件和改写位置。Windows runner 验证 GUI 和实际训练进程使用的运行库路径，并用专门的模拟缺失构建验收启动引导。runner 的系统运行库属于预装环境。 [打包实现](windows_native.py)

## 历史 Visual C++ 应用本地部署取证

**以个人维护者身份开发和发布自己的 Console 版本时，采用正式版 Visual Studio Community 2026，并在本人可支配的 Windows x64 设备上选「使用 C++ 的桌面开发」。** Community 第 2 节涵盖个人开发自己的免费或收费应用，也允许组织开发和测试按 OSI 认可许可证发布的应用。组织发布时由组织核对适用条款。独立的 Diagnostic and Build Tools 条款以有效 Visual Studio 许可作为通常用法的前提。它的无 Visual Studio 许可例外限于编译符合条件的第三方开源 C++ 依赖。使用 Build Tools 所附 REDIST 时，发布方仍需指出覆盖该文件和本次分发的 Visual Studio 许可依据。 [Community 条款](https://visualstudio.microsoft.com/license-terms/vs2026-ga-community/) [Build Tools 条款](https://visualstudio.microsoft.com/license-terms/vs2026-ga-diagnostic-buildtools/) [C++ 工作负载](https://learn.microsoft.com/en-us/cpp/build/building-on-the-command-line)

Community 的 **Distributable Code** 条款允许将清单所列二进制随自己开发的应用分发。发布方须接受并履行适用条款，包括应用提供主要功能，以及要求外部使用者和分销商接受至少同等保护这些 DLL 的条款。还要核对该节的责任与分发限制，并确认完整 ZIP 的交付流程能落实接受要求。只在 ZIP 附一份许可文本不能证明用户已经接受。Console 的 MIT 许可与 Microsoft DLL 的条款分别保留。应用本地部署把 DLL 放在相应程序或解释器旁，最终使用者无需安装 Visual Studio。 [Community 条款](https://visualstudio.microsoft.com/license-terms/vs2026-ga-community/) [应用本地部署](https://learn.microsoft.com/en-us/cpp/windows/choosing-a-deployment-method?view=msvc-170)

2026 与 2022 REDIST 网页按目录覆盖 `VC\Redist` 中符合条件的发布版文件，并排除调试目录。五个文件为 `msvcp140.dll`、`msvcp140_1.dll`、`msvcp140_2.dll`、`vcruntime140.dll`、`vcruntime140_1.dll`。五个名称已从 Microsoft 官方独立 x64 包核验。网页没有逐件点名，适用清单覆盖的是获准安装中对应目录里的这些原件，仍需核对实际安装目录。使用同一 v14 系列中不低于随包原生组件所用最高工具集的运行时，并从同一个发布版 x64 CRT 目录取得整组。 [2026 REDIST 清单](https://learn.microsoft.com/en-us/visualstudio/releases/2026/redistribution#visual-c-runtime-files) [2022 REDIST 清单](https://learn.microsoft.com/en-us/visualstudio/releases/2022/redistribution#visual-c-runtime-files) [Microsoft DLL 选取指南](https://learn.microsoft.com/en-us/cpp/windows/determining-which-dlls-to-redistribute?view=msvc-170) [MSVC 兼容性](https://learn.microsoft.com/en-us/cpp/porting/binary-compat-2015-2017?view=msvc-170)

### 发布方准备输入

1. 发行路线采用 Visual Studio Community。技术准备直接在托管 Windows runner 完成，由发行者核对适用的授权与对外分发条件。无需个人电脑、账号或个人安装作为技术前提。 [Community 条款](https://visualstudio.microsoft.com/license-terms/vs2026-ga-community/)
2. 使用 `vswhere` 读取构建机正式安装的产品、渠道、版本和 `VC\Redist\MSVC\<版本>\x64\Microsoft.VC<工具集号>.CRT`。核对实际文件版本、Microsoft 签名、每个 DLL 的 SHA-256，以及可重复获取且产生相同文件的源。runner 自带安装的存在只提供技术取证入口。 [vswhere 官方说明](https://learn.microsoft.com/en-us/visualstudio/install/tools-for-managing-visual-studio-instances?view=visualstudio)
3. 获准用于正式分发后，由 `MUGGLESWAND_MSVC_REDIST` 指向已验证的来源目录，发布锁记录获取路径及哈希。临时演练使用单独标记的 ZIP 和独立测试记录。 [打包入口](build_windows.py)

官方独立 x64 下载包 `14.52.37025.0` 为 18,863,152 字节，SHA-256 是 `7aca0477c32519e54d888102ecf02495c8c05f83d61858a73bf75958ddc29835`。Windows 已验证微软签名、五个文件的版本与应用本地加载路径，以及 TensorFlow 2.18.1 CPU 运算。该下载包所附条款允许安装和使用，但限制将它或所含代码再分发。实验输入只用于探针。若获准的 Visual Studio REDIST 原件散列一致，可复用二进制加载证据，分发资格仍按实际来源与授权核对。 [固定输入与单文件哈希](windows-msvc-probe.json) [Windows 验证](https://github.com/Zoneee/MugglesWand-Console/actions/runs/52100251015/job/161099258734) [独立运行时条款](https://visualstudio.microsoft.com/license-terms/vs2026-ga-visualcpp-v14-redist-runtime/)

### GitHub 构建机技术准备

项目采用 Community 发行路线，在现有 GitHub Windows runner 准备技术输入。个人电脑、个人安装和个人账号不进入此流程。runner 的正式版 Visual Studio 安装用于读取 REDIST 原件、验证签名和记录版本与散列，整包演练使用一次性目录，仅在本地生成测试 ZIP，工作流没有上传该 ZIP 的步骤。技术探针的结果不会填充正式发布锁。 [GitHub Windows 镜像](https://github.com/actions/runner-images/blob/main/images/windows/Windows2025-Readme.md) [Microsoft 的实例发现入口](https://learn.microsoft.com/en-us/visualstudio/install/tools-for-managing-visual-studio-instances?view=visualstudio)

`vswhere` 实际读回 Visual Studio Enterprise 2026 正式渠道 `VisualStudio.18.Release`，安装版本 `18.13.12503.80`。REDIST 目录为 `VC\Redist\MSVC\14.52.37025\x64\Microsoft.VC145.CRT`，五个 DLL 的实际文件版本均为 `14.52.37029.0`，Microsoft 签名有效。目录版本和文件版本分别记录。 [runner REDIST 取证](https://github.com/Zoneee/MugglesWand-Console/actions/runs/52104367149/job/161112505883)

从 Microsoft 正式渠道目录观察到 `Community → Microsoft.VisualStudio.Component.VC.14.52.x86.x64 → Microsoft.VC.14.52.CRT.Redist.X64 → Microsoft.VC.14.52.CRT.Redist.X64.base`。已从 Microsoft CDN 重取最后一个 VSIX，实测 3,380,682 字节，SHA-256 为 `40d09d7e3ee369b84c7fb47cb76e773c54f2614e24d72fbcbf38a3821f67f86b`。它在上述 x64 路径含有五个原件，各自 SHA-256 与 runner 中的已签名文件一致。目录下载的整体字节数和摘要与频道声明不同、该 VSIX 的目录大小与实收大小也不同。目录仅用于定位，本次重获取证依据为 CDN 文件的固定摘要和内部五个文件与已签名文件的逐个摘要比对。 [Microsoft 正式渠道说明](https://learn.microsoft.com/en-us/visualstudio/install/command-line-parameter-examples#using---channeluri) [精确 VSIX](https://download.visualstudio.microsoft.com/download/pr/aad09a18-fd5d-45d3-91e5-9fc87e932d9f/40d09d7e3ee369b84c7fb47cb76e773c54f2614e24d72fbcbf38a3821f67f86b/Microsoft.VC.14.52.CRT.Redist.X64.base.vsix)

| 文件 | runner 与 Microsoft VSIX 一致的 SHA-256 |
| --- | --- |
| `msvcp140.dll` | `59d325227321d52b9a523ea401ce6787a5d59f78229a0ff3a6f124e5d3445685` |
| `msvcp140_1.dll` | `1c6522f4d005539109aa040f063659704bfda94a224142f50942573cfbcf7ec9` |
| `msvcp140_2.dll` | `56318c983acc3914f8523be61f6b1f1c91e6c1ae4b6c531169882aa59baaec6b` |
| `vcruntime140.dll` | `eb1ee979bf02324712346e5bdbfc59c785388bc50d18cc2688aae4b0734915a0` |
| `vcruntime140_1.dll` | `a14b4a42a2c6df04d6d53a8340816023d953406f7f3d94996c7cab30c414ff63` |

公开分发仍需由实际发布方确认 Community 条款适用和接受安排，并说明如何在对外提供 Console ZIP 时履行 REDIST 的分发要求。技术输入可在托管构建机获取，授权也不绑定到个人物理设备。 [Community 条款](https://visualstudio.microsoft.com/license-terms/vs2026-ga-community/) [REDIST 清单](https://learn.microsoft.com/en-us/visualstudio/releases/2026/redistribution#visual-c-runtime-files)

技术记录的 `proposed_release_lock` 已固定实际 DLL 版本、REDIST 目录、Community 官方条款文档和文档摘要。拟锁的 `source` 采用同一记录的官方 VSIX URL，`files` 使用该记录中每个文件名及其 `sha256`。发行者核对适用条款和分发安排后才能补充 `redistribution_basis` 和启用正式 `windows-inputs.json` 的 `msvc` 条目。当前该条目为空，技术记录不参与正式打包门禁。 [VSIX 与拟锁数据](windows-community-redist-probe.json)

## PlatformIO 公开基线

独立探针使用公开固件 `dfa0328f081970271dfa4071a8a0bcbd7d5819ac` 的 `esp32-s3-fh4r2` 环境，Core 6.1.18，平台 espressif32 7.0.1，板型 `esp32-s3-devkitc-1`，框架 Arduino。在线阶段使用构建机的 Python 和 pip 完成 esptool 的预装钩子。搬移阶段仅测试压缩到组件 ZIP 中的解释器、平台、工具、固件源码和板型库。测试不使用上一次构建、原下载缓存或安装到系统的 PlatformIO。包内 Python 禁止发起网络访问，Windows 出站规则阻止搬移后的可执行文件联网。 [公开固件配置](https://github.com/zou-shui/MugglesWand-src/blob/dfa0328f081970271dfa4071a8a0bcbd7d5819ac/platformio.ini) [Espressif32 平台定义](https://github.com/platformio/platform-espressif32/blob/11f8c40be7591c82858b6f7cd310cb166a5d2e3e/platform.json) [PlatformIO 预装入口](https://docs.platformio.org/en/latest/core/userguide/pkg/cmd_install.html)

| 公开基线组件 | Windows CI 安装版本 | 注册表归档字节 | 注册表 SHA-256 |
| --- | --- | ---: | --- |
| Espressif32 | 7.0.1 | 138,532 | `1b8ea7073dbc550c55c367d877daf749694a3a8ce7bf04f3baeafaf69c966c45` |
| Xtensa ESP32-S3 | 8.4.0+2021r2-patch5 | 84,769,299 | `c45a0427288d406a530a80f486fba7e77273f8152cb057cc48ef3aa64c085bf5` |
| RISC-V ESP | 8.4.0+2021r2-patch5 | 258,829,021 | `55c5c36593d87021ff19857d99da17a85fe4d708e77333e98ff54a8ac0ed1804` |
| Arduino ESP32 | 3.20017.241212+sha.dcc1105b | 246,321,254 | `7dbcfb86f9dfd5ecf6c881ed8226239d9ef63f27e1e1a2ddd87a87762e2ffbc9` |
| esptool | 2.41100.260830 | 520,523 | `0de9971e2949c874387af768e71c4a71c13b63e0242ea931a34ba0a654b56382` |
| SCons | 4.40801.0 | 483,365 | `289b1abf389b730ab5a1018ed9fc84e22d301e0d16c64548eb9db5bf8ba59d06` |

归档版本、大小和摘要来自 [平台](https://api.registry.platformio.org/v3/packages/platformio/platform/espressif32)、[Xtensa](https://api.registry.platformio.org/v3/packages/espressif/tool/toolchain-xtensa-esp32s3)、[RISC-V](https://api.registry.platformio.org/v3/packages/espressif/tool/toolchain-riscv32-esp)、[Arduino](https://api.registry.platformio.org/v3/packages/platformio/tool/framework-arduinoespressif32)、[esptool](https://api.registry.platformio.org/v3/packages/platformio/tool/tool-esptoolpy) 和 [SCons](https://api.registry.platformio.org/v3/packages/platformio/tool/tool-scons) 注册表记录。Windows CI 从 647,846,122 字节的组件 ZIP 在中文和空格路径解压，以临时短路径、出站防火墙及 Python 网络限制重新编译同板型最小工程和公开基线。ZIP 的 SHA-256 为 `6c737f902282c11c1613cf71a6a6b5f855e650b4f218cd6fba44a32ab50d4e35`。公开基线固件为 1,560,672 字节。完整 Windows ZIP 还需纳入 GUI、CPU 训练运行时与兼容固件，并以实测大小校验单附件严格小于 2 GiB。 [断网编译日志](https://github.com/Zoneee/MugglesWand-Console/actions/runs/52100251015/job/161099258435) [GitHub Release 限制](https://docs.github.com/en/repositories/releasing-projects-on-github/about-releases#storage-and-bandwidth-quotas)

### 对应源代码与分发文件

Windows 日志验证了 GCC 8.4.0 的 `esp-2021r2-patch5` 工具链。Espressif ESP-IDF 4.4.7 清单提供两套原厂 Win64 ZIP 及摘要，分别与 PlatformIO 重打包归档标识记录。Espressif 发布提交 `7dbd58403d012a07ee046836f625985396cfc1ca` 提供两个目标配置、Win64 构建任务和 Xtensa overlays。配置引用的公开标签已解引用如下。 [ESP-IDF 工具清单](https://github.com/espressif/esp-idf/blob/v4.4.7/tools/tools.json) [Xtensa 配置](https://github.com/espressif/crosstool-NG/blob/7dbd58403d012a07ee046836f625985396cfc1ca/samples/xtensa-esp32s3-elf/crosstool.config) [RISC-V 配置](https://github.com/espressif/crosstool-NG/blob/7dbd58403d012a07ee046836f625985396cfc1ca/samples/riscv32-esp-elf/crosstool.config) [Win64 构建任务](https://github.com/espressif/crosstool-NG/blob/7dbd58403d012a07ee046836f625985396cfc1ca/.gitlab-ci.yml)

| 组件 | 版本 | 构建配置引用 | 公开源码提交 |
| --- | --- | --- | --- |
| GCC | 8.4.0 | `esp-2021r2-patch4` | [`3b3d328ad0dfd53636d2d54e98b77bfcdacefac4`](https://github.com/espressif/gcc/tree/3b3d328ad0dfd53636d2d54e98b77bfcdacefac4) |
| Binutils | 2.35.1 | `esp-2021r2-patch4-binutils` | [`df444b49d425e05f538d7875f8e2162771c74a51`](https://github.com/espressif/binutils-gdb/tree/df444b49d425e05f538d7875f8e2162771c74a51) |
| GDB | 9.2 | `esp-2021r2-patch5-gdb` | [`3d6efcbaa1381b1bbfd437071cd5ab852d4c7795`](https://github.com/espressif/binutils-gdb/tree/3d6efcbaa1381b1bbfd437071cd5ab852d4c7795) |
| Newlib | 3.3.0 | `esp-2021r2-patch5` | [`cb0cca5819424d4d95557d79f76c9275875e3dfd`](https://github.com/espressif/newlib-esp32/tree/cb0cca5819424d4d95557d79f76c9275875e3dfd) |

同一 Release 上的 `crosstool-NG-esp-2021r2-patch5-src.tar.gz` 中，两个目标的默认配置实际选择 GCC 11.2.0 和 Newlib 4.1.0。其 SHA-256 为 `a64c2d9b51d16e4c0d01b1333481365850b64f6b6c12173675b1a20ae481a28c`，与 Windows 二进制的对应源码要求存在明确差异。应以发布提交、对应配置、overlays 和上表源码为核对起点，并确认 Win64 构建镜像附加的 MinGW GCC 6.3 宿主 DLL 源码，包括 `libgcc_s_seh-1.dll` 和 `libstdc++-6.dll`。公开配置与公开标签已核对。厂商构建镜像内部镜像来源及 PlatformIO 重打包的完整逐文件对应仍待验证。 [Espressif 原厂发行](https://github.com/espressif/crosstool-NG/releases/tag/esp-2021r2-patch5) [Win64 构建任务](https://github.com/espressif/crosstool-NG/blob/7dbd58403d012a07ee046836f625985396cfc1ca/.gitlab-ci.yml#L372-L411)

- 从最终 Windows 构建的实际安装内容导出分发清单和摘要。随二进制保留原始版权、许可和 notices，在 `BUNDLE.json` 或随包清单标明对应源码。GCC Runtime Library Exception 按适用运行库文件处理，编译器、Binutils 与 GDB 自身的源代码供给仍须落实。
- 若采用 GPLv3 第 6(d) 节的在线分发方式，在二进制下载处写明对应源码的获取路径，提供无需额外付费且同等可下载的对应源码。源码可通过独立稳定入口提供，保留用户侧一个 Windows ZIP 的流程。发布方应核对源码、构建和安装脚本、补丁及其持续可下载性。 [GNU GPLv3](https://gcc.gnu.org/onlinedocs/gcc/Copying.html) [GCC 运行库例外](https://github.com/gcc-mirror/gcc/blob/master/COPYING.RUNTIME)
- esptool 的 PlatformIO 包 `2.41100.260830` 报告上游 `4.11.0`。应分别核对源码和预装钩子写入的 `_contrib` 轮包。Arduino ESP32、ESPAsyncWebServer 和 ElegantOTA 也需保留相应的许可材料和源码安排。Windows 基线同时安装了 ESPAsyncWebServer 3.12.0 与 3.12.1，最终清单要以兼容固件实际解析和随包分发的文件为准。 [esptool 4.11.0](https://github.com/espressif/esptool/releases/tag/v4.11.0) [Arduino ESP32 许可](https://github.com/espressif/arduino-esp32/blob/dcc1105b/LICENSE.md) [ESPAsyncWebServer 注册表](https://api.registry.platformio.org/v3/packages/esp32async/library/ESPAsyncWebServer) [ElegantOTA 注册表](https://api.registry.platformio.org/v3/packages/ayushsharma82/library/ElegantOTA)

公开基线缺少模型配置头和光绘清单。它可验证共用工具链的准备和搬移，但无法验证最终的个人模型编译、完整 ZIP、OTA 与真机验收。对应发布锁保持空缺，正式 ZIP 仍检查所有必需输入。


## 配套固件公开草稿的预发布验证

上游 PR #2 公开候选 `d5f66e9fcc85c0b90927fab83c2cac74e0566375` 的 `platformio.ini` 与旧基线字节一致，候选新增了配套的模型配置头与光绘清单。Windows runner 从搬移后的组件 ZIP 在 202 条出站阻断规则下完成原始候选和合成模型固件的编译。原始候选 1,702,912 字节，合成模型镜像 1,709,680 字节，两套 OTA 分区各 1,966,080 字节。镜像检查确认合成的 TFLite 原始字节、模型 SHA-256、模型包 SHA-256、V3 预处理标识及摘要、光绘库标识均在最终镜像中。17 个已安装的平台、工具和库目录都匹配到注册表发布归档。该记录保留为测试证据。 [固件草稿](https://github.com/zou-shui/MugglesWand-src/pull/2) [Windows 断网验证](https://github.com/Zoneee/MugglesWand-Console/actions/runs/52106272903/job/161118665303) [版本、哈希及镜像证据](evidence/windows-firmware-draft-d5f66e9.json)

同一次 CI 在 runner 重取了 Community CRT 组件，五个文件与正式渠道 runner REDIST 原件逐个哈希一致。runner 临时整包实测 1,106,700,139 字节。223 条出站规则生效后，解压出的 Console 成功开窗，TensorFlow CPU 验证从包内加载了 CRT。整包冒烟曾在光绘元数据读取时提前引入 Pillow 并停止。已将 Pillow 导入移至需要渲染的代码，并使用无 Pillow 的 Python 实测从候选清单生成光绘编译目录。同一整包冒烟仍需在 Windows CI 复跑。 [整包演练日志](https://github.com/Zoneee/MugglesWand-Console/actions/runs/52106272903/job/161118665037)

## 拆分后的软件发布验收

正式 Windows 交付包含独立的 Console ZIP 和训练 ZIP。两份资产各自保留所含依赖的许可材料。基础固件及其工具链由固件项目管理。

Keras 3.16.0 的 PyPI wheel 和源码包均没有独立的 `LICENSE` 或 `NOTICE`，wheel 元数据声明 Apache License 2.0，项目链接指向 `keras-team/keras`。上游 `v3.16.0` 标签对应 `fc7249af7e57c4046aae39f0ac2edd3983ebe441`，包含 `LICENSE`，没有独立的 `NOTICE`。wheel 中 509 个 `keras/src` 下的 Python 文件与该提交逐字节一致。该标签的打包脚本只将 `pyproject.toml`、`README.md` 和库目录复制到构建目录。 [PyPI 发布与文档](https://pypi.org/project/keras/3.16.0/#files) [上游固定许可证](https://github.com/keras-team/keras/blob/fc7249af7e57c4046aae39f0ac2edd3983ebe441/LICENSE) [上游打包脚本](https://github.com/keras-team/keras/blob/fc7249af7e57c4046aae39f0ac2edd3983ebe441/pip_build.py)

正式打包和内部演练均从 pip 安装回执核对 wheel 的固定 URL 和 SHA-256，再取回固定提交中未经改写的 `LICENSE`，校验其摘要后收录到 `licenses/training/keras-3.16.0/LICENSE`。训练包的 `licenses/training-provenance.json` 记录原件来源、摘要和 ZIP 内路径。wheel 或许可来源缺失、摘要不符都会导致打包失败。 [固定输入](windows-inputs.json)

严格演练也覆盖 TensorBoard Data Server 0.7.2 与 TensorFlow CPU 2.18.1。TensorBoard Data Server 的 `py3-none-any` wheel 没有原生服务器和独立许可文件，唯一的 Python 文件与官方 0.7.2 发布提交逐字节一致。使用该提交的 Apache 2.0 `LICENSE` 原件。Windows 的 TensorFlow CPU wheel 将 `LICENSE` 放在 `tensorflow/include/LICENSE`，包内还带有 20 个位于原依赖目录的许可文件。打包器使用同一安装回执核验 wheel，复制已核对摘要的根许可到随包许可目录，原依赖目录和其中的许可仍随 wheel 保留。 [TensorBoard Data Server 发行](https://pypi.org/project/tensorboard-data-server/0.7.2/#files) [对应上游 LICENSE](https://github.com/tensorflow/tensorboard/blob/81150b898a306b89cde90e949358c2eefe018eaa/LICENSE) [TensorFlow CPU 发行](https://pypi.org/project/tensorflow-cpu/2.18.1/#files)

PR 和 `main` 推送都构建同一规格的双 ZIP，并验证实际开窗、首次准备训练组件、断网重启复用、CPU 训练与模型协议回环。软件回执绑定两份 ZIP 的大小和 SHA-256、打包指纹及 Console 提交。只有真实 PR 合并到 `main`，且 Linux 和 Windows 单测及双包验收全部通过时，发布作业才使用同一批资产创建 Release，并读回标签、提交及两份资产的摘要。

当前发版验收使用协议回环服务，覆盖兼容设备的 MWM1 上传、重启与活动摘要回读，以及旧固件、丢响应、恢复待激活模型、存储错误和错误模型回读。基础固件由设备提供方独立交付。早期固件候选曾用回环 HTTP、文件模拟闪存和进程重启完成六组主机联调与 55 次请求，属于历史验证记录。真机 OTA、离线识别和掉电恢复仍未验证。 [历史主机联调记录](https://github.com/Zoneee/MugglesWand-Console/blob/03cceb273c2fd6d1e5e8e504914d04a63b7865b7/release/windows-acceptance.json)

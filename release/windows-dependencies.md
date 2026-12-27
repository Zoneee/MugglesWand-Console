# Windows 离线包依赖验证

## Visual C++ 应用本地运行时

Microsoft 支持从有有效许可的 Visual Studio 安装取得 REDIST 清单中符合条件的发布版 x64 DLL，并按适用条款保留原样、随程序分发。应用本地部署将 DLL 与应用或其解释器放在一起。运行时版本须与编译工具集同代且不低于工具集版本。TensorFlow 的 Windows 安装文档明确列出 `msvcp140_1.dll`。项目的探针还覆盖 `msvcp140.dll`、`msvcp140_2.dll`、`vcruntime140.dll` 和 `vcruntime140_1.dll`。 [应用本地部署](https://learn.microsoft.com/en-us/cpp/windows/choosing-a-deployment-method?view=msvc-170) [Microsoft DLL 选取指南](https://learn.microsoft.com/en-us/cpp/windows/determining-which-dlls-to-redistribute?view=msvc-170) [Visual Studio REDIST 清单](https://learn.microsoft.com/en-us/visualstudio/releases/2026/redistribution) [TensorFlow Windows 依赖](https://www.tensorflow.org/install/pip#windows-native)

独立验证从 Microsoft 官方 v14 x64 下载入口获取 `14.52.37025.0`。安装包为 18,863,152 字节，SHA-256 为 `7aca0477c32519e54d888102ecf02495c8c05f83d61858a73bf75958ddc29835`。`windows-msvc-probe.json` 保存固定直链、x64 文件和各自 SHA-256。Windows 探针核对发布者签名与五个文件版本，检查模块确实来自临时应用目录，再运行锁定的 TensorFlow CPU 运算。探针文件只在验证机使用。在 Windows CI 已通过签名、五个 DLL 的实际加载路径和 TensorFlow 2.18.1 CPU 运算验证。 [Windows 验证记录](https://github.com/Zoneee/MugglesWand-Console/actions/runs/52098641485/job/161094107033) [Microsoft 官方下载入口](https://learn.microsoft.com/en-us/cpp/windows/latest-supported-vc-redist?view=msvc-170)

此直链安装包所附的独立运行时条款允许使用，限制将安装包或其中代码再分发或与其他应用一起提供。可发布输入仍由发布方确认其有效 Visual Studio 或 Build Tools 许可、适用的再分发条款、符合 REDIST 清单的 x64 文件来源和逐个 SHA-256。此探针的安装包和 DLL 哈希记录不启用发布输入。 [独立运行时条款](https://visualstudio.microsoft.com/license-terms/vs2026-ga-visualcpp-v14-redist-runtime/) [Visual Studio 许可入口](https://visualstudio.microsoft.com/license-terms/vs2026-ga-community/)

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

这些归档的来源是各自的 [平台](https://api.registry.platformio.org/v3/packages/platformio/platform/espressif32)、[Xtensa](https://api.registry.platformio.org/v3/packages/espressif/tool/toolchain-xtensa-esp32s3)、[RISC-V](https://api.registry.platformio.org/v3/packages/espressif/tool/toolchain-riscv32-esp)、[Arduino](https://api.registry.platformio.org/v3/packages/platformio/tool/framework-arduinoespressif32) 、[esptool](https://api.registry.platformio.org/v3/packages/platformio/tool/tool-esptoolpy) 和 [SCons](https://api.registry.platformio.org/v3/packages/platformio/tool/tool-scons) 注册表记录。第一次 Windows 预装已实际下载平台、两套工具链和 Arduino。在 esptool 的 pip 钩子处停止，安装目录合计约 2.00 GB。修正预装后，同一公开版本在 Windows CI 已安装 SCons、esptool 的 contrib 轮包和十一个库目录，包括 AsyncTCP 3.6.1，以及 ESPAsyncWebServer 3.12.1 与显式要求的 3.12.0。全量基线随后进入 C++ 编译并报 `xtensa-esp32s3-elf-g++: error: CreateProcess: No such file or directory`。组件归档不能按已编译固件或完整发布包计。 [后续 Windows 探针](https://github.com/Zoneee/MugglesWand-Console/actions/runs/52098641485/job/161094107027)单附件上限取最终 ZIP 的实际大小，必须严格小于 2 GiB。 [首次 Windows 探针](https://github.com/Zoneee/MugglesWand-Console/actions/runs/52098050558/job/161092236280) [GitHub Release 限制](https://docs.github.com/en/repositories/releasing-projects-on-github/about-releases#storage-and-bandwidth-quotas)

最终固件、平台、工具和库锁应以公开兼容固件的实际 Windows 构建为准。两套 GCC 工具链附带 GPL、LGPL 和 GCC Runtime Library Exception 等材料，发布二进制前须确定配套的对应源码供给。Espressif 发布的 2,295,683 字节 crosstool-NG 源压缩包对应构建工具项目，仍须核对 GCC、binutils 等本体的源码和补丁。Arduino ESP32 和 ESPAsyncWebServer 的 LGPL 条款也需逐项核对。基线的 ElegantOTA 3.1.7 注册表项标明 AGPL-3.0。整体固件的对应源码及分发方式需要由发布方和固件维护者明确。 [Espressif 工具链来源](https://github.com/espressif/crosstool-NG/releases/tag/esp-2021r2-patch5) [Arduino ESP32 许可](https://github.com/espressif/arduino-esp32/blob/2.0.17/LICENSE.md) [ESPAsyncWebServer 注册表](https://api.registry.platformio.org/v3/packages/esp32async/library/ESPAsyncWebServer) [ElegantOTA 注册表](https://api.registry.platformio.org/v3/packages/ayushsharma82/library/ElegantOTA) [ElegantOTA 作者说明](https://docs.elegantota.pro/commercial-license)

公开基线缺少模型配置头和光绘清单。它可验证共用工具链的准备和搬移，但无法验证最终的个人模型编译、完整 ZIP、OTA 与真机验收。对应发布锁保持空缺，正式 ZIP 仍检查所有必需输入。

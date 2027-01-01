# Alpha 轨迹与模板匹配实验

本实验对应 [#25](https://github.com/Zoneee/MugglesWand-Console/issues/25) 的早期验证和 [#10](https://github.com/Zoneee/MugglesWand-Console/issues/10) 的版本范围。独立模块 `console.inference.alpha_trajectory` 返回候选、相似度与拒识原因。实验使用纯 Python，输入来自合成夹具或公开旧 CSV 的只读对照，运行无需设备、模型和个人数据。

## 电脑模板入口的导入格式

「手势训练 → 电脑模板」可录制合成输入，或回放独立记录。导入文件为 UTF-8 JSON 对象，包含 `format: "alpha-gyro-window-v1"`、`gyro_frame: "wand-body+x-forward"`、`units: "rad/s"`、`bias_corrected: true`、`complete: true` 和 `frames` 数组。校准和完整起止由记录提供者声明。每帧使用同一采样流，须保有 `stream_id`、`seq`、`t_us`、`flags`、`dropped` 以及 `gx/gy/gz`。样本序号、设备时间差与质量沿用 Alpha 的检查，时长使用 05 页的手势秒数。

采纳按槽位保存独立文件，后续回放在同来源的模板之间排名。合成与导入分别标明，当前两轴设备流、旧特征 CSV 和旧模型无法转换。导入失败时源文件保留。同步预览读取当前槽位的本地模板和轨迹，设备协议与实际写入由后续工作验证。

## 复现

从 Console 仓库根目录运行以下命令。专项测试与合成实验只需要 Python 3.12。

```bash
python3 -m unittest -v tests.unit.test_alpha_trajectory
python3 -m tests.fixtures.alpha_trajectory
python3 release/check_imports.py
ruff check .
xvfb-run -a python3 release/check_console.py
```

已有配套主项目时，可增加公开 CSV 对照。实验用每位前两条不同记录作临时模板、第三条不同记录作查询，控制台输出每位查询的前两名和拒识原因。源 CSV 无受试者、握姿、采集批次和会话信息，三行间只按数值序列去重。这是可复现的冒烟对照，无法用来估计真实动作的识别率。源数据来自公开主项目提交 `a7906bdd6c2ab592950f176b05f293af76850b3f`，目录内容已与本机主项目核对一致。命令读取现有文件并打印摘要。[公开样本版本](https://github.com/zou-shui/MugglesWand/commit/a7906bdd6c2ab592950f176b05f293af76850b3f)

```bash
python3 -m tests.fixtures.alpha_trajectory \
  --public-csv-dir '/path/to/MugglesWand/3.Software/1.OriginalData/13分类手势数据集'
```

## 采集到试练的数据链

以 Console 基线 `5509103484d23856908d90d660d89938a92c49c3` 核对。配套主项目本机 `be076a7c127e13187a3e9bb38a9ce39b2e0ae977` 的 README 与 `.gitmodules` 将固件和 Console 指向独立仓库。本机子模块实际修订与主项目 gitlink 一致，分别为固件 `9839ea0b6d5cf8c3625041ab58d8e450fa26d04c`、Console `99083aa244311581d357151ba62622af98201606`。后者是主项目检出的旧入口，以下桌面行为以本 PR 的 Console 基线为准。

| 环节 | 代码证据与可用数据 |
| --- | --- |
| 设备采样 | 配套固件的 `src/HAL/HAL_ICM42670P.cpp` 中 `convertToPhysical` 按芯片索引 0/1/2 转换三轴角速度为 rad/s、加速度为 g。`src/HAL/HAL_IMU.cpp` 中 `event_cb` 的姿态更新使用三轴数据，按重力在芯片 XZ 的投影旋转原始 XZ 角速度，写入 `frame.gx/gz`。当重力投影太小，固件保留原 XZ 分量。芯片轴与各硬件版杖尖的正负映射仍需实机核实。 |
| 采样时间和传输 | `ImuStream.h` 的 `ImuSampleClock` 从 FIFO 16 µs 计数展开 `t_us`，处理计数回绕。间隔超出 5–15 ms 时置异常位。协议 2 宣告 100 Hz、rad/s。`ImuStream.cpp` 逐帧发送 `stream_id/seq/t_us/gx/gz/dropped/flags`，缺少 `gy`、原始加速度、姿态和杖身标定。 |
| Console 采集和持久化 | `main.py` 经 `console.app.startup` 进入控制中心。`capture.session` 将收到的 NDJSON 写入完整日志，经 `capture.wire.motion_frame` 提取七个字段。V3 `gesture_dataset.save_attempt` 持久化该帧窗并生成 100×2 特征 CSV。存量 V2/V3 的「原始」帧和日志可核对既有两轴流的时序质量，仍缺三轴重建所需字段。 |
| Console 试练和旧轨迹 | `ui.pages.training._trial` 经 `inference.service.prepare_trial` 进入 `TrialSession`，复用采集流，保存意图窗、自动片段和独立试练记录，并把 V2/V3 特征交给 INT8 推理子进程。`ui.components.trace_view.trace_segments` 用设备时差对 `(gx, -gz)` 作梯形积分，得到二维角运动示意。试练的 UI 与现行推理仍走上述路径。 |
| 旧特征 CSV 与模型 | `sample_csv.validate_rows` 校验每行类别及 100 对有限数值。`training_recipe` 读取公开默认样本，`smooth_preprocessing.preprocess_legacy_window` 用名义 100 Hz 适配。旧 CSV 没有逐帧设备时间、流水号、质量标志、第三轴和动作窗外数据。INT8 模型也没有原始运动序列。公开对照沿用二维示意的积分符号，显式假设相邻样点相差 10 ms。 |

## 算法与判定依据

- `alpha-pointing-directions-v1` 的输入是已标记完整起止的一段数据。调用方需要按右手坐标把去静态偏置的三轴机体角速度映射到 **+X 指向杖尖**，用 `gyro_frame=GYRO_FRAME`、`units="rad/s"` 声明坐标和单位。该约定是合成实验输入格式。模型使用起始姿态作相对基准，起手握姿改变会改变参考面。加速度融合、在线偏置估计和切段策略需要实测数据。
- 以单位四元数表示起始姿态。每对相邻帧取机体角速度的平均值，乘以设备时间差，求旋转增量并右乘更新，再归一化。将旋转后的单位杖尖方向正交投到起始坐标系的 YZ 平面。轨迹单位是单位向量的分量，适用于杖尖方向变化，小角时近似角位移，无法恢复杖尖的三维平移。指向离开起始前半球时拒识，避免跨过投影折叠区。
- 原型复用现有 100 Hz 流质量规则，检查同一流、连续序号（含 32 位回绕）、5–15 ms 设备间隔、丢帧计数未增加及质量位为零。另检查 `gy` 和窗口完整性。尾部断流可能留下合法前缀，调用方必须通过 `complete=False` 标记未完成。最长时长由调用方显式传入 `max_seconds`，上限包含等值，超限整段拒识。投影相对起点的最大偏移需超过 0.02，作为本实验的静止及轻微抖动筛选。
- 匹配参考 GestureSign 的沿弧长取样与对应方向比较思路。按折线累计距离取含端点的 100 点，对应 99 段计算最短圆周角差，然后以 `100 × (1 − 平均角差 / π)` 映射为相似度。拐角两侧采样点的直线距离可以小于弧长步长。平移和统一缩放不改变方向，保留平面朝向和绘制顺序。实验按实际 99 段取平均，数值无需与参考实现逐分一致。[GestureSign 方向匹配与重采样代码](https://github.com/TransposonY/GestureSign/blob/15392172d6bdfd5f20d5ef86060be40e430edc78/GestureSign.PointPatterns/PointPatternMath.cs)
- 支持手势位 0–12，每位使用多个具名模板。对每位取最高模板分，按手势位报告结果。同位模板同分时按模板名稳定选择代表，跨位同分仍拒识。最高分须严格大于 80，且与第二位的差值须严格大于 5 分。第二位本身低于 80 也参与冲突判断。无模板、低分、跨位歧义和无效输入均返回拒识。80 分源于参考实验，5 分与 0.02 为 Alpha 实验值，相似度表达方向差，无法解释成正确概率。

## 已复现与待验收

| 场景 | 当前证据 |
| --- | --- |
| 三轴姿态 | 纯绕合成 +X 轴扭转拒识。边拧边挥按解析姿态 `Rz(0.6t) Rx(2.4t)` 生成机体角速度，投影与解析路径最大偏差 0.00004759，和同向未扭转模板相似度 99.999882。X/Y/Z 的作用由合成坐标验证。 |
| 匹配与拒识 | 急转弯折线的源弧长步进固定，±179° 的方向差为 2°，36° 的正好 80 分拒识。合成折线改采样密度、缩放和平移后与同向模板同分，按相反顺序绘制匹配反向模板。13 位各两个模板、同位并列、不同位同分和接近、未知路径、空模板均有对照。 |
| 完整性和时长 | 静止、小抖动、缺轴、质量位、换流、丢帧、时钟异常和断尾有负例。锁定三秒时，完整三秒动作可通过，四秒动作整段拒识。将试验上限设为五秒后，同一个四秒动作可通过。 |
| 公开样本 | 校验 13 位共 1,560 条旧特征 CSV，取 26 条二维代理模板及 13 条查询。手势位 0 的查询沿弧长得到 100 点，平移加等比例变换后相似度 100.000000，逆序后的自比为 65.029924。该查询的首选模板为同位 92.6275，第二手势位为 68.8114。本对照只覆盖旧窗口的二维几何。 |

Beta 需要从可追溯采集协议获取完整三轴体坐标及必要的静止校准信息。实机上要核对坐标符号、噪声、尺度、姿态漂移、FIFO 间隔、起手握姿和边拧边挥，验证完整切段与普通日常动作拒识。按人员或采集会话隔离模板、判据调优与最终评估数据，冻结参数后用独立真实样本统计误触、拒识、跨位混淆和时延，比较旧 INT8 链路。全局时长策略、桌面与固件一致性、同步、脱机和回退由后续阶段验证。这里未连接真机，也没有真机识别率。

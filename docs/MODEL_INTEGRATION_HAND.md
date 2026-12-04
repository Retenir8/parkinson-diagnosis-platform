# 手部运动分析 — 模型接入信息

## 基本信息

- 模块名称：手部运动分析 (hand-motion)
- module_id：`hand-motion`
- 负责人：待填写
- 模型版本：1.0.0
- 模型格式：纯 Python 代码（无独立模型文件），基于 MediaPipe Hands 关键点 + 规则阈值状态机
- Python/运行时版本：Python ≥ 3.10
- CPU/GPU/驱动要求：CPU 即可（MediaPipe Hands 支持 CPU 推理）
- 依赖锁文件位置：`server/requirements.txt`（当前代码使用 `mp.solutions`，固定 MediaPipe `0.10.21`）
- 模型文件及许可证：MediaPipe Hands (Apache 2.0)

## 输入协议

- 支持的数据类型：`realsense_bag`、`video`（.bag、.avi、.mp4、.mov、.mkv、.webm、.m4v）
- 输入槽：
  - `hand_video`（必需）：单段视频包含三个手部动作——手指对指（MDS-UPDRS 3.4）、手掌轮替（3.6）、握拳（3.5）。患者面朝相机，双手在胸前依次完成各任务。
  - `segment_manifest`（可选）：`segments.csv` 或 `segments.json`，启用分段模式。
- 分段模式：
  - 清单格式固定为 `segment_id,label,task_type,start_s,end_s`，时间以原始文件第一帧为 0 秒，片段不允许重叠；
  - `task_type` ∈ {`finger_opposition`, `hand_alternation`, `fist_clenching`}，**每段只运行对应动作的检测与评分**，其他任务不产生警告；
  - `segments.json` 顶层 `crop_region: [x, y, w, h]` 或 CSV 的 `crop_x/y/w/h` 可覆盖默认裁剪区域；`side=left/right` 可限定片段的评分侧别；
  - 每个分段独立维护检测状态并生成独立标注视频。
- 视频视角、分辨率和帧率：
  - 视角：正面拍摄双手，相机放置在患者前方约 1m 处
  - 默认裁剪区域：(400, 100, 480, 480)（可配置，分段模式可用 `crop_region` 覆盖）
  - 动态 ROI（`HAND_ROI_MODE = "pose"`）：每帧先用 MediaPipe Pose 在整幅画面定位左右手，按手框裁剪后单独送 Hands；**固定裁剪优先**，该帧完全没检出时才用 Pose 紧裁剪兜底，因此不会拖累原本可检出的样本。Pose 的左右命名与模块标签经实测一致，紧裁剪下 Hands 自身的 handedness 会抖动，故按 Pose 侧别直接赋标签。
  - 帧率：建议 30 fps
- 数据字段、类型与单位：RealSense .bag 包含 RGB 和深度流；普通视频仅 RGB。
- 必填元数据：无
- 输入质量最低要求：
  - 双手在画面内清晰可见
  - 光照充足，无严重遮挡
  - MediaPipe 检测置信度 ≥ 0.40（原 0.60；实测手部仅约 46 px 时 0.60 会让检出率降到 16%）

## 输出协议

- 指标名称、类型、单位：

| 指标 | 类型 | 说明 |
|---|---|---|
| `{task}_{side}_status` | str | `COMPLETE` 或 `INCOMPLETE` |
| `{task}_{side}_score` | int | MDS-UPDRS 0-4 分 |
| `{task}_{side}_pauses` | int | 检测到的停顿次数 |
| `{task}_{side}_speed_ratio` | float | 最后速度 / 初始速度 |
| `{task}_{side}_amplitude_decrease_level` | int | 幅度递减等级 0-3 |
| `{task}_{side}_rate_metrics_reliable` | bool | `false` 表示动作数 < `MIN_ACTIONS_FOR_RATE_METRICS`(5)，速度/幅度子分被置 0、不参与评分（只保留停顿子分） |
| `{task}_{side}_rate_hz` | float | 实际动作频率（动作数 / 分段时长） |
| `{task}_{side}_absolute_rate_level` | int | 绝对严重度子分 0-3：频率低于参考值时给出 |

task ∈ {`finger_opposition`, `hand_alternation`, `fist_clenching`}  
side ∈ {`left`, `right`}

- 分数名称、范围与临床含义：
  - 0：正常
  - 1：轻微（1-2 次停顿 / 轻微减速 / 末尾幅度下降）
  - 2：轻度（3-5 次停顿 / 轻度减速 / 中途幅度下降）
  - 3：中度（>5 次停顿或冻结 / 中度减速 / 起始幅度下降）
  - 4：严重（无法完成任务）
  - 绝对严重度（动作频率）：`rate = 动作数 / 分段时长`，相对参考频率（对指 2.5 Hz、握拳 2.0 Hz、轮替 1.6 Hz）算亏损 `max(0, 1-rate/ref)`，按 `ABSOLUTE_RATE_CUTS=(0.10, 0.35, 0.80)` 给出 0-3 级，并与相对子分**取较大值**。这一项补的是"整体做得慢"——相对指标只能看出"越来越慢"，看不出"一直慢"。加上后 30 段整体 MAE 0.57→0.37。
  - 综合分 = max( 停顿分, 速度分, 幅度分, 绝对频率分 )
- 关键阈值（`server/app/modules/providers/hand_motion.py` 类常量，均有中文注释）：
  - 停顿：两次动作间隔 > `PAUSE_THRESHOLD=1.5` s；持续 > `FREEZE_THRESHOLD=3.0` s 计为冻结（评分升级）
  - 速度：首末各 1/3 动作平均间隔比值。对指 `[0.95, 0.9, 0.85, 0.6]`、轮替 `[0.95, 0.85, 0.4, 0.3]`、握拳 `[0.95, 0.9, 0.3, 0.2]`。这组阈值由 3 个药物时点 × 手部/腿部共 30 个分段与院士标准评分联合拟合（约束：首档 ≤0.95、末档 ≥0.2、跨度 ≥0.3），整体 MAE 0.93→0.57。**注意**：拟合把"轻微减速"的入口放在 0.95，即"末段几乎没加速"就判 1 级，这是标准分中大量 1 分导致的，样本增多后需复核。
  - 幅度：以**起始幅度**（前两次动作的较大者）为基准；后一半 < `AMP_MILD_RATIO=0.95` → 1 级，后一半 < `AMP_MODERATE_RATIO=0.5` → 2 级，前一半与后一半均 < 0.5 → 3 级（拟合值，原 0.9/0.7）。旧实现以全序列峰值为基准，会把"幅度逐渐变大（峰值出现在后半段）"误判成"起始就衰减"，已修正。
  - 幅度（对指附加绝对判据）：序列幅度**中位数** < `OPP_ABSOLUTE_AMPLITUDE` 的轻度阈值 0.70（掌长归一后的拇指-食指张开距离，正常约 1.0~1.3）→ 2 级，< 重度阈值 0.45 → 3 级。相对判据只能看出"越来越小"，看不出"一直就很小"，该判据补后者；幅度正常时不触发（当前两期样本中位数 1.12~1.29，均未触发）。
  - 轮替信号：**掌面法向的 z 分量**——腕、食指 MCP、小指 MCP 构成掌面三角形的有符号面积，除以掌长平方归一化，×100 后约 ±70~130；掌心朝向相机与背向相机会使符号相反，故一次翻转对应一次变号。替代了原来的“拇指-小指 x 差”（一维投影，实测在旋前旋后时几乎不翻转）。`LUNTI_SIGNAL_THRESHOLD=40`、`ALT_SIGNAL_MAX=250`（超限判为关键点退化，不计入）。
  - 抗误检：轮替方向需连续保持 `ALT_MIN_DIRECTION_TIME=0.06` s（约 2 帧）才确认——开期动作较快，信号在阈值外的停留中位数仅 0.03~0.10 s，取 0.18 s 会导致一次都确认不了；握拳 handedness 连续 3 帧稳定才切换标签
- 输出文件：
  - 每段（不分段时为整段）生成 VP8/WebM 骨架视频；计数、状态和时间轴以逐帧 `telemetry` 供前端侧栏同步展示；
  - `telemetry` 的帧含 `hands.<side>.<task>.{count,state,signal}`；累计幅度与速度变化比（`amplitude`、`amplitude_decrease_level`、`speed_ratio`、`slow_level`）只在动作完成时变化，因此仅写入变化的那一帧的 `metrics.hands`，前端向前回溯最近一条即为该播放时刻的值，算法与最终评分共用 `_analyze_speed`／`_analyze_amplitude`；
  - 文件名 `<输入名>_<分段id>_hand_motion_annotated.webm`，路径只保存在 `output_artifacts`，前端通过受限输出接口读取。
- `result_data` 结构：
  - 不分段：`{"tasks": {"finger_opposition": {left/right: {...}}, ...}}`
  - 分段模式：`{"segments": [{"segment_id", "label", "task_type", "start_s", "end_s", "tasks": {...}}], "visualization": {"type": "annotated_pose_video", "annotated_videos": [{"segment_id", "label", "artifact_index", "media_type"}]}}`
- 可视化形式：前端每个任务卡片展示左右侧评分与计数，标注视频单播放窗口 + 右上角下拉切换分段。
- 警告条件：任一任务某侧检测到的动作次数 < 10 次时，状态为 `INCOMPLETE`，但仍给出评分（分段模式下只对分段对应任务发出警告）。

## 性能与测试

- 目标硬件：Intel Core i5 及以上，16 GB RAM
- 样例时长：~30 秒视频（10 次 × 3 个动作）
- 推理耗时：约 15-30 秒（含 MediaPipe 检测 + 三任务评分 + WebM 编码）
- 峰值内存/显存：~2 GB RAM
- 测试脚本：
  - `server/tests/test_inference.py`（推理链路）
  - `server/tests/test_scoring_metrics.py`（停顿/速度/幅度指标 + 轮替防抖状态机）
- 匿名测试样例位置：`data/samples/hand/hand_motion.bag`
- 失败/异常样例：
  - 手部遮挡严重 → `INCOMPLETE` + 警告
  - 无深度数据 → 回退到 2D 信号（对指和轮替纯 2D，握拳使用关节角度）
  - 画面中非手物体（脚/膝盖等）被误检 → 依靠信号防抖与 handedness 稳定性过滤

## 融合约束

- 能否独立解释：是，每个任务×每侧独立评分
- 与其他模块的时间对齐要求：无
- 缺失输入时的行为：`INCOMPLETE` 状态 + score=0 + 警告信息
- 是否允许重算：是（纯 Python，无状态）
- 是否需要人工复核：建议，MDS-UPDRS 评分供临床参考

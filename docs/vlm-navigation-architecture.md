# 基于 Gemma4 E4B 的高层 VLM 具身导航架构与接口设计

撰写日期：2026-11-30（2026-12-02 完成代码实现与端到端闭环验证）。状态：**已实现并通过单元测试与 E2E 联调，待实车路测**。本文档严格对齐本仓库现有的 `fast_livo2`、`go2_slam_backend`、`go2_semantic_map`、`go2_terrain_planner`、`scan_planner` 以及 `chaos_agent` / `chaos_skill` / `chaos_runtime` 控制租约体系，定义一套同时兼容**本机 Orin INT4 部署**与**局域网/边缘算力推理**的 1–2 Hz 高层视觉语言导航系统。

---

## 1. 目标、硬约束与实测硬件几何基线

### 1.1 系统定位

构建“慢速语义推理（1–2 Hz）+ 快速几何避障与闭环控制（10–100 Hz）+ 确定性租约安全仲裁”的三层具身导航架构：

```text
指令 / 语音 (ASR 文本 / MQTT 任务下发)
   ↓
高层 VLM 规划层（Gemma4 E4B，1–2 Hz，统一 OpenAI 兼容视觉接口）
   输入: 去畸变前视 RGB 关键帧 + 指令 + 拓扑/3D语义记忆摘要 + 360° 激光自由扇区摘要
   输出: 严格受限 JSON / ToolCall {waypoint:[x,y,yaw] in base_horiz(t_img), stop, hold, done, reason}
   ↓
安全校验与位姿时间同步器（确定性 C++ 门控）
   t_img 曝光时刻 SE(3) 插值 → 水平系提升 (odom/map) → 四级校验（时效/限幅/碰撞回退/地形可达性）
   ↓
vlm_navigator_node → SkillIntent → chaos_skill（租约生命周期 + 枢纽状态机 + 同源流式子目标更新 + 急停抢占）
   ↓
chaos_skill::ServerPorts + Executor::run_navigate_waypoint（无冲突规划桥）
   ├─ 全局/地形层: go2_terrain_planner (/goal_pose → 2.5D 高程校验 → /initial_path in odom)
   └─ 局部/轨迹层: scan_planner (navi_mode=3, 10m 滑窗占据图 + B样条重规划 → /planner/cmd_vel)
   ↓
chaos_sdk::Robot::velocity() → chaos_runtime（VelocityCommand 租约校验 + 0.25s TTL + Stop 屏障）→ go2_driver (unitree_sdk2)
   ↓
Unitree Go2 运动控制器（底层已有 RL Locomotion）
```

### 1.2 本机实测硬件与网络红线（2026-11-30 核验）

| 维度 | 当前仓库与本机实测基线 | 对 VLM 导航架构的刚性约束 |
|---|---|---|
| **计算平台与内存** | Jetson Orin（aarch64, CUDA 13.2, TRT 10.16），**15 GiB 统一内存**（空载可用约 11 GiB） | 严禁开启 Swap 抖动（须配 `MemorySwapMax=0`）；机载跑 Gemma4 E4B 必须用 INT4/Q4 量化并限制上下文与并发视觉模型 |
| **机器狗内网物理层** | `enxec9a0c146641`（`192.168.123.222`）为 **100 Mb/s 半双工**（见 [start_full_livo_stack.sh](../scripts/start_full_livo_stack.sh#L24-L30)） | **绝对红线**：ROS 2 DDS 必须锁在 `lo`（`ROS_DOMAIN_ID=87`）；远端 VLM HTTP 流量**严禁**走 `192.168.123.0/24`，必须走独立 Wi-Fi / 千兆外网口，否则引发 CSMA/CD 冲突导致 Mid-360 丢包 85% |
| **前视相机视场与安装角** | 海康 `MV-CS050-10GC`（`1224×1024`, `fx=1831.53`），见 [camera_go2_front.yaml](../src/fast_livo2/config/camera_go2_front.yaml) 与 [go2_mid360.yaml](../src/fast_livo2/config/go2_mid360.yaml#L31-L34) | **关键几何事实**：实测水平视场仅 **$\text{HFOV} = 37.0^\circ$**（$\pm 18.5^\circ$），垂直视场 **$\text{VFOV} = 31.2^\circ$**，且相机光轴相对水平面**上仰 $+25.0^\circ$**（下边缘仰角约 $+9.8^\circ$） |
| **控制权唯一入口** | `chaos_skill` 为基础能力唯一汇聚点，`chaos_runtime` 维护唯一控制租约（见 [agent-skill-layer.md](agent-skill-layer.md)） | VLM 规划节点**不得**绕过 `chaos_runtime` 直接向底层驱动裸发 `/cmd_vel`；所有运动必须受租约与 `motion.stop` 急停屏障管辖 |

> [!IMPORTANT]
> **前视相机几何盲区揭示（核心工程发现）**：
> 由 [go2_mid360.yaml](../src/fast_livo2/config/go2_mid360.yaml#L31-L34) 的标定矩阵 `Rcl` 与 [camera_go2_front.yaml](../src/fast_livo2/config/camera_go2_front.yaml) 的焦距 `fx=1831.5` 计算可知：为了适应 Go2 仅约 `0.35 m` 的机身高度并看清门框、桌面、楼梯与标志物，前视相机采用**窄角镜头（37° HFOV）且上仰 25° 安装**。这意味着：
> 1. **平地近处地面（`z_base = -0.35 m`）及 `< 0.4 m` 的低矮障碍物完全处于相机下边缘盲区之外**；
> 2. **左右侧走廊（`> ±18.5°`）不在单帧图像内**。
>
> 因此，**绝不能仅靠单张 RGB 让 VLM 判断脚下可通行性或做大角度盲转**——必须在输入端注入 **Mid-360 360° 激光自由扇区摘要** 辅助决策，并在输出端由 **`scan_planner` + `go2_terrain_planner` 基于 3D 激光点云做硬碰撞与高程安全兜底**。

---

## 2. 现有代码库缺口梳理与衔接方案

对照现有代码实现，打通上述链路需精准补齐以下 **4 个工程缺口**：

| 编号 | 现状代码位置 | 当前缺口 | 本文架构解决方案 |
|---|---|---|---|
| **G1** | [chaos_agent/src/agent_loop.cpp](../src/chaos_agent/src/agent_loop.cpp#L679-L755) | `LlamaClient` 已预留 OpenAI `content` 数组能力，但 `AgentLoop::build_user_content()` 仅构造纯文本状态 JSON，未接入同步图像、拓扑记忆与 `1–2 Hz` 视觉重规划节拍 | 新增多模态观测组装器，支持 `image_url`（Base64 JPEG）+ 拓扑摘要 + 激光扇区摘要，并将视觉导航周期可配置为 `0.5–1.0 s` |
| **G2** | [chaos_skill/src/executor.cpp](../src/chaos_skill/src/executor.cpp#L417-L422) | `Executor::execute()` 在技能执行中对除 `"stop"` 外的任何新意图一律返回 `skill.busy`。若每 `0.5–1.0 s` 先 `stop` 再发新 `navigate_to`，机器狗会每半秒急刹停顿一次 | 为技能词表与 `Executor` 增加**同源流式子目标更新（In-flight Goal Update）**：同一 `source` 在 `navigating` 状态下发新的 `navigate_waypoint` 时，复用当前控制租约原地平滑刷新目标点，无需释放/重申租约，也不打断底层控制器连续性 |
| **G3** | [unitree_go2/v1/model.yaml](../src/chaos_assets/models/unitree_go2/v1/model.yaml#L24) | Go2 的 `mock` 后端声明了 `navigation.pose`，但 **`real` 后端仅声明 `[state, motion.velocity, motion.stop]`**，未将 `NavigatePose.action` 接到 `go2_terrain_planner` + `scan_planner` | 新增 `go2_nav_action_server` 节点：对上实现 `NavigatePose.action`（支持目标热更新与取消），对中发布 `/goal_pose` 并监听规划状态，对下把 `scan_planner` 产出的速度包装为带 `lease_token` 的 `VelocityCommand` 送入 `chaos_runtime` |
| **G4** | [go2_bringup/config/scan_planner.yaml](../src/go2_bringup/config/scan_planner.yaml#L69) vs [unitree_go2/v1/model.yaml](../src/chaos_assets/models/unitree_go2/v1/model.yaml#L8-L9) | `scan_planner.yaml` 默认 `max_vel: 0.75 m/s`，而 `unitree_go2/v1/model.yaml` 限幅为 `linear_mps: 0.3, angular_rps: 0.5`，不一致会导致 `chaos_runtime` 拒绝超限速度命令而非截断（`validateVelocity` 抛错） | 统一参数单一真值：联调初期将 `scan_planner` / `closed_loop_controller` 限速对齐至 `<= 0.30 m/s, 0.50 rad/s`（或在验证安全后同步上调型号配置），并在 `go2_nav_action_server` 出口加饱和保护 |

---

## 3. 系统总体架构与数据流图

```mermaid
flowchart TB
    subgraph Input["1. 指令与多源感知接入"]
        VOICE["指令 / 语音入口<br/>(/vlm_nav/instruction 或 MQTT task)"]
        CAM["前视相机去畸变关键帧<br/>/camera_front/image_raw (1224x1024 -> 640x536)"]
        LIVO["FAST-LIVO2 + SLAM Backend<br/>/aft_mapped_to_init + /cloud_registered + TF(map->odom)"]
        SEM["3D 语义场景图与拓扑记忆<br/>go2_semantic_map (物体节点 + 历史轨迹面包屑)"]
    end

    subgraph VLM["2. 高层 VLM 推理层（1-2 Hz，双后端兼容）"]
        SYNC["曝光时刻对齐器<br/>RingBuffer SLERP @ t_img (|dt|<=25ms)<br/>+ 360° 激光扇区自由度提取 + 视觉刻度投影"]
        PROMPT["多模态 Prompt 构造器<br/>[RGB JPEG(t_img) + 指令 + 拓扑摘要 + 激光扇区]"]
        ENGINE["OpenAI 兼容视觉推理后端<br/>Mode A: 边缘/局域网 vLLM / llama-server<br/>Mode B: 本机 Orin INT4 llama-server (Gemma4 E4B)"]
    end

    subgraph Gate["3. 确定性安全校验门控（C++）"]
        L0["L0 时效与急停分流<br/>stop=true 立即直通; t_now - t_img > 1.5s 丢弃"]
        XFORM["水平系位姿提升<br/>waypoint in base_horiz(t_img) -> odom / map"]
        SAFE["L1-L3 几何与地形安全门控<br/>L1: 视距限幅 (r<=3.5m)<br/>L2: 3D占据碰撞射线回退<br/>L3: 2.5D台阶高程与落脚点校验"]
    end

    subgraph Arbitrate["4. 智能体与技能控制仲裁层"]
        AGENT["chaos_agent<br/>发布 SkillIntent (navigate_waypoint / stop / hold)"]
        SKILL["chaos_skill (Executor + IntentIngress)<br/>枢纽状态机 + 租约续期 + 同源子目标热更新"]
        BRIDGE["go2_nav_action_server<br/>NavigatePose.action <-> 规划器桥 + 租约速度转发"]
    end

    subgraph PlanCtrl["5. 全局/局部规划与底层运动控制"]
        TERRAIN["go2_terrain_planner<br/>/goal_pose -> 2.5D 高程 A* -> /initial_path (odom)"]
        SCAN["scan_planner + closed_loop_controller<br/>navi_mode=3 -> B样条局部避障 -> /planner/cmd_vel"]
        RUNTIME["chaos_runtime + go2_driver (unitree_sdk2)<br/>VelocityCommand (0.3s TTL) -> DriverVelocityCommand -> RL Locomotion"]
    end

    VOICE & CAM & LIVO & SEM --> SYNC --> PROMPT --> ENGINE
    ENGINE --> L0
    L0 -- "stop=true" --> AGENT
    L0 -- "waypoint" --> XFORM --> SAFE --> AGENT
    AGENT --> SKILL --> BRIDGE
    BRIDGE -- "/goal_pose" --> TERRAIN -- "/initial_path" --> SCAN
    SCAN -- "/planner/cmd_vel" --> BRIDGE -- "VelocityCommand (lease)" --> RUNTIME
```

---

## 4. 坐标系约定与 `t_img` 位姿时间同步数学

### 4.1 为什么严禁用 `base_link(t_now)` 或瞬时俯仰系

1. **推理延迟引起的位姿漂移**：在 `1–2 Hz` 节拍下，从相机曝光时刻 $t_{\text{img}}$ 到收到 VLM 输出时刻 $t_{\text{out}}$，端到端耗时 $\Delta t = t_{\text{out}} - t_{\text{img}} \approx 400\text{–}1000\,\text{ms}$。若狗以 $0.3\text{–}0.6\,\text{m/s}$ 行走并以 $0.4\,\text{rad/s}$ 转向，期间机身已平移 **$0.15\text{–}0.60\,\text{m}$**、偏航变化 **$11^\circ\text{–}23^\circ$**。若把 VLM 基于 $t_{\text{img}}$ 画面判断出的走廊中心航点叠加到 $t_{\text{now}}$ 位姿上，航点将直接横向扎进走廊墙壁。
2. **机身俯仰/横滚引起的高度穿地陷阱**：`fast_livo2` 输出的 `base_link`（Mid-360 IMU 系）在四足迈步抖动或上下坡时存在瞬时俯仰角 $\theta$ 与横滚角 $\phi$。VLM 输出的 `waypoint: [x, y, yaw]` 表达的是**水平地面投影语义**（向前 $x\,\text{m}$、向左 $y\,\text{m}$、水平转向 $\Delta\psi\,\text{rad}$）。若直接乘上带 $8^\circ$ 俯仰的 6-DoF $T_{\text{odom}\leftarrow\text{base\_link}}(t_{\text{img}})$，$3\,\text{m}$ 远处的航点会产生 $3 \sin 8^\circ \approx 0.42\,\text{m}$ 的垂直误差。

### 4.2 重力对齐水平机体坐标系 `base_horiz(t_img)` 与精确变换链

定义时刻 $t$ 的**重力对齐水平机体坐标系** `base_horiz(t)`：
- **原点**：取机器狗躯干中心 `trunk(t)` 在 `odom` 系的水平位置 $(p_x(t), p_y(t))$ 与高度 $p_z(t)$（由 [go2_sensors.urdf](../src/go2_bringup/urdf/go2_sensors.urdf) 知 `base_link` 在 `trunk` 上方固定偏移，对齐 `scan_planner` 的 `/body_pose`）；
- **姿态**：保留 `base_link(t)` 在 `odom` 系下的偏航角 $\psi(t)$，强制令 $\text{roll}=0,\ \text{pitch}=0$（因 `fast_livo2` 初始化已由 IMU 重力对齐，`odom` 的 $+Z$ 轴即严格铅垂向上）。

**完整同步与坐标提升步骤**：

1. **环形缓冲插值**：维护最近 `5.0 s`（50–100 帧）的 `/body_pose`（或 `/aft_mapped_to_init` 扣除 `trunk->base_link` 外参）位姿队列。当抽取曝光时间戳为 $t_{\text{img}}$（已由 `trigger_pair_node` 硬件触发对齐 PTP 时钟，见 [start_full_livo_stack.sh](../scripts/start_full_livo_stack.sh#L95-L105)）的关键帧时，在相邻两帧 $[t_0, t_1]$ 间做平移线性插值与四元数 `SLERP`：
   $$T_{\text{odom} \leftarrow \text{body}}(t_{\text{img}}) = \text{Interp}\big(T(t_0), T(t_1), \frac{t_{\text{img}} - t_0}{t_1 - t_0}\big), \quad \text{要求 } \min(|t_{\text{img}}-t_0|, |t_1-t_{\text{img}}|) \le 25\,\text{ms}$$
   并在送入 VLM 时将 `(frame_seq, t_img, p_x, p_y, p_z, psi)` 随请求上下文一并锁存（**禁止把位姿往返交给 LLM 再抄写回来**）。

2. **提升至 `odom` 系**：收到对应 `frame_seq` 的 VLM 输出 $\mathbf{w}_{\text{vlm}} = [x_{\text{vlm}}, y_{\text{vlm}}, \Delta\psi_{\text{vlm}}]^T$ 后，使用锁存的 $(p_x(t_{\text{img}}), p_y(t_{\text{img}}), p_z(t_{\text{img}}), \psi(t_{\text{img}}))$ 计算：
   $$\begin{bmatrix} X_{\text{odom}} \\ Y_{\text{odom}} \end{bmatrix} = \begin{bmatrix} p_x(t_{\text{img}}) \\ p_y(t_{\text{img}}) \end{bmatrix} + \begin{bmatrix} \cos\psi(t_{\text{img}}) & -\sin\psi(t_{\text{img}}) \\ \sin\psi(t_{\text{img}}) & \cos\psi(t_{\text{img}}) \end{bmatrix} \begin{bmatrix} x_{\text{vlm}} \\ y_{\text{vlm}} \end{bmatrix}$$
   $$Z_{\text{odom}} = p_z(t_{\text{img}}), \qquad \psi_{\text{odom}} = \text{wrap}_{[-\pi, \pi]}\big(\psi(t_{\text{img}}) + \Delta\psi_{\text{vlm}}\big)$$

3. **提升至全局 `map` 系（供 `go2_terrain_planner` 抗回环漂移）**：
   查询最新 `TF(map <- odom)`，得 $\mathbf{p}_{\text{map}} = T_{\text{map} \leftarrow \text{odom}}(t_{\text{now}}) \cdot \mathbf{p}_{\text{odom}}$。由于 `go2_terrain_planner` 支持接收 `map` 或 `odom` 系 `/goal_pose` 并在闭环修正后每 `1.0 s` 自动刷新 `odom` 系的 `/initial_path`（见 [terrain_planner.yaml](../src/go2_terrain_planner/config/terrain_planner.yaml#L9-L11)），航点一旦锚定在世界系，即便机器狗在推理期间已经向前走了 `0.5 m`，规划器也会平滑追踪该世界点而无滞后偏移。

---

## 5. 高层 VLM（Gemma4 E4B）输入/输出契约与视觉锚定

### 5.1 输入四元组设计（控制在 ~600 Input Tokens 以内保 1–2 Hz）

为兼顾推理速度与空间几何准确度，单次请求输入严格压缩并结构化为以下 4 部分：

1. **前视去畸变 + 视觉锚定关键帧（`640×536` JPEG，Quality 80，约 `45–65 KB`）**：
   - 先用预计算的 `cv2.remap`（基于 [camera_go2_front.yaml](../src/fast_livo2/config/camera_go2_front.yaml)）对 `1224×1024` 原图去畸变并等比缩放至 `640×536`（控制 Gemma4 视觉编码器 Patch Token 数在 `~256` 左右，避免高分辨率 Tiling 将首字延迟拉长 3–4 倍）。
   - **半高面视觉刻度投影（Visual Metric Grounding）**：因地面在相机下盲区外，选取机身水平系高度 $z_{\text{horiz}} = +0.45\,\text{m}$（约门把手下沿/椅背高度，恰落在图像下半部 $v \in [320, 500]$），利用标定外参 `Rcl/Pcl` 将前方自由空间中的候选参考点（如 $x \in \{1.5, 2.5, 3.5\}\,\text{m},\ y \in \{-0.5, 0.0, +0.5\}\,\text{m}$ 中无激光障碍的点）绘制为半透明小圆点与距离标签（如 `(2.5, 0.0)`），彻底消除单目 VLM 的尺度幻觉。

2. **用户任务指令（`instruction`）**：
   - 来自文本话题 `/vlm_nav/instruction`、MQTT 任务载荷或语音 ASR 转写结果（如 `"穿过走廊，在左手边第一扇开着的门前停下"`）。

3. **360° 激光自由扇区摘要（弥补 37° 窄视场与近地盲区，约 `80 Tokens`）**：
   - 从当前 `/cloud_registered`（已裁除狗身）提取 `base_horiz(t_img)` 周围高度 $z \in [-0.15, +0.60]\,\text{m}$ 的点云，按 $30^\circ$ 划分为 12 个方位扇区（`0°` 正前，`+30°/+60°/+90°` 左侧，`-30°/-60°/-90°` 右侧，`180°` 正后），统计每个扇区 `5.0 m` 内的无障碍最大畅通距离，压缩为紧凑单行文本：
     ```text
     lidar_clearance_m: {front_0: 4.8, left_30: 2.1, left_60: 1.1, left_90: 4.5(open_side), right_-30: 1.9, right_-60: 0.9, right_-90: 0.8, back_180: 5.0}
     ```
   - 当左/右侧出现 `4.5 m` 敞开路口而 `37°` 前视画面尚未看到时，VLM 可据此结合拓扑记忆发出原地转向观察航点 `[0.2, 0.0, +1.2]`。

4. **拓扑与 3D 语义记忆摘要（对接 `go2_semantic_map`，约 `150 Tokens`）**：
   - **语义路标子图**：从 [scene_graph.py](../src/go2_semantic_map/go2_semantic_map/core/scene_graph.py) 检索与当前任务词表相关及半径 `12 m` 内的已确认 `SemanticObject` / `SemanticStructure`，实时换算为相对 `base_horiz(t_img)` 的极坐标/直角坐标摘要（最多保留 Top-8 节点）：
     ```json
     [
       {"id": "obj_04", "label": "door", "rel_xy": [3.2, 0.9], "bearing_deg": 16, "seen_ago_s": 1.2},
       {"id": "obj_01", "label": "fire_extinguisher", "rel_xy": [-1.8, -0.6], "bearing_deg": -162, "visited": true}
     ]
     ```
   - **防震荡历史面包屑（Breadcrumb Memory）**：记录最近 $K=6$ 个已路过位置在当前 `base_horiz(t_img)` 下的相对坐标与最近 3 次决策历史（`last_decisions`），防止 VLM 在长走廊或死胡同内来回摇摆。

### 5.2 输出 JSON 契约（含结构化解码约束）

为无缝映射至 `chaos_skill` 的词表机制，VLM 输出采用严格 JSON Schema（通过 OpenAI 兼容接口的 `response_format: {"type": "json_schema", ...}` 或 `llama-server` GBNF 语法强制约束，保证 **100% 合法 JSON 且输出控制在 `<= 64 Tokens`**）：

```json
{
  "waypoint": [2.2, 0.0, 0.0],
  "stop": false,
  "hold": false,
  "done": false,
  "reason": "corridor ahead clear to 4.8m; advancing toward open door on left"
}
```

字段语义与优先级矩阵（由状态机确定性解释，不依赖模型自觉）：

| 字段 | 类型与单位 | 确定性执行映射（映射至 `chaos_skill`） |
|---|---|---|
| `stop` | `bool` | **最高优先级**。若为 `true`（发现突发危险、行人横穿或收到停止指令），忽略 `waypoint`，立即发送 `SkillIntent(token="stop")` 抢占取消在途导航并触发零速屏障 |
| `done` | `bool` | 次高优先级。若为 `true`（已到达目标并完成对齐），发送 `stop` 收尾（若仍有残余运动）并将任务状态置为 `completed`，停止周期推理直至新指令到达 |
| `hold` | `bool` | 若为 `true`（视野短暂遮挡需原地等待观察），发送 `SkillIntent(token="hold")` |
| `waypoint` | `[x, y, yaw]` | 相对 **`base_horiz(t_img)`** 的短期局部航点：$x \in [-0.4, 3.5]\,\text{m}$（前正后负），$y \in [-2.0, 2.0]\,\text{m}$（左正右负），$\text{yaw} \in [-\pi, \pi]\,\text{rad}$（逆时针为正）。当 `stop=false && done=false && hold=false` 时进入 §6 四级安全门控后下发 `SkillIntent(token="navigate_waypoint")` |
| `reason` | `string`（`<= 120` 字符） | 简短决策依据，写入 ROS 诊断日志、Web 可视化面板及下一帧滚动记忆摘要（置放于末尾或极短字段，避免长思维链拖慢延迟） |

> [!TIP]
> **思考模式（Thinking Mode）控制**：Gemma4 系列支持推理思考，但在 `1–2 Hz` 具身闭环中，开放长思考链会消耗数百 Output Tokens 导致延迟飙升至 `3–5 s`。调用请求必须显式关闭长思考（设置低 `max_tokens: 96`、`temperature: 0.1` 及系统提示词约束单句 `reason`），仅在任务失败重规划（Stuck Recovery）时按需放宽。

---

## 6. 四级确定性安全校验门控（Safety Gate）

任何大模型输出均视为**不可信建议（Untrusted Proposal）**，在进入 `chaos_agent` 发布 `SkillIntent` 前，必须顺序通过以下纯 C++ 确定性门控（耗时 `< 2 ms`）：

### L0：时效性、数值合法性与急停快速通道
- 若 `stop == true`：**跳过后续全部几何校验与时间戳年龄检查**，立即签发 `SkillIntent(token="stop")`。
- 检查 `waypoint` 三元组有限性（拒绝 `NaN` / `Inf`）。
- 计算端到端年龄 $\tau = t_{\text{now}} - t_{\text{img}}$：若 $\tau > \tau_{\text{max}}$（默认 `1.5 s`，如远端 Wi-Fi 抖动），丢弃本次 `waypoint`（日志记 `vlm_gate.stale_frame`），维持上一有效轨迹或超时转入 `hold`。

### L1：运动学与局部规划视距限幅（Horizon & Kinematic Clamp）
- 对齐 [scan_planner.yaml](../src/go2_bringup/config/scan_planner.yaml#L10) 的 `planning_horizon: 3.5 m`：
  - 若 $r = \sqrt{x_{\text{vlm}}^2 + y_{\text{vlm}}^2} > R_{\max}$（默认 `3.2 m`，留 `0.3 m` 滑窗边界余量），保持方向角不变按比例缩回：
    $$(x', y') = \frac{R_{\max}}{r}(x_{\text{vlm}}, y_{\text{vlm}})$$
  - 限制盲退距离：$x' \ge -0.30\,\text{m}$（因后方无相机，禁止 VLM 要求长距离倒车；需后退掉头时强制拆解为原地转向 `[0, 0, ±2.5]` + 前进）。
  - 偏航角归一化至 $[-\pi, \pi]$；若 $r < 0.15\,\text{m}$ 且 $|\Delta\psi| \ge 0.20\,\text{rad}$，标记为**原地转向观察子目标（Pure-Rotation Subgoal）**。

### L2：3D 实时点云碰撞检测与视线回退（Ray-Pullback）
- 按 §4.2 公式将 $(x', y', \Delta\psi)$ 变换至 `odom` 系候选点 $\mathbf{g}_{\text{odom}}$。
- 在最近滑窗 `/cloud_registered`（高度截取相对地面 $[+0.08\,\text{m}, +0.55\,\text{m}]$，避开平地噪点与高悬天花板）构建局部 2D 距离查询：
  - 安全膨胀半径取 $r_{\text{safe}} = 0.35\,\text{m}$（对齐 `scan_planner` 的 `double_cylinder_radius: 0.25 m` + `0.10 m` 余量）。
  - **视线回退（Ray-Pullback）**：若 $\mathbf{g}_{\text{odom}}$ 周围 $r_{\text{safe}}$ 内存在障碍点（例如 VLM 把航点打进了门后或墙面内 `0.3 m`），不要直接报错丢弃，而是沿 $\mathbf{p}(t_{\text{img}}) \to \mathbf{g}_{\text{odom}}$ 连线以 $\Delta s = 0.10\,\text{m}$ 向机器人方向回退，选取距离终点最近且满足 $d_{\text{obs}} > r_{\text{safe}}$ 的自由空间点 $\mathbf{g}^*_{\text{odom}}$。
  - 若回退至距离当前机身 `< 0.30 m` 仍无自由点（且非纯转向指令），拒绝该航点并回报 `gate.blocked` 供下一帧重决策。

### L3：2.5D 地形高程与防跌落可达性校验（Terrain & Cliff Check）
- 订阅 `go2_terrain_planner` 发布的 `/terrain/elevation`（或复用其栅格判据，见 [terrain_planner.yaml](../src/go2_terrain_planner/config/terrain_planner.yaml#L20-L31)）：
  - 检查 $\mathbf{g}^*_{\text{map}}$ 落脚格及 `footprint_radius = 0.22 m` 邻域：
    1. 相邻格高差 $\Delta h \le \text{max\_step\_height}\ (0.16\,\text{m})$；
    2. **防悬崖/负障碍跌落**：若目标距离 $\le 2.5\,\text{m}$（Mid-360 地面线束应覆盖区）但高程格落差超过 `max_stance_drop (0.80 m)`，判定为下沉台阶井或悬崖边缘，拒绝前进。

---

## 7. 融入 `chaos_agent` + `chaos_skill` + `chaos_runtime` 租约体系

本设计**不另起炉灶绕开控制层**，而是以最小侵入方式扩展现有三层契约：

### 7.1 技能词表扩展（`go2_vlm_vocabulary.json`）

在现有 [demo_vocabulary.json](../src/chaos_skill/config/demo_vocabulary.json) 基础上，为 Go2 定义支持滚动导航的专属词表：

- **`hub_states`**: `["idle", "navigating", "failed"]`
- **核心技能集合**：
  1. `navigate_waypoint`（`capability: "navigation"`, `needs_lease: true`, `entry_hub: "idle"`, `exit_hub: "idle"`, 新增声明 **`"allow_inflight_update": true`**）：
     - 参数：`{"x": number, "y": number, "yaw": number, "frame_id": "map"|"odom"}`（经安全门控转换后的世界系安全航点）。
     - 行为：首次从 `idle` 发起时申请 `chaos_runtime` 租约并启动 `NavigatePose` Action；当该技能仍在执行且**同一 `source`（如 `agent:dog_001`）**在 `1–2 Hz` 下再次发来 `navigate_waypoint` 时，`IntentIngress` 与 `Executor` **不返回 `skill.busy`**，而是调用新增的 `Executor::update_active_goal(arguments)` 将新目标无缝热更新给底层 `go2_nav_action_server`，同时保持当前租约每 `3 s` 正常续期（`kLeaseRenewAfter`）！
  2. `stop`（`capability: "motion"`, `needs_lease: true`, `any_entry_hub: true`, `exit_hub: "idle"`）：
     - 保持现有抢占语义：无论当前是否正在执行 `navigate_waypoint`，立即置位 `cancel_requested_`，调用 `run_stop_motion()` 下发零速屏障，并取消底层规划器。
  3. `hold` / `observe` / `announce`：与现有词表完全一致。

### 7.2 补齐实机导航闭环：`chaos_skill::ServerPorts` 规划器速度流桥接

由于 `chaos_runtime`（`RobotRuntimeNode`）已固定占用 `<ns>/navigation/to_pose` Action 端点，且在 Action 激活期间会互斥拒绝 `motion/velocity` 速度流，因此本实现将规划器桥接直接内聚于 `chaos_skill`（`ServerPorts` + `Executor::run_navigate_waypoint`），完美契合 `unitree_go2` 实机后端现有的 `[state, motion.velocity, motion.stop]` 能力集：

```text
vlm_navigator_node
   │  SkillIntent: /robots/dog_001/skill_intent (token="navigate_waypoint" | "stop" | "hold")
   ▼
chaos_skill_server (IntentIngress + Executor + ServerPorts)
   ├── 1. 首次 Goal 申请租约 (acquire) / 同 source 后续 Goal 调 try_update_inflight 热更新
   │      → ServerPorts 发布 /goal_pose (PoseStamped, map/odom)
   │        ↓
   │      go2_terrain_planner → /initial_path (odom) → scan_planner → closed_loop_controller
   │        ↓
   ├── 2. 订阅 closed_loop_controller 输出的 /planner/cmd_vel (Twist, 50 Hz)
   │      Executor 以 20 Hz 按 model.yaml (0.30 m/s, 0.50 rad/s) 径向限幅后调用:
   │        robot_->velocity(vx, vy, 0.0, wz, 0.25)
   │      发布至 /robots/dog_001/motion/velocity (由 chaos_runtime 校验租约并转发给 go2_driver)
   │
   ├── 3. 终态判定与租约续期:
   │      - 每 3.0s 自动调用 renew_lease()，子目标热更新不断租约
   │      - 成功抵达: 距最新目标水平误差 <= 0.25m 且 |dyaw| <= 0.20 rad 持续 3 拍 → SUCCEEDED
   └── 4. 取消/急停联动:
          收到 SkillIntent(token="stop") → 发布空 /initial_path 停规划器 + 调 motion/stop 零速屏障
```

**这一设计的三大优势**：
1. **远端操作员无条件优先**：一旦远端操作员通过 `chaos_mqtt` 调用 `motion.stop` 或抢占控制租约，`chaos_runtime` 会立即拒绝旧租约的速度流并向 `go2_driver` 写入零速屏障；
2. **断链硬保护（Dead-man Switch）**：`VelocityCommand` 有效期仅 `0.25 s`，无论 VLM 崩溃、规划器失鲜还是进程退出，`go2_driver` 在 `0.30 s` 内按 `CLOCK_MONOTONIC` 硬件单调时钟自动归零停止；
3. **无顿挫连续行走**：1–2 Hz 滚动更新 `/goal_pose` 时，`go2_terrain_planner` 与 `scan_planner` 在已有速度状态上在线重拟合 B 样条轨迹，Unitree RL 控制器接收到的是平滑连续的速度流。

---

## 8. 双后端部署方案与 Jetson Orin 15 GiB 内存预算

### 8.1 统一推理客户端接口

扩展 [chaos_agent/include/chaos_agent/llama_client.hpp](../src/chaos_agent/include/chaos_agent/llama_client.hpp)（或封装 `VlmClient`），统一走标准 OpenAI `/v1/chat/completions` 协议，仅靠配置 `endpoint` 与 `model` 即可切换：

| 配置项 | 模式 A：局域网 / 边缘服务器推理（推荐高帧率） | 模式 B：纯机载 Orin 15 GiB 独立运行 |
|---|---|---|
| **服务端引擎** | `vLLM` 或 `llama-server`（RTX 4090 / 边缘工作站） | Orin 本机 `llama.cpp`（`llama-server`，CUDA 13.2 编译） |
| **模型权重** | `google/gemma-4-E4B-it`（BF16 / FP8） | `gemma-4-E4B-it-Q4_K_M.gguf`（~3.1 GiB）+ `mmproj-f16.gguf`（~0.7 GiB） |
| **`endpoint` 配置** | `http://<edge_ip>:8000`（**强制绑定 Wi-Fi / 外网路由**） | `http://127.0.0.1:8081`（走 `lo` 环回，零网络抖动） |
| **关键启动参数** | `--max-model-len 4096 --limit-mm-per-prompt image=1` | `-ngl 99 -c 2048 -ub 256 -ctk q8_0 -ctv q8_0 --parallel 1` |
| **单帧推理耗时** | **`180–350 ms`**（稳跑 **2.0 Hz**） | **`650–1100 ms`**（稳跑 **0.9–1.5 Hz**） |

### 8.2 Jetson Orin 15 GiB 统一内存逐项账本

> [!WARNING]
> Orin 的 CPU 与 GPU 共享同一块 **15.0 GiB** 物理内存。必须通过 `systemd-run --user --scope -p MemoryMax=... -p MemorySwapMax=0` 为 AI 推理进程加硬上限，确保任何情况下留出 **$\ge 2.5\,\text{GiB}$** 安全余量，绝不允许 Linux OOM Killer 杀死 `fast_livo2`、`chaos_runtime` 或 `go2_driver`。

| 进程 / 子系统 | 模式 A（远端/边缘 VLM） | 模式 B（纯机载 Gemma4 E4B INT4） | 备注 |
|---|---|---|---|
| Ubuntu 系统 + ROS 2 守护与 DDS | `1.8 GiB` | `1.8 GiB` | 含基础系统缓存 |
| 传感器驱动（Livox + 海康 Aravis + Trigger） | `0.5 GiB` | `0.5 GiB` | 10 Hz 采集 |
| `fast_livo2` + `go2_slam_backend` | `1.4 GiB` | `1.4 GiB` | LIO/LIVO + 关键帧闭环 |
| `go2_terrain_planner` + `scan_planner` | `0.5 GiB` | `0.5 GiB` | 2.5D 高程图 + 10m 3D 局部占据图 |
| `chaos_runtime` + `chaos_skill` + `chaos_agent` + `go2_nav_action_server` | `0.3 GiB` | `0.3 GiB` | 纯 C++ 节点，极轻量 |
| `go2_semantic_map`（拓扑/语义记忆） | `1.8 GiB`（可全开在线 TRT YOLOE + CLIP） | **`0.4 GiB`**（切换为**轻量记忆模式**：加载预建场景图 JSON + 纯 CPU 轨迹记忆；或仅跑 TRT YOLOE-11s FP16 `< 0.9 GiB`，不挂 PyTorch） | 机载模式下严禁同时常驻 PyTorch 与 LLM |
| 本机 `llama-server`（Gemma4 E4B Q4_K_M + mmproj + KV Cache） | `0.0 GiB` | **`4.8 GiB`**（`MemoryMax=5.5G, MemorySwapMax=0`） | `--ctx-size 2048` 单并发固定显存池 |
| **合计常驻占用** | **~6.3 GiB / 15.0 GiB** | **~9.7–10.2 GiB / 15.0 GiB** | 两种模式均留有 **4.8–8.7 GiB** 充足余量 |

---

## 9. 代码落地方案与目录规划

遵循本仓库模块化约定（不侵入 `fast_livo2` 与 `scan_planner` 算法内核），变更与新增文件收敛在以下位置：

```text
scripts/
└── start_gemma4_orin_server.sh            # Orin 15 GiB 量化 Gemma4 llama-server 启动器 (MemoryMax=5.5G, Swap=0)

src/
├── chaos_sdk/                             # [增量扩展] Robot::velocity 支持可选显式 lease_token
├── chaos_skill/                           # [增量扩展] 支持同源流式子目标热更新 + 外部规划器速度桥
│   ├── include/chaos_skill/vocabulary.hpp # SkillDef 增加 allow_inflight_update 布尔属性
│   ├── include/chaos_skill/server_ports.hpp # 桥接 /goal_pose, /planner/cmd_vel, /body_pose, /initial_path
│   ├── include/chaos_skill/executor.hpp   # try_update_inflight() + run_navigate_waypoint()
│   └── config/go2_vlm_vocabulary.json     # Go2 VLM 导航技能词表 (navigate_waypoint / stop / hold / observe)
│
├── chaos_agent/                           # [增量扩展] 支持多模态 image_url 数组与可配置模型/API Key
│   ├── include/chaos_agent/llama_client.hpp
│   └── src/llama_client.cpp
│
├── go2_bringup/
│   └── launch/stack.launch.py             # 增加 planner_cmd_vel_topic 参数便于接入 chaos_skill 门控
│
└── go2_vlm_nav/                           # [新增包] Go2 高层 VLM 导航、安全门控与数据飞轮包 (C++17)
    ├── package.xml
    ├── CMakeLists.txt
    ├── config/
    │   ├── vlm_nav.yaml                   # 推理 endpoint、频率(1-2Hz)、L0-L3 阈值、数据落盘配置
    │   └── prompts/system_gemma4_nav.txt  # Gemma4 E4B 专用简短导航 System Prompt (含 3-shot 示例)
    ├── include/go2_vlm_nav/
    │   ├── pose_sync_buffer.hpp           # SE(3) 环形缓冲 SLERP 插值与 base_horiz(t_img) 坐标变换
    │   ├── visual_grounding.hpp           # 图像去畸变缩放 + +15.6° 仰角刻度投影 + 360° 激光 12 扇区提取
    │   ├── safety_gate.hpp                # L0-L3 四级确定性安全校验（含视线回退 Ray-Pullback）
    │   ├── memory_summarizer.hpp          # 对接 go2_semantic_map 场景图 + 维护防震荡轨迹面包屑
    │   ├── dataset_recorder.hpp           # 零人工标注 1.5s 轨迹回填 SFT / DPO 数据飞轮记录器
    │   └── vlm_navigator_node.hpp
    ├── src/
    │   ├── pose_sync_buffer.cpp
    │   ├── visual_grounding.cpp
    │   ├── safety_gate.cpp
    │   ├── memory_summarizer.cpp
    │   ├── dataset_recorder.cpp
    │   ├── vlm_navigator_node.cpp         # 1-2 Hz 抽帧 -> VLM -> 安全门控 -> 发布 SkillIntent
    │   └── vlm_navigator_main.cpp
    ├── launch/
    │   └── vlm_nav.launch.py              # 一键拉起 chaos_skill_server + vlm_navigator_node
    └── test/
        ├── test_pose_sync_and_gate.cpp    # 俯仰同步、L0-L3 安全门控、真实标定投影与数据回填单测
        └── test_vlm_e2e_closed_loop.cpp   # 模拟 Gemma4 + VlmNavigator + Skill + Runtime 全链路闭环联调
```

---

## 10. 分阶段实施与验收判据

### Phase 1：控制闭环与流式技能层打通（不依赖 VLM，纯几何/Mock 验证）
1. 扩展 `chaos_skill` 支持 `allow_inflight_update: true`，编写单元测试验证连续 `2 Hz` 发送 `navigate_waypoint` 不触发 `skill.busy`、租约连续续期且 `stop` 可毫秒级抢占取消。
2. 实现 `go2_nav_action_server`，在仿真/Mock 环境（`chaos_bringup` + `scan_planner` simulator 或 bag 回放）打通：`SkillIntent(navigate_waypoint)` → `NavigatePose.action` → `/goal_pose` → `go2_terrain_planner` → `scan_planner` → `VelocityCommand`（带租约）→ `chaos_runtime`。
- **验收判据**：以 `2 Hz` 连续移动目标点时，`/robots/dog_001/cmd_vel` 输出连续平滑无归零顿挫；发送 `SkillIntent(token="stop")` 或远端 `motion.stop` 后 `<= 100 ms` 内速度归零。

### Phase 2：`t_img` 位姿同步、360° 扇区提取与四级安全门控
1. 实现 `pose_sync_buffer`、`visual_grounding` 与 `safety_gate`，读取 [go2_mid360.yaml](../src/fast_livo2/config/go2_mid360.yaml) 与 [camera_go2_front.yaml](../src/fast_livo2/config/camera_go2_front.yaml) 唯一外参真值。
2. 用实录 ROS 2 Bag 回放验证：故意注入 `(a)` 机身俯仰 `10°`、`(b)` 模拟 `800 ms` 推理延迟、`(c)` 打在墙体内部的恶意航点 `[4.5, 0.0, 0.0]`。
- **验收判据**：`(a)(b)` 下世界系航点落点误差 `< 0.05 m`；`(c)` 自动沿视线回退至墙前 `>= 0.35 m` 自由格并发布 RViz 调试 Marker（原始航点红球 vs 修正航点绿球）。

### Phase 3：Gemma4 E4B 双后端接入与拓扑记忆联调
1. 调通 `vlm_navigator_node` 对接远端 `vLLM` / `llama-server` 与本机 Orin `llama-server`（`Q4_K_M` GGUF + `mmproj`），验证 GBNF / JSON Schema 100% 结构化输出。
2. 接入 `go2_semantic_map` 场景图摘要与防震荡面包屑，在录制包与 Web 可视化界面进行闭环回放评估。
- **验收判据**：
  - 模式 A（远端）单步总延迟 `< 400 ms`（稳定 `2.0 Hz`）；模式 B（Orin 本机）单步总延迟 `< 1200 ms`（`>= 0.9 Hz`），整机内存峰值 `< 11.0 GiB` 且 `Swap = 0`；
  - 连续 200 帧推理 JSON 解析成功率 `100%`。

### Phase 4：Unitree Go2 实车安全联调
1. 低速档（`linear_mps: 0.30, angular_rps: 0.50`）实车测试：先测原地转向与急停（行人突然进入画面触发 `stop: true` 及遥控器/MQTT 急停接管），再测走廊直行、90° 拐弯与语义目标抵近停靠。
2. 核验 `enxec9a0c146641` 内网流量隔离，确认开启 VLM 导航期间 Mid-360 点云帧率稳定 `10.0 Hz` 零丢包。

---

## 11. 风险矩阵与兜底策略

| 风险场景 | 触发原因 | 系统级确定性兜底 |
|---|---|---|
| **近地矮障碍盲区碰撞** | 前视相机上仰 `25°`，看不到 `< 1.5 m` 地面小箱子/台阶 | L2/L3 门控与 `scan_planner` 均使用 Mid-360 3D 点云做碰撞与高程规划，即便 VLM 把航点压在矮箱上也会被回退或绕行 |
| **窄视场（37°）拐角丢失目标** | 拐弯或门口在左右侧视野外 | 输入注入 360° 激光 12 扇区开口提示 + `go2_semantic_map` 全向记忆；支持 `[0, 0, yaw]` 原地转头确认后再前进 |
| **VLM 推理卡死 / Wi-Fi 断连** | 远端网络波动或模型超时 | L0 丢弃 `> 1.5 s` 旧帧；若连续 `2.5 s` 无新有效响应自动下发 `hold`/`stop`；底层 `VelocityCommand` `0.25 s` TTL 到期硬停 |
| **走廊来回掉头震荡** | 无状态单帧 VLM 忘记刚从哪来 | Prompt 注入最近 6 个面包屑坐标与最近 3 次动作理由，并在安全门控对无故 `180°` 折返施加置信度滞回 |
| **本机 Orin 显存不足 OOM** | LLM 与视觉分割模型同时抢占统一内存 | 模式 B 下 `systemd` 限制 `llama-server` `MemoryMax=5.5G, MemorySwapMax=0`，并将语义地图切至零 PyTorch 轻量读取模式 |

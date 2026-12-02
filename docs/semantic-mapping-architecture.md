# 基于 FAST-LIVO2 的物体级 3D 语义地图与场景图架构设计

撰写日期：2026-11-30。状态：**架构设计，尚无实现**。本文不声明以下能力已可用；各阶段须通过对应验收判据后，方可进入下一阶段或上车启用。

---

## 1. 目标、范围与硬约束

### 1.1 目标

基于本仓库已部署的 `fast_livo2` + `go2_slam_backend` 建图链路，构建一套**离线原型与 Orin 在线实时共用核心**的**物体级 3D 语义地图 / 场景图（3D Semantic Scene Graph）**系统：

1. **双模式同源**：先在 Jetson Orin 上通过离线流程验证算法精度与端到端检索效果，再以极低改造成本切换为 Orin 在线实时 ROS 2 节点。
2. **混合语义词表**：
   - **固定类别**：覆盖基础结构与地形（地面、楼梯、墙面、门、走廊、草地、桌椅、人等），稳定、低延迟。
   - **开放词汇（Open-Vocabulary）**：支持动态增补目标词表及自然语言文本检索（如“灭火器”“红色工具箱”），为上层 LLM / `chaos_agent` 提供语义定位能力。
3. **面向智能体与导航**：产出带 3D 包围盒、中心点、类别、视觉嵌入特征、代表性截图及空间关系边的结构化场景图，并能换算出 `map` 坐标系下的安全导航接近点。

### 1.2 实测硬件与软件基线（2026-11-30 本机检查）

| 项目 | 当前基线 | 对架构的直接影响 |
|---|---|---|
| 计算平台 | Jetson Orin（aarch64），L4T R39.2.1 | ARM64 架构，PyTorch 需使用 Jetson / CUDA 对应 wheel |
| 统一内存 | **15 GiB**（CPU + GPU 共享，当前可用约 8.7 GiB） | **核心瓶颈**：离线需分阶段释放显存；在线模型常驻显存须压在 **1.8 GiB 以内** |
| CUDA / TRT | CUDA 13.2，`tensorrt 10.16.2.10`（系统已装） | 在线推理优先走 TensorRT FP16，运行时无需常驻 PyTorch |
| ROS / Python | ROS 2 Jazzy，系统 Python 3.12.3（已装 `rclpy`、`cv2 4.6.0`） | 需通过 `uv` 建独立虚拟环境隔离 ML 依赖，避免污染系统包 |
| 传感器 | Livox Mid-360（含内置 IMU）+ 海康 MV-CS050-10GC（`1224×1024`） | 内参（RMS 0.414 px）与 LiDAR-相机外参（重投影 1.15 px）已于 2026-11-27 标定完成 |

### 1.3 仓库级工程约束

- **不修改 `src/fast_livo2` 核心逻辑**：按 [go2-slam-agents.md](go2-slam-agents.md) 约定，`src/fast_livo2` 为 GPL-2.0 且需贴近上游，语义建图作为独立包 `src/go2_semantic_map` 实现。
- **不绕过技能层控制权**：语义地图只提供只读查询与目标点建议；触发导航仍走 `chaos_agent` → `chaos_skill`（租约 + 枢纽状态机）或直接向 `go2_terrain_planner` 发 `/goal_pose`（手工测试模式）。
- **坐标系单一事实来源**：严禁混用 `go2_sensors.urdf` 中的占位相机外参（详见 §3）。

---

## 2. 系统总体架构

离线与在线**共享同一套 3D 反投影、多视角融合、场景图维护与查询引擎**，仅替换“数据适配层”和“2D 感知后端”。

```mermaid
flowchart LR
    subgraph Source["1. 数据接入层（可切换）"]
        OFF["离线适配器<br/>ROS2 Bag 回放 /<br/>FAST-LIVO2 COLMAP+PCD 导出"]
        ON["在线适配器 (ROS2)<br/>/cloud_registered + /aft_mapped_to_init<br/>+ /camera_front/image_raw + TF(map->odom)"]
    end

    subgraph KF["2. 同步与关键帧门控"]
        GATE["时间同步 (|dt| <= 25ms)<br/>运动触发 (>=0.30m 或 >=15 deg)<br/>去畸变对齐"]
    end

    subgraph Perc["3. 2D 混合感知后端（可插拔）"]
        P_OFF["离线高精度模式（分阶段落盘）<br/>Stage1: YOLOE-seg / Grounded-SAM2<br/>Stage2: MobileCLIP / SigLIP 特征"]
        P_ON["Orin 在线模式 (TensorRT FP16)<br/>主路: YOLOE-11s-seg (固定+开放词)<br/>慢路: MobileCLIP-S1 (异步关键帧)"]
    end

    subgraph Core["4. 共享核心：3D 语义物体融合引擎"]
        PROJ["遮挡感知反投影<br/>(K, Rcl, Pcl + Mask腐蚀 + Z-buffer)"]
        CLUST["单帧 3D 实例提取<br/>(DBSCAN 去背景穿帮 -> AABB/OBB)"]
        ASSOC["多视角跨帧关联与融合<br/>(3D IoU/距离 + 语义/CLIP相似度<br/>+ 观测计数转正 + 闭环重投影)"]
        SG["场景图管理器<br/>(Structures + Objects + Edges<br/>+ 代表性截图 + 持久化)"]
    end

    subgraph Down["5. 下游消费"]
        RVIZ["RViz2 可视化<br/>MarkerArray + 语义点云"]
        QUERY["查询服务 / CLI<br/>文本/开放词 -> Top-K 3D 位姿"]
        NAV["导航与智能体<br/>chaos_agent / chaos_skill<br/>-> go2_terrain_planner (/goal_pose)"]
    end

    OFF & ON --> GATE --> P_OFF & P_ON --> PROJ --> CLUST --> ASSOC --> SG --> RVIZ & QUERY & NAV
```

---

## 3. 坐标系与精确投影数学

### 3.1 坐标系定义与当前仓库现状

本仓库 SLAM 链路的坐标系定义如下（参见 [go2_sensors.urdf](../src/go2_bringup/urdf/go2_sensors.urdf)、[go2_mid360.yaml](../src/fast_livo2/config/go2_mid360.yaml)、[slam_backend.yaml](../src/go2_slam_backend/config/slam_backend.yaml)）：

- `map`：全局闭环后世界坐标系（由 `go2_slam_backend` 维护，发布 `map -> odom` TF）。
- `odom`：FAST-LIVO2 里程计坐标系（`world_frame: "odom"`，点云 `/cloud_registered` 与位姿 `/aft_mapped_to_init` 均在此系）。
- `base_link`：Mid-360 内置 IMU 坐标系，即 FAST-LIVO2 本体位姿坐标系。
- `livox_frame`：Mid-360 激光雷达坐标系，相对 `base_link` 的平移为 `extrinsic_T = [-0.011, -0.02329, 0.04412]`，`extrinsic_R = I`。
- `trunk`：Go2 机身中心，用于 `go2_terrain_planner` 的足端与机身碰撞盒。
- `camera_front`（光学系）：前视海康相机光学坐标系（Z 朝前、X 朝右、Y 朝下）。

> [!WARNING]
> **现状陷阱**：[go2_sensors.urdf](../src/go2_bringup/urdf/go2_sensors.urdf) 中的 `trunk_to_camera`（`xyz="0.32 0.0 0.12" rpy="0 0 0"`）目前仍是**占位值**，未包含相机实际约 25° 俯仰安装角。
> **规范**：语义映射模块**禁止**从 URDF TF 读取相机外参，必须统一以 [go2_mid360.yaml](../src/fast_livo2/config/go2_mid360.yaml#L25-L34) 中的 `extrinsic_T/R`、`Rcl/Pcl` 及 [camera_go2_front.yaml](../src/fast_livo2/config/camera_go2_front.yaml) 中的 `K`、`D` 作为唯一投影真值（后续可在 Phase 0 顺手把标定值同步回 URDF）。

### 3.2 精确变换链

由 [go2_mid360.yaml](../src/fast_livo2/config/go2_mid360.yaml) 定义：
- 雷达到 IMU（`base_link`）：
  $$\mathbf{p}_{\text{imu}} = \mathbf{R}_{\text{il}}\,\mathbf{p}_{\text{lidar}} + \mathbf{t}_{\text{il}}$$
- 雷达到相机光学系：
  $$\mathbf{p}_{\text{cam}} = \mathbf{R}_{\text{cl}}\,\mathbf{p}_{\text{lidar}} + \mathbf{p}_{\text{cl}}$$

因此，固定刚体变换 $T_{\text{cam} \leftarrow \text{imu}}$ 为：
$$T_{\text{cam} \leftarrow \text{imu}} = T_{\text{cam} \leftarrow \text{lidar}} \cdot T_{\text{imu} \leftarrow \text{lidar}}^{-1}$$

在时刻 $t$，由 `/aft_mapped_to_init` 得到 $T_{\text{odom} \leftarrow \text{imu}}(t)$，由 TF 得到 $T_{\text{map} \leftarrow \text{odom}}(t)$：
1. **`odom` 系点云投影到当前相机**：
   $$T_{\text{cam} \leftarrow \text{odom}}(t) = T_{\text{cam} \leftarrow \text{imu}} \cdot T_{\text{odom} \leftarrow \text{imu}}^{-1}(t)$$
   $$\mathbf{p}_{\text{cam}} = \mathbf{R}_{\text{co}}\,\mathbf{p}_{\text{odom}} + \mathbf{t}_{\text{co}}$$
2. **像素投影**：
   - **离线 COLMAP 导出模式**：[dumpDataForColmap()](../src/fast_livo2/src/vio.cpp#L1782-L1805) 已对保存图像执行 `undistortImage()`，且 `images.txt` 直接记录 $T_{\text{cam} \leftarrow \text{odom}}$（`T_f_w_`），直接按针孔模型 $(u, v)^T = \pi(\mathbf{K}\,\mathbf{p}_{\text{cam}})$ 投影即可。
   - **在线 / Rosbag 模式**：原始图像 `/camera_front/image_raw` 未去畸变，统一在感知前执行一次 `cv2.remap`（预计算查表映射，Orin CPU 约 1–2 ms），之后与离线模式共用完全一致的针孔投影代码。
3. **变换到全局 `map` 系**：
   $$\mathbf{p}_{\text{map}} = T_{\text{map} \leftarrow \text{odom}}(t)\,\mathbf{p}_{\text{odom}}$$

---

## 4. 核心模块详细设计

### 4.1 数据采集建议（Phase 0）

相较于仅依赖 FAST-LIVO2 的 `colmap_output_en: true` 边建图边写 PNG（Orin 磁盘 I/O 压力大，且丢失 `go2_slam_backend` 闭环信息），**标准采集方式为录制 ROS 2 Bag（MCAP 格式）**：

1. 开启 LIVO：修改或派生配置将 `common.img_en: 1`，并在启动 [stack.launch.py](../src/go2_bringup/launch/stack.launch.py#L52) 时传入 `frontend_camera_config:=<path>/camera_go2_front.yaml`。
2. 录制话题（最小完整集）：
   - `/livox/lidar`
   - `/livox/imu`
   - `/camera_front/image_raw`（若带宽受限，可在录制端使用压缩或硬件限帧至 10 Hz）
   - 若同步跑 SLAM，一并记录 `/aft_mapped_to_init`、`/cloud_registered`、`/tf`、`/tf_static`
3. 一份 Bag 同时服务两种离线路径：
   - **快速调参路径**：离线倍速/降速跑 FAST-LIVO2 开启 `pcd_save_en` + `colmap_output_en`，导出静态数据集供算法快速迭代；
   - **准在线联调路径**：`ros2 bag play` + `fast_livo2` + `go2_slam_backend` + `go2_semantic_map`，100% 复现闭环与实时节拍。

### 4.2 关键帧门控与局部滑窗点云

语义建图不需要对相机全帧率（10–20 Hz）逐帧推理：

- **运动触发门控**：距离上一语义关键帧平移 $\ge 0.30\,\text{m}$ **或** 偏航/旋转角变化 $\ge 15^\circ$（允许保底周期如 2.0 s 在原地观察变化时触发一次）。
- **时间对齐**：以图像曝光时间戳 $t_{\text{img}}$ 为基准，在 `/aft_mapped_to_init` 环形缓冲中做 SE(3) 线性/球面插值（SLERP），时间差超 `25 ms` 则丢弃该帧，避免高速转弯时拖影错位。
- **局部滑窗点云**：单帧 Mid-360 扫描在相机视场内点偏稀疏，维护最近 $N = 10$ 帧（约 1 秒，或半径 10 m 内）的 `odom` 系 `/cloud_registered` 滑窗点云（体素降采样 `0.03 m`），在保证密度的同时控制单帧投影点数在 30k–60k 以内。

### 4.3 2D 混合感知前端（固定类别 + 开放词汇）

定义统一的 Python / C++ 抽象接口 `PerceptionBackend.infer(image_undistorted) -> List[Detection2D]`：

```python
@dataclass
class Detection2D:
    label: str                  # 语义类别名（固定类别或开放词表命中名）
    category_group: str         # "structure" | "object" | "dynamic"
    score: float                # 检测/分割置信度
    bbox_xyxy: np.ndarray       # [x1, y1, x2, y2]
    mask: np.ndarray            # HxW bool 或压缩 RLE 掩码
    embedding: np.ndarray | None  # 归一化 512-d 视觉特征（CLIP/SigLIP），可选
```

#### 模型选型与 Orin 15 GiB 统一内存预算

| 运行模式 | 视觉模型组合 | 运行方式 | 峰值内存/显存 | 预期耗时（Orin） |
|---|---|---|---|---|
| **离线 Stage 1** | **YOLOE-11m/l-seg**（支持文本提示开放词汇 + 固定结构词表一体）<br/>*备选高精*：Grounding-DINO-tiny + SAM2-tiny | `uv` 环境中运行，逐关键帧输出 `detections/*.npz` 后退出进程释放显存 | ~2.5–3.5 GiB | 80–250 ms/帧 |
| **离线 Stage 2** | **MobileCLIP-S2** 或 **SigLIP-SO400M/base**（仅对检测框裁剪提特征） | 独立进程读取关键帧 crop，写入 `embeddings.npy` 后退出释放显存 | ~1.2–2.0 GiB | 15–40 ms/帧 |
| **离线 Stage 3** | 纯 CPU 3D 反投影、DBSCAN、多视角融合与场景图构建 | NumPy + SciPy + Open3D(可选) | < 1.0 GiB | 20–50 ms/帧 |
| **在线主路** | **YOLOE-11s-seg（TensorRT FP16）** | 常驻 TRT 引擎；文本提示仅在词表更新时编码并缓存权重，前向只跑视觉分支 | ~0.5–0.8 GiB | **25–45 ms/帧** |
| **在线慢路** | **MobileCLIP-S1（TensorRT FP16）** | 异步线程，仅对新发现或视角明显改善的物体 crop 提特征 | ~0.4–0.6 GiB | ~10–15 ms/物体 |

> [!TIP]
> 在线模式下整套语义感知（YOLOE-11s-seg TRT + MobileCLIP-S1 TRT + 滑窗点云缓冲）常驻内存控制在 **~1.5 GiB**，叠加 `fast_livo2` + `go2_slam_backend` + `go2_terrain_planner` + `scan_planner` 后，整机总占用仍可安全落在 Orin 15 GiB 统一内存预算内。

#### 默认词表分层

- **固定结构/地形类（`structure`）**：`floor`, `stairs`, `wall`, `door`, `window`, `pillar`, `corridor`, `ramp`, `grass`, `road`（作为环境骨架与导航语义上下文）。
- **固定常见物体类（`object`）**：`chair`, `table`, `desk`, `cabinet`, `sofa`, `trash can`, `monitor`, `cart`, `box`, `fire extinguisher`, `sign` 等（可按场景 YAML 配置）。
- **动态排除类（`dynamic`）**：`person`, `dog`, `bicycle`（识别后仅做瞬时标注/避让，不写入持久静态物体表，防止走过的人在地图里留下幽灵框）。
- **开放词汇扩展**：随时通过配置或 `/semantic_map/update_vocab` 动态追加任意文本 prompt；对未在检测词表里命中但想事后检索的目标，直接用物体保存的 CLIP 视觉特征做文本-视觉余弦相似度匹配。

### 4.4 遮挡感知的 2D → 3D 反投影（核心防穿帮）

直接把落在 2D mask 里的所有 3D 点拿来算包围盒，会严重受“前景边缘外参误差”和“穿透物体的背景墙点”污染。采用四步过滤流水线：

1. **视锥与距离裁剪**：仅保留 $0.5\,\text{m} \le z_{\text{cam}} \le 10.0\,\text{m}$ 且投影落在图像边界内的局部滑窗点云。
2. **Mask 边缘腐蚀**：对每个实例的 2D mask 做 `3×3` 或 `5×5` 形态学腐蚀（约 2–4 px），直接剔除物体轮廓处最易跳变到背景的激光点。
3. **像素网格 Z-buffer 深度过滤**：
   - 将图像划分为 `4×4 px` 深度网格，每个网格记录落入其中的最小深度 $z_{\min}$；
   - 仅保留满足 $z \le z_{\min} + \Delta z_{\text{occ}}$（如 $\Delta z_{\text{occ}} = 0.15\,\text{m}$）的可见表面点，滤除透过前景稀疏扫描间隙打在后方墙面上的点。
4. **3D 聚类提取主实例**：
   - 对单个 2D 实例保留的 3D 点集（要求点数 $\ge 15$）运行 DBSCAN（`eps = 0.12 m`, `min_samples = 8`）；
   - 选择综合“点数最多 + 深度最接近 mask 中心区域中位深度”的簇作为有效实例点云；
   - 计算轴对齐包围盒（AABB）、水平朝向包围盒（Yaw-OBB，绕 Z 轴最小面积外接矩形）、质心及主视角法向。

### 4.5 多视角跨帧关联、融合与闭环重投影

#### 关联代价矩阵（匈牙利匹配）

对当前帧提取的 3D 检测 $d_i$ 与地图中已有物体 $o_j$，仅当类别组一致（不把 `structure` 和 `object` 混并）且中心距离 $< d_{\max}$（默认 `1.5 m`）时计算融合相似度：

$$S(d_i, o_j) = w_{\text{geo}} \cdot S_{\text{geo}}(d_i, o_j) + w_{\text{sem}} \cdot S_{\text{sem}}(d_i, o_j)$$

- **几何相似度 $S_{\text{geo}}$**：取 $\max(\text{IoU}_{3\text{D}}(d_i, o_j),\; \text{OverlapRatio}(P_{d_i}, B_{o_j}))$（点云落入已有膨胀包围盒的比例能有效处理单视角仅看到物体一侧、换视角看到另一侧的情况）。
- **语义相似度 $S_{\text{sem}}$**：
  - 若有 CLIP embedding：$S_{\text{sem}} = \max(0,\; \cos(\mathbf{e}_{d_i}, \mathbf{e}_{o_j}))$；若文本标签完全相同则加权奖励 `+0.15`。
  - 若无 embedding：标签相同为 `1.0`，不同为 `0.0`。
- 当 $S(d_i, o_j) \ge \tau_{\text{match}}$（默认 `0.45`）时合并，否则创建新候选物体。

#### 物体状态生命周期与融合更新

- **生命周期**：`tentative`（观测次数 `< 2`，不对外暴露给 Agent） → `confirmed`（连续或累计被 $\ge 2$ 个不同关键帧观测到） → `pruned`（长期仅 1 次观测且机器人已离开视野后清理）。
- **属性融合**：
  - 点云：合并后以 `0.04 m` 体素降采样（每物体点数上限如 2000 点，控内存），重新拟合 AABB / Yaw-OBB。
  - 标签：按各帧 `score` 加权投票，保留 `top_labels` 分布。
  - 视觉特征：按检测置信度加权滑动平均并 L2 归一化：$\mathbf{e} \leftarrow \text{norm}(\frac{n\mathbf{e} + w\mathbf{e}_{\text{new}}}{n + w})$。
  - 代表性截图：按 `score × visibility_area × center_bonus` 保留最多 2 张最清晰的裁剪图（便于事后人工核验或按需送 VLM 做精细问答）。

#### 闭环修正兼容性（与 `go2_slam_backend` 对齐）

参考 [terrain_planner.yaml](../src/go2_terrain_planner/config/terrain_planner.yaml#L39-L41) 的闭环重投影机制：
- 每个物体记录每次观测（或自身局部点云）对应的 `odom` 参考位姿与创建/最近更新时间戳（或关键帧 ID）；
- 在线节点周期检查 `map -> odom` TF 变化，当平移跳变 `> 0.05 m` 或偏航跳变 `> 1.0°` 时，利用最新 `map -> odom` 批量重投影物体在 `map` 系的坐标、点云与包围盒，并触发一次近邻同类物体去重合并，防止闭环后同一张桌子裂成两个节点。

---

## 5. 场景图数据模型与接口契约

### 5.1 持久化目录结构

每次建图保存为一个自包含目录（例如 `maps/semantic/<session_name>/`）：

```text
maps/semantic/<session_name>/
├── semantic_map.json      # 场景图主文件（元信息、结构、物体、区域、空间关系边）
├── embeddings.npy         # float16 [N_objects, 512]，与 objects[*].embedding_idx 一一对应
├── semantic_cloud.pcd     # 带 RGB / label 着色的全局语义点云（供 RViz/CloudCompare 检查）
└── crops/                 # 每个已确认物体的代表性 RGB 裁剪图（obj_0001.jpg ...）
```

### 5.2 `semantic_map.json` Schema 示例

```json
{
  "schema_version": "1.0",
  "frame_id": "map",
  "created_at": "2026-11-30T11:00:00+08:00",
  "source": {
    "slam": "fast_livo2 + go2_slam_backend",
    "mode": "offline_bag",
    "camera_config": "src/fast_livo2/config/camera_go2_front.yaml"
  },
  "objects": [
    {
      "id": "obj_0001",
      "label": "fire extinguisher",
      "category_group": "object",
      "top_labels": [
        {"label": "fire extinguisher", "score": 0.89},
        {"label": "red cylinder", "score": 0.41}
      ],
      "status": "confirmed",
      "observations": 6,
      "confidence": 0.89,
      "centroid": [4.12, -1.35, 0.42],
      "aabb": {
        "min": [3.98, -1.49, 0.02],
        "max": [4.26, -1.21, 0.82]
      },
      "yaw_obb": {
        "center": [4.12, -1.35, 0.42],
        "extent": [0.28, 0.28, 0.80],
        "yaw_rad": 0.05
      },
      "nav_standoff_pose": {
        "x": 3.45,
        "y": -1.30,
        "z": 0.0,
        "yaw_rad": -0.07
      },
      "embedding_idx": 0,
      "best_crop": "crops/obj_0001.jpg",
      "last_seen_ns": 1796007600123456789
    }
  ],
  "structures": [
    {
      "id": "struct_0001",
      "label": "stairs",
      "centroid": [8.20, 0.40, 0.65],
      "aabb": {"min": [7.50, -0.50, 0.0], "max": [9.10, 1.30, 1.35]},
      "observations": 11
    }
  ],
  "regions": [
    {
      "id": "reg_0001",
      "name": "corridor_north",
      "polygon_xy": [[0.0, -2.0], [10.0, -2.0], [10.0, 2.0], [0.0, 2.0]],
      "object_ids": ["obj_0001"]
    }
  ],
  "edges": [
    {
      "source": "obj_0001",
      "target": "struct_0001",
      "relation": "near",
      "distance_m": 4.1
    }
  ]
}
```

空间关系边（`edges`）在 Phase 1 先基于纯几何规则自动生成，零额外模型开销：
- `on`：物体 A 底面在物体 B 顶面附近（$|z_{\min,A} - z_{\max,B}| < 0.15\,\text{m}$ 且 XY 投影重叠）。
- `near` / `next_to`：两物体表面最小距离 `< 1.0 m`（物体与门/楼梯放宽到 `2.5 m`）。
- `in_region`：物体中心落在某区域多边形内。

### 5.3 ROS 2 话题与服务接口（Phase 2）

独立包 `go2_semantic_map`（及可选消息定义放入 `chaos_interfaces` 或本包内）：

| 类型 | 名称 | 消息/服务类型 | 说明 |
|---|---|---|---|
| Sub | `/cloud_registered` | `sensor_msgs/PointCloud2` | FAST-LIVO2 配准点云（`odom` 系） |
| Sub | `/aft_mapped_to_init` | `nav_msgs/Odometry` | FAST-LIVO2 里程计位姿 |
| Sub | `/camera_front/image_raw` | `sensor_msgs/Image` | 前视原始 RGB 图像 |
| Sub | `/tf`, `/tf_static` | `tf2_msgs/TFMessage` | 获取 `map -> odom` 闭环变换 |
| Pub | `/semantic_map/markers` | `visualization_msgs/MarkerArray` | RViz2 3D 包围盒 + 类别文本标签 |
| Pub | `/semantic_map/cloud` | `sensor_msgs/PointCloud2` | 语义着色点云（1 Hz 低频发布） |
| Pub | `/semantic_map/scene_graph_json` | `std_msgs/String`（`transient_local`） | 场景图摘要 JSON，供 UI / Agent 订阅 |
| Srv | `/semantic_map/query` | 自定义或 JSON 请求/响应 | 输入文本查询 + `top_k`，返回匹配物体的 3D 位姿、置信度与 `nav_standoff_pose` |
| Srv | `/semantic_map/update_vocab` | 字符串列表 | 运行时动态增删开放词汇检测词表 |
| Srv | `/semantic_map/save` | 路径参数 | 触发持久化落盘 |

### 5.4 与 `chaos_agent` / `chaos_skill` / 导航层对接（Phase 3）

遵循 [agent-skill-layer.md](agent-skill-layer.md) 的分层约束：

1. **查询侧**：语义地图查询属于只读感知能力，暴露为 `chaos_agent` 的上下文摘要（精简版场景图：物体 ID + 名称 + 区域 + 坐标）或只读观测技能（`observe` / `semantic.query`）。
2. **导航接近点计算（`nav_standoff_pose`）**：
   - 不能直接把物体中心点发给导航器（物体本身是障碍物）。
   - 查询时结合 `go2_slam_backend` 发布的 `/map`（`OccupancyGrid`），在物体 AABB 外扩 `0.60–0.80 m` 的圆环上选取最近的自由栅格作为目标位置，并将朝向 `yaw` 对准物体质心。
3. **执行侧**：
   - 调试阶段：查询脚本直接向 `go2_terrain_planner` 的 `/goal_pose`（`map` 系）发目标，经 `/initial_path` 驱动 `scan_planner`。
   - 正式智能体阶段：`chaos_agent` 解析用户指令（如“去检查灭火器”）→ 查询场景图得 `nav_standoff_pose` → 发出 `SkillIntent(token="navigate_to", args={x, y, yaw})` 经 `chaos_skill` 统一走租约与状态机执行。

---

## 6. Jetson Orin `uv` 环境与 ROS 2 共存方案

系统 Python 3.12 属于 ROS 2 Jazzy，**禁止**直接 `pip install` 覆盖系统包；使用 `uv` 建立隔离环境并安全复用系统 `rclpy`、`cv2` 与 `tensorrt`：

### 6.1 环境搭建约定

```bash
# 1. 安装 uv（若本机尚未安装）
curl -LsSf https://astral.sh/uv/install.sh | sh

# 2. 在包目录下创建虚拟环境，继承系统 ROS 2 / TensorRT / OpenCV
cd /home/nvidia/chaos_ros_adaptation/src/go2_semantic_map
uv venv --python 3.12 --system-site-packages .venv
```

### 6.2 依赖分层策略（避免 aarch64/CUDA 冲突）

| 依赖组 | 内容 | 用途 | 注意事项 |
|---|---|---|---|
| `core` | `numpy`, `scipy`, `pyyaml`, `pillow`, `scikit-learn`（或纯 NumPy DBSCAN） | 3D 投影、聚类、关联融合、场景图 | 离线与在线均需，极轻量 |
| `offline` | Jetson/aarch64 CUDA 版 `torch`、`torchvision`、`ultralytics`（含 YOLOE / YOLO-World）、`open_clip_torch`、`onnx`、`rosbags`（无需起 ROS 节点即可直接读 ROS2 bag！） | 离线原型验证 + ONNX 模型导出 | 仅离线和导模时使用，**不要**引入会覆盖系统 `opencv-python` 的冲突包 |
| `online` | 仅复用系统 `tensorrt 10.16` + `rclpy` + `cv2` + `core` + `pycuda`（或 `cuda-python`） | Orin 在线实时推理节点 | **零 PyTorch 运行时依赖**，启动快且节省 ~1.5 GiB 内存 |

> [!NOTE]
> 在 Orin 上用 `rosbags`（纯 Python 读取 ROS 2 SQLite/MCAP bag）做离线原型非常顺手：无需启动整个 ROS 图，也能直接读取 `/livox/lidar`、`/cloud_registered`、`/aft_mapped_to_init`、`/camera_front/image_raw` 与 `/tf`。

---

## 7. 推荐代码包结构

```text
src/go2_semantic_map/
├── package.xml
├── setup.py / pyproject.toml          # colcon 构建 + uv 依赖分组定义
├── config/
│   ├── semantic_map.yaml              # 关键帧阈值、过滤参数、融合阈值、词表路径
│   └── vocab_default.yaml             # 固定结构类 + 常见物体类 + 动态类词表
├── go2_semantic_map/
│   ├── core/                          # 【离线/在线 100% 共享】
│   │   ├── calibration.py             # 读取 go2_mid360.yaml + camera_go2_front.yaml，计算 T_cam_imu 与去畸变查表
│   │   ├── projector.py               # 视锥裁剪 + mask 腐蚀 + Z-buffer 遮挡过滤 + 3D 点提取
│   │   ├── clustering.py              # DBSCAN 聚类 + AABB / Yaw-OBB 拟合
│   │   ├── tracker.py                 # 跨帧关联（3D IoU + 语义/CLIP）+ 融合更新 + 闭环重投影
│   │   ├── scene_graph.py             # 场景图数据结构、空间关系边生成、JSON/npy/crop 读写
│   │   └── query.py                   # 文本/CLIP 检索 + OccupancyGrid 导航接近点计算
│   ├── perception/                    # 【可插拔 2D 感知后端】
│   │   ├── base.py                    # Detection2D & PerceptionBackend 接口
│   │   ├── yoloe_torch.py             # 离线 PyTorch 后端（YOLOE-seg + MobileCLIP）
│   │   └── yoloe_trt.py               # 在线 TensorRT 10.16 FP16 后端
│   ├── offline/                       # 【离线工具链】
│   │   ├── colmap_adapter.py          # 读取 FAST-LIVO2 COLMAP + PCD 导出
│   │   ├── bag_adapter.py             # 直接解析 ROS 2 Bag（含 TF map->odom）
│   │   ├── run_offline_pipeline.py    # 3 阶段串行入口（保内存 < 4 GiB）
│   │   └── export_trt.py              # ONNX -> TensorRT FP16 引擎转换脚本
│   └── ros/                           # 【在线 ROS 2 节点】
│       ├── semantic_map_node.py       # 在线建图节点 + RViz Marker + Query/Save 服务
│       └── viz.py                     # MarkerArray 与语义 PointCloud2 构造
├── launch/
│   └── semantic_map.launch.py
└── test/                              # 纯合成数据单元测试（不依赖 GPU/真实传感器）
    ├── test_calibration_projection.py
    ├── test_zbuffer_clustering.py
    └── test_tracker_loop_reproject.py
```

---

## 8. 分阶段实施路线与验收判据

### Phase 0：LIVO 数据采集与投影真值核验

- **任务**：
  1. 新增一份 LIVO 启用配置（或参数覆盖）使 `img_en: 1` 并加载 [camera_go2_front.yaml](../src/fast_livo2/config/camera_go2_front.yaml)。
  2. 录制 1–2 分钟真实室内/走廊场景 ROS 2 Bag（含常见家具、门、楼梯、1–2 个显著目标物，尽量包含一个闭合回环）。
  3. 编写投影核验脚本：把滑窗点云按 §3.2 数学公式投影叠加到去畸变图像上并按深度着色。
- **验收判据**：
  - 点云边缘与图像中门框、桌沿视觉对齐误差肉眼无明显偏移（对应已知标定 1.15 px 精度）；
  - 若存在固定时间偏移，确认并写入 `time_offset.img_time_offset`。

### Phase 1：Orin 离线原型与场景图验证

- **任务**：
  1. 配置 `uv` 虚拟环境并搭建 `src/go2_semantic_map/core`（含合成场景单元测试，验证 Z-buffer 防穿帮与多视角合并）。
  2. 跑通 3 阶段离线流水线（Stage 1 2D 分割 → Stage 2 CLIP 特征 → Stage 3 3D 融合与场景图导出）。
  3. 用 RViz2 或可视化脚本加载 `semantic_map.json` + `semantic_cloud.pcd`，测试固定类别与开放词汇文本查询。
- **验收判据**：
  - 全程运行在 Orin 上无 OOM（单阶段峰值内存 `< 4.5 GiB`）；
  - 真实场景中主要静态目标（桌椅、门、指定开放词物体）3D BBox 位置与真实点云吻合，无明显背景墙拉长穿帮，重复建框率 `< 10%`；
  - 文本查询（如“灭火器”“门口的椅子”）Top-3 命中正确物体且返回合理 `map` 系 3D 坐标。

### Phase 2：Orin 在线 TensorRT 实时建图节点

- **任务**：
  1. 将验证通过的 YOLOE-11s-seg 与 MobileCLIP-S1 导出为 ONNX，并用 Orin 本机 `trtexec` / TensorRT 10.16 编译 FP16 `.engine`。
  2. 实现 `semantic_map_node.py`，通过 `ros2 bag play` + `fast_livo2` + `go2_slam_backend` 联调实时运行与闭环重投影。
- **验收判据**：
  - 在线节点常驻内存 `< 2.0 GiB`，单关键帧端到端耗时 `< 80 ms`（满足机器人步行速度下的关键帧节拍，不阻塞 `fast_livo2` 与 `scan_planner`）；
  - `go2_slam_backend` 触发闭环校正后，RViz 中已有 3D 语义框同步跟随 `map` 系点云对齐，不产生双重重影。

### Phase 3：与 `chaos_agent` / 导航闭环集成

- **任务**：
  1. 实现基于 `/map`（`OccupancyGrid`）的 `nav_standoff_pose` 安全接近点计算。
  2. 将 `/semantic_map/query` 接入 `chaos_agent` / `chaos_skill`，打通“自然语言目标 → 场景图定位 → 技能层下发导航 → `go2_terrain_planner` 规划抵达”。
- **验收判据**：
  - 给定开放词汇目标指令，系统返回位于自由空间的合法接近位姿，并成功驱动 Go2 规划出到目标前方的路径。

---

## 9. 已知风险与缓解措施

| 风险 | 原因 | 缓解措施 |
|---|---|---|
| 前视单目视场有限（FOV 窄） | 海康单目只看前方，侧面点云无图像纹理 | 依靠机器人巡检转弯覆盖；未被相机看到的区域保持纯几何导航，仅在进入相机视锥后附加语义 |
| 15 GiB 统一内存 OOM | SLAM + 规划器 + 视觉模型同时占内存 | 离线严格 3 阶段独立进程释放；在线禁用 PyTorch 运行时，纯 TensorRT FP16 + 限制每物体点云上限 |
| 相机曝光/运动模糊导致误检 | 四足步行机身抖动 | 关键帧门控增加角速度上限过滤（如 `|omega_z| < 0.8 rad/s`）+ `min_observations >= 2` 转正机制 |
| Fast-LIVO2 `img_en: 1` 触发同步未就绪 | 硬触发或时间戳未对齐时 VIO 易退化 | 语义建图模块**不强依赖** `fast_livo2` 必须开 `img_en: 1`；即便前端退回 LIO-only（`img_en: 0`），只要 `/camera_front/image_raw` 与 `/aft_mapped_to_init` 共用统一时钟且 `|dt| <= 25 ms`，语义节点仍可独立工作 |

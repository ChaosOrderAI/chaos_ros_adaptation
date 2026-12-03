# 架构示意图

> 高清导出：PNG 在 [assets/architecture/](assets/architecture/)（`scripts/render_architecture_diagrams.sh` 重新生成），A4 横版 PDF 图集 [assets/architecture/chaos-architecture-diagrams.pdf](assets/architecture/chaos-architecture-diagrams.pdf)（`node scripts/render_architecture_pdf.mjs` 重新生成）。

## 0. 整体框架总览（单图）

```mermaid
%%{init: {'theme':'base','themeVariables':{'fontFamily':'system-ui, PingFang SC, Noto Sans CJK SC, sans-serif','fontSize':'13px','lineColor':'#64748B','textColor':'#1E293B','clusterBkg':'#FAFBFD','clusterBorder':'#CBD5E1','edgeLabelBackground':'#FFFFFF'},'flowchart':{'curve':'basis','nodeSpacing':26,'rankSpacing':46}}}%%
flowchart TB
    platform(["☁ 平台 / 远端操作者"]):::cloud

    subgraph onboard["机载计算机 · 每资产一套（21 包）"]
        direction TB

        subgraph comm["通信层 chaos_mqtt"]
            direction TB
            transport["mqtt_transport<br/>Rust · mTLS · 双向话题映射"]:::commN
            gateway["GatewayNode<br/>命令信封 ↔ ROS"]:::commN
        end

        agent["chaos_agent<br/>本地 LLM 决策"]:::agentN

        skill["★ chaos_skill 技能层<br/>唯一汇聚点 · 词表 + hub + 租约"]:::skillN

        subgraph runtimebox["运行时 chaos_runtime"]
            direction TB
            coord["ControlCoordinator<br/>租约 · 截止时间 · 停止仲裁"]:::rtN
            drivers["独立看门狗驱动进程<br/>go2_driver · humanoid_driver"]:::drvN
        end

        hw(["硬件<br/>Go2 · Booster T2 · 底盘 · mock"]):::hwN

        subgraph perc["Go2 感知导航链"]
            direction TB
            livox["livox 驱动<br/>Mid-360"]:::percN --> livo["fast_livo2<br/>LIO 建图定位"]:::percN
            livo --> slambe["slam_backend<br/>回环 · map→odom"]:::percN
            slambe --> plan["terrain + scan planner<br/>2.5D 路由 · B 样条"]:::percN
        end

        subgraph support["支撑层"]
            direction LR
            assets["chaos_assets<br/>配置唯一真源"]:::supN
            bringup["chaos_bringup<br/>启动编排 + preflight"]:::supN
            data["chaos_data<br/>采集 → 审计 → 导出"]:::supN
            sensors["chaos_sensors<br/>传感器流 · 同步板 · 触发配对"]:::supN
        end
    end

    platform <-->|"command ↓ · state ↑"| transport
    transport <--> gateway
    gateway -->|"skill_intent 离散任务"| skill
    gateway -->|"velocity · stop · lease · ota<br/>控制面直连"| coord
    agent -->|SkillIntent| skill
    skill -->|"chaos_sdk 租约 + 动作"| coord
    coord -->|不可变截止时间指令| drivers
    drivers --> hw
    plan -->|/cmd_vel| drivers
    assets --> bringup

    transport ~~~ gateway ~~~ skill ~~~ coord ~~~ drivers ~~~ hw
    bringup ~~~ data ~~~ sensors

    classDef cloud fill:#EEF2FF,stroke:#6366F1,stroke-width:1.5px,color:#312E81
    classDef commN fill:#DBEAFE,stroke:#3B82F6,color:#1E3A8A
    classDef agentN fill:#F3E8FF,stroke:#8B5CF6,color:#4C1D95
    classDef skillN fill:#FEF3C7,stroke:#D97706,stroke-width:2.5px,color:#78350F
    classDef rtN fill:#D1FAE5,stroke:#059669,color:#064E3B
    classDef drvN fill:#A7F3D0,stroke:#059669,color:#064E3B
    classDef hwN fill:#1E293B,stroke:#0F172A,color:#F8FAFC
    classDef percN fill:#CFFAFE,stroke:#0891B2,color:#164E63
    classDef supN fill:#F1F5F9,stroke:#94A3B8,color:#334155

    style onboard fill:#FFFFFF,stroke:#64748B,stroke-width:1.5px
    style comm fill:#EFF6FF,stroke:#93C5FD
    style runtimebox fill:#ECFDF5,stroke:#6EE7B7
    style perc fill:#ECFEFF,stroke:#67E8F9
    style support fill:#F8FAFC,stroke:#CBD5E1

    linkStyle 0,1,2 stroke:#0891B2,stroke-width:1.5px
    linkStyle 5,7,8 stroke:#D97706,stroke-width:2px
    linkStyle 6 stroke:#64748B,stroke-width:1.5px,stroke-dasharray:5 3
    linkStyle 11 stroke:#0891B2,stroke-width:2.5px
```

要点：虚线 = 启动/录制关系，实线 = 运行时数据/控制流；技能层是唯一汇聚点，控制面（velocity/stop/lease/ota）绕过它直连运行时；感知链路的 /cmd_vel 汇入同一个驱动进程。

## 1. 总体分层架构

```mermaid
%%{init: {'theme':'base','themeVariables':{'fontFamily':'system-ui, PingFang SC, Noto Sans CJK SC, sans-serif','fontSize':'13px','lineColor':'#64748B','textColor':'#1E293B','clusterBkg':'#FAFBFD','clusterBorder':'#CBD5E1','edgeLabelBackground':'#FFFFFF'},'flowchart':{'curve':'basis','nodeSpacing':26,'rankSpacing':44}}}%%
flowchart TB
    subgraph cloud["平台 / 远端操作者"]
        broker(["MQTT broker<br/>mTLS · 16KiB 信封 · 防重放窗口"]):::cloud
    end

    subgraph onboard["机载计算机（每资产一套）"]
        subgraph comm["通信层 chaos_mqtt"]
            transport["mqtt_transport（Rust）<br/>mTLS · 防重放 · 双向话题映射"]:::commN
            gateway["GatewayNode（C++）<br/>命令信封 → ROS 能力"]:::commN
        end

        agent["chaos_agent<br/>本地 llama-server 决策 · 1s 切片"]:::agentN

        skill["★ chaos_skill 技能层 · 唯一汇聚点<br/>词表 + hub 状态机 + 租约"]:::skillN

        subgraph runlayer["运行时与硬件抽象"]
            runtime["ControlCoordinator<br/>租约 / 截止时间仲裁"]:::rtN
            drivers["独立看门狗驱动进程<br/>go2_driver · humanoid_driver"]:::drvN
            hw(["硬件后端<br/>Go2 · Booster T2 · 底盘 · mock"]):::hwN
        end
    end

    broker <-->|"robots/&lt;id&gt;/command ↓"| transport
    broker <-->|"state · task_events · announcement ↑"| transport
    transport <--> gateway
    gateway -->|"skill_intent（离散任务）"| skill
    gateway -->|"motion.velocity/stop · lease · ota<br/>（控制面直连）"| runtime
    agent -->|SkillIntent| skill
    skill -->|"chaos_sdk 租约 · 动作"| runtime
    runtime -->|"DriverVelocityCommand<br/>CLOCK_MONOTONIC 截止时间"| drivers
    drivers --> hw

    classDef cloud fill:#EEF2FF,stroke:#6366F1,stroke-width:1.5px,color:#312E81
    classDef commN fill:#DBEAFE,stroke:#3B82F6,color:#1E3A8A
    classDef agentN fill:#F3E8FF,stroke:#8B5CF6,color:#4C1D95
    classDef skillN fill:#FEF3C7,stroke:#D97706,stroke-width:2.5px,color:#78350F
    classDef rtN fill:#D1FAE5,stroke:#059669,color:#064E3B
    classDef drvN fill:#A7F3D0,stroke:#059669,color:#064E3B
    classDef hwN fill:#1E293B,stroke:#0F172A,color:#F8FAFC

    style cloud fill:#F5F7FF,stroke:#C7D2FE
    style onboard fill:#FFFFFF,stroke:#64748B,stroke-width:1.5px
    style comm fill:#EFF6FF,stroke:#93C5FD
    style runlayer fill:#ECFDF5,stroke:#6EE7B7

    linkStyle 3,5,6 stroke:#D97706,stroke-width:2px
    linkStyle 4 stroke:#64748B,stroke-width:1.5px,stroke-dasharray:5 3
```

要点：MQTT 与 agent 是两个**平行的顶层来源**，都只发 SkillIntent；技能层是唯一允许调用基础功能的层；控制面命令（velocity/stop/lease/ota）绕过技能层直连运行时。

## 2. 命令下行与响应链路（时序）

```mermaid
%%{init: {'theme':'base','themeVariables':{'fontFamily':'system-ui, PingFang SC, Noto Sans CJK SC, sans-serif','fontSize':'13px','actorBkg':'#DBEAFE','actorBorder':'#3B82F6','actorTextColor':'#1E3A8A','actorLineColor':'#94A3B8','signalColor':'#475569','signalTextColor':'#334155','labelBoxBkgColor':'#F1F5F9','labelBoxBorderColor':'#CBD5E1','labelTextColor':'#334155','loopTextColor':'#334155','noteBkgColor':'#FEF3C7','noteBorderColor':'#D97706','noteTextColor':'#78350F','activationBkgColor':'#A7F3D0','activationBorderColor':'#059669','sequenceNumberColor':'#FFFFFF'}}}%%
sequenceDiagram
    participant P as 平台/远端操作者
    participant T as mqtt_transport（Rust）
    participant G as GatewayNode
    participant S as chaos_skill
    participant R as chaos_runtime
    participant D as 驱动进程

    P->>T: MQTT command 信封（mTLS, ttl_ms, lease_token）
    T->>G: ROS mqtt/command（信封复验 + 防重放 + Correlations 暂存）
    G->>S: SkillIntent（request_id · control_token · enforce_hub）
    S->>S: IntentIngress 去重/重放 · Executor 租约 + hub 前置
    S->>R: SDK: 租约透传 · navigate/takeoff/land 动作
    R->>D: DriverVelocityCommand（不可变截止时间）
    D-->>R: 里程计/状态
    S-->>G: skill_event（accepted → feedback → terminal）
    G-->>T: mqtt/command/result + task_events（两阶段响应）
    T-->>P: response 信封（accepted 后续 result，同 message_id）
```

要点：两阶段响应（accepted → result，同 message_id + goal 关联）；网关崩溃后传输层仍能凭缓存重发终态；超时回 RESULT_TIMEOUT 且 execution_state=unknown（不谎称已停）。

## 3. Go2 SLAM 感知导航链路

```mermaid
%%{init: {'theme':'base','themeVariables':{'fontFamily':'system-ui, PingFang SC, Noto Sans CJK SC, sans-serif','fontSize':'13px','lineColor':'#64748B','textColor':'#1E293B','edgeLabelBackground':'#FFFFFF'},'flowchart':{'curve':'basis','nodeSpacing':24,'rankSpacing':40}}}%%
flowchart LR
    livox["livox_ros_driver2<br/>Mid-360 原始点云/IMU"]:::up --> livo["fast_livo2<br/>LiDAR-惯性里程计"]:::up
    livo -->|"aft_mapped · cloud_registered"| backend["go2_slam_backend<br/>关键帧位姿图 + ICP 回环"]:::percN
    backend -->|"map→odom TF · /odom"| terrain["go2_terrain_planner<br/>2.5D 高程路由（楼梯）"]:::percN
    terrain -->|"/initial_path（odom 系重投影）"| scan["scan_planner 系列<br/>B 样条局部规划"]:::up
    scan -->|"/cmd_vel"| driver["go2_driver<br/>独立看门狗驱动进程"]:::drvN
    driver -->|"Unitree SDK2 DDS"| go2(["Unitree Go2"]):::hwN
    bridge["go2_v1_bridge（Rust）<br/>平台 v1 协议 ↔ ROS"]:::commN --> cmd["/cmd_vel · /goal_pose"]:::topicN
    bridge -->|"遥测上行 → chaos_mqtt 透传"| mqtt(["mTLS MQTT"]):::cloud

    classDef up fill:#E0F2FE,stroke:#0891B2,stroke-dasharray:4 3,color:#164E63
    classDef percN fill:#CFFAFE,stroke:#0891B2,color:#164E63
    classDef drvN fill:#A7F3D0,stroke:#059669,color:#064E3B
    classDef hwN fill:#1E293B,stroke:#0F172A,color:#F8FAFC
    classDef commN fill:#DBEAFE,stroke:#3B82F6,color:#1E3A8A
    classDef cloud fill:#EEF2FF,stroke:#6366F1,color:#312E81
    classDef topicN fill:#F1F5F9,stroke:#94A3B8,color:#334155

    linkStyle 4 stroke:#0891B2,stroke-width:2.5px
```

要点：虚线边框 = vendored 上游（UPSTREAM.txt 纪律）；局部占据图固定在 odom 系不随 map→odom 跳变；地形规划器消费回环校正做路由重投影；帧三处一致（URDF 外参 = LIO 外参 = 规划器外参），base_link 是 Mid-360 内置 IMU 而非机体中心。

## 4. 配置 → 启动编排

```mermaid
%%{init: {'theme':'base','themeVariables':{'fontFamily':'system-ui, PingFang SC, Noto Sans CJK SC, sans-serif','fontSize':'13px','lineColor':'#64748B','textColor':'#1E293B','clusterBkg':'#FAFBFD','clusterBorder':'#CBD5E1','edgeLabelBackground':'#FFFFFF'},'flowchart':{'curve':'basis','nodeSpacing':24,'rankSpacing':40}}}%%
flowchart LR
    subgraph assets["chaos_assets（配置唯一真源，不依赖 rclcpp）"]
        models["models/&lt;型号&gt;/v1/model.yaml"]:::cfg --> inv["Inventory 校验合并<br/>→ 不可变快照 + config_digest"]:::rtN
        inventory["config/*.yaml 实例清单"]:::cfg --> inv
    end
    inv --> bringup["chaos_bringup 启动规划器<br/>选型/冲突检查 → 冻结 LaunchPlan"]:::rtN
    bringup --> preflight["preflight<br/>可执行存在性 · 端口 · 依赖"]:::supN
    preflight --> glue["Python launch 胶水<br/>零业务决策"]:::supN
    glue --> spawns["派生进程<br/>runtime · transport+gateway<br/>技能服务器 · 传感器驱动<br/>collector · time_sync"]:::commN

    classDef cfg fill:#F1F5F9,stroke:#94A3B8,color:#334155
    classDef supN fill:#E2E8F0,stroke:#94A3B8,color:#334155
    classDef rtN fill:#D1FAE5,stroke:#059669,color:#064E3B
    classDef commN fill:#DBEAFE,stroke:#3B82F6,color:#1E3A8A

    style assets fill:#F8FAFC,stroke:#CBD5E1
```

要点：规则只写一份（预检与运行时共用同一校验实现）；受管进程非零退出即终止本机 launch（collector 例外，仅报错）；机载 systemd 负责重启、重启不恢复旧租约。

## 5. 包依赖方向

```mermaid
%%{init: {'theme':'base','themeVariables':{'fontFamily':'system-ui, PingFang SC, Noto Sans CJK SC, sans-serif','fontSize':'13px','lineColor':'#64748B','textColor':'#1E293B','edgeLabelBackground':'#FFFFFF'},'flowchart':{'curve':'basis','nodeSpacing':22,'rankSpacing':36}}}%%
flowchart BT
    core["chaos_core<br/>无依赖"]:::coreN
    interfaces["chaos_interfaces<br/>消息契约"]:::coreN
    assets["chaos_assets<br/>纯配置"]:::supN
    sdk["chaos_sdk<br/>含可选 chaos_sdk_bt"]:::commN
    mqtt["chaos_mqtt"]:::commN
    sensors["chaos_sensors<br/>采集 + 同步板 + 触发配对"]:::supN
    runtime["chaos_runtime"]:::rtN
    data["chaos_data"]:::supN
    skill["chaos_skill"]:::skillN
    agent["chaos_agent"]:::agentN
    bringup["chaos_bringup"]:::rtN
    sim["chaos_sim<br/>可选"]:::optN
    bench["chaos_benchmarks"]:::optN

    interfaces --> core
    sdk --> interfaces
    sdk --> core
    skill --> sdk
    skill --> interfaces
    agent --> interfaces
    mqtt --> interfaces
    mqtt --> core
    runtime --> interfaces
    runtime --> core
    sensors --> core
    data --> assets
    data --> interfaces
    data --> core
    bringup --> assets
    sensors --> interfaces
    sim --> sensors
    bench --> runtime
    bench --> sensors
    bench --> core

    classDef coreN fill:#E2E8F0,stroke:#475569,color:#1E293B
    classDef commN fill:#DBEAFE,stroke:#3B82F6,color:#1E3A8A
    classDef agentN fill:#F3E8FF,stroke:#8B5CF6,color:#4C1D95
    classDef skillN fill:#FEF3C7,stroke:#D97706,stroke-width:2.5px,color:#78350F
    classDef rtN fill:#D1FAE5,stroke:#059669,color:#064E3B
    classDef supN fill:#F1F5F9,stroke:#94A3B8,color:#334155
    classDef optN fill:#FFFFFF,stroke:#CBD5E1,stroke-dasharray:4 3,color:#64748B
```

要点：依赖单向无回边，由 find_package 强制；`chaos_sim`/`chaos_benchmarks` 是可选外围；`chaos_sensors` 收编了原 chaos_time_sync/chaos_camera_trigger 的同步板与触发配对节点，仍不依赖 chaos_core。

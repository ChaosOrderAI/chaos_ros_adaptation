# chaos_ros_adaptation 代码评审报告

**日期**:2026-12-02
**评审对象**:Jetson (`nvidia@192.168.0.247`) 上 `~/chaos_ros_adaptation` 工作区 —— `refactor/sensor-umbrella` 分支 (`e91cf83`) + 52 个未提交修改 + 未跟踪新包 (`go2_semantic_map`、`go2_vlm_nav`、`lingao_ros`)。评审在本地精确 rsync 副本上进行(含 `.git`,可审查全部未提交 diff)。
**方法**:10 个并行评审切面(runtime 核心、运动驱动、SDK/skill/agent、MQTT 桥、数据/资产、传感器/bringup/仿真、语义建图、VLM 导航、外设固件、跨包冗余),共 56 个子代理;每条 high/medium 发现由独立对抗性复核 agent 重读代码尝试证伪(high 级别双票);报告中三处承重事实由评审组织者人工终审。
**结果统计**:31 条复核确认的高/中危缺陷,4 条被证伪(附原因),约 25 条低危未复核项,50+ 条冗余/死代码观察。
**不覆盖**:vendored 上游代码本体(livox_ros_driver2、fast_livo2、scan_planner、OrbbecSDK)——仅审查本地补丁。

---

## 一、High 级缺陷(复核确认)

### H1. `feedback_callback` 在无 GIL 线程上销毁,损坏 CPython 引用计数 —— chaos_sdk
`src/chaos_sdk/src/py_bindings.cpp:242`

`feedback_of()` 把 `py::function` 按值捕获进 C++ lambda,该 lambda 经 `FeedbackHolder` 最终在 **ROS executor 线程**(robot.cpp:1313 `claimed_operation` 析构)、**反馈分发 worker**(feedback_dispatcher.cpp `destroy_job`)、或显式释放 GIL 的 `close()`(py_bindings.cpp:772)上销毁。pybind11 对 `py::object` 析构没有任何 GIL 保护,`Py_DECREF` 与 Python 主线程竞争 → 引用计数损坏、间歇性堆破坏/段错误。这是**文档化 API 的正常热路径**(任何传 `feedback_callback` 的 Python 调用)。已双票复核 + 组织者独立验证全部销毁路径,无任何 GIL 兜底。

**修复方向**:销毁侧兜底——封装 GIL 安全的 deleter(析构时 `py::gil_scoped_acquire`),或将 `py::function` 的所有权转交一个只在持有 GIL 时释放的队列(如 `py::gil_scoped_acquire` 后 move 进待销毁列表)。

### H2. LLM 端点返回形状异常的 200 响应 → 整个 chaos_agent 进程 `std::terminate` —— chaos_agent
`src/chaos_agent/src/llama_client.cpp:127`

`json::parse` 有 try/catch,但随后 `doc.value("choices", ...)`、`choices.front().value("message", ...)` 等提取**不在任何 try 内**——合法 JSON 但形状错误(顶层数组、`{"choices":[null]}`、tool_calls 元素为字符串等)抛 `nlohmann::type_error`,沿 `chat()` → `AgentLoop::run_once` → agent_main.cpp:84 的 **detached 线程**(全程无 catch)逃出 → `std::terminate` 杀进程。未提交的 diff 新增 `api_key`/`model` 参数、明确支持远程 OpenAI 兼容代理,这类代理在上游故障时恰恰会返回 200 + 异形 body。

**修复方向**:chat() 内对字段提取整体 try/catch 并映射为 `response.*` 错误码(这本就是该客户端自己的契约);detached worker 外层加兜底 catch。

### H3. VLM 原地转向死锁:导航链无人执行目标 yaw,且 60 s 超时永不触发 —— chaos_skill × go2_terrain_planner × scan_planner
`src/chaos_skill/src/executor.cpp:813`

VLM 系统提示词要求模型在目标超出视野时输出原地转向 `[0, 0, yaw]`,`navigate_waypoint` 的到达判定要求 `|target_yaw - robot_yaw| ≤ 0.2 rad`。但:terrain_planner 的 `/initial_path` 朝向只取路径切线(纯转向目标 start==goal 退化为单点路径,scan_planner 直接拒绝"至少需要两个不同点"),scan_planner 控制器也只跟踪轨迹切线 yaw——**整条链没有任何环节执行目标 yaw**。更糟的是 VLM 以 ~1 Hz 重发同一目标,每次都撞 `inflight_nav_revision_`(executor.cpp:779)重置 `goal_started`,60 s 超时永不触发。机器人原地冻结直到任务结束——VLM 导航的核心"环顾"行为端到端死锁。双票确认,两票都独立走通了全链。

**修复方向**:在 skill 层处理纯转向目标(不经过 planner,直接对 `/goal_pose` 偏航角做原地旋转控制),或在 terrain_planner 注入目标朝向;in-flight 更新与 timeout 重置解耦(仅在目标实际变化时重置)。

### H4. STM32 同步板固件三个致命缺陷,UART/PPS 全部不可用
`hardware/stm32h7-sync-board/firmware/stm32h7/`(设计阶段代码,按 README 尚未编译部署——但以当前状态完全无法工作)

1. **UART RX 回调模式错误**(`sync_host.c:52`、`main_user.c:67` 同犯):RX 完成回调里用栈变量 `byte` 的地址重新 arm `HAL_UART_Receive_IT`——HAL 只 arm 下一字节,并不把刚收到的字节写入它;ISR 返回后 UART 后续所有字节写入**已销毁的栈内存**(栈破坏),而环形缓冲只收到恒为 0 的局部变量。主机配置帧、NMEA 时间馈入全部为死路。双票确认。
2. **PPS 捕获读错寄存器**(`main_user.c:51`):TIM5 从模式复位下,边沿把间隔锁存进 **CCR1** 并把 CNT 清零,但代码把实时 CNT(≈ISR 延迟,几十 tick)传给 `sync_pps_on_capture` → 永远通不过 1 s 容差 → 永久 HOLDOVER。且捕获检测走的是 update 中断而非 CC1(全仓库无 `HAL_TIM_IC_Start_IT`)。双票确认。
3. **TIM5 时基常量错 10×**(`sync_pps.c:14`):PSC=23 @ 240 MHz → tick=100 ns,但固件按 `SYNC_PPS_TICK_NS=10`、1 秒=1e8 tick 算;CUBE.md 的 ARR=99,999,999 实际是 10 秒不是 1 秒。即使修好上一条,容差窗口也永远不匹配。双票确认。

另有三处**编译/链接级失败**(见 M-固件节)和若干中危逻辑缺陷——该固件需要一轮系统返工,见第六节建议。

### H5. Lingao 位姿链把 IMU 系坐标当车体系用,叠层误差约 0.14 m/0.29 m/25°
`src/go2_slam_backend/src/slam_backend_node.cpp:384`

FAST-LIVO2 发布的是 **IMU 系**原始位姿。Go2 的 URDF 恰好 base_link 即 IMU,但 Lingao 的 `imu_link` 相对 base_link 偏移 xyz(0.14, 0, 0.24)、俯仰 25°。`publish_body_pose` 只叠加 base_footprint→base_link 静态边,少了 imu_link→base_link 安装变换,`/body_pose`、`/odom`、`odom→base_link` TF 全部错。同时 `base_to_ground=0.055` 让 `/slam/occupancy` 对低于 ~32 cm 的障碍(门槛、楼梯沿)失明。**复核的重要补充**:当前部署中 backend 的动态 `odom→base_link` 广播与 robot_state_publisher 静态边冲突,`lookupTransform` 会在启动 ~100 ms 后失败,`closed_loop_controller` 的 0.5 s odom 超时把机器人**停住**(保守失效),所以当前形态是"机器人不动"而非"错位驾驶";但修复 TF 冲突后,该框架错误立即升级为碰撞风险,且 scan_replan 的双圆柱碰撞模型、目标完成判定全部建立在这位姿上。

**修复方向**:`base_frame` 应配为 `imu_link`(或显式应用安装逆变换);消除 TF 双发布冲突;占用栅格 z 过滤改用真值。

---

## 二、Medium 级缺陷(复核确认,按子系统)

### 控制与 skill 层

**M1. stop 信号到 planner 的路由三重失效** — `src/chaos_skill/src/server_ports.cpp:187`
取消发布的是 volatile QoS 的空 `/initial_path`,而 scan_replan_fsm.cpp:101 订阅要求 transient_local(QoS 不兼容,**根本送不到**);就算送到,scan_replan_fsm.cpp:380 显式忽略空 Path;terrain_planner 的 1 s 定时器还会重发旧路径。任何把 planner cmd_vel 直驱机器人的接线下,急停后机器人继续驶向旧目标。go2_v1_bridge 的 `stop_move`/`nav_cancel` 共享同一套死设计。

**M2. `hold` 技能是空操作** — `src/chaos_skill/src/executor.cpp:1046`
空闲时立即返回成功、什么都不发布;导航中则被 `skill.busy` 拒绝(hold 无 `allow_inflight_update`)。VLM 决定"保持不动"时机器人继续走向原路标——与决策意图恰好相反。

**M3. ExecuteSkill 取消打错目标,且 CANCELED 状态不可达** — `src/chaos_skill/src/skill_server_main.cpp:169`
`on_cancel` 无条件 `executor_->request_cancel()`,不校验是哪个技能在跑;接受时 busy() 检查与 execute() 里的实际预留之间存在 TOCTOU,取消"陪跑"目标会误杀"获胜"目标的技能。另外 `run_goal` 从不调 `handle->canceled()`(CANCELING 仍 is_active),每个被取消的 goal 都以 ABORTED/SUCCEEDED 收场,客户端 `classify_result` 报 FAILED 而非 CANCELED——行为树无法区分主动取消与失败。

**M4. 第二个急停意图在 ROS executor 线程上同步 join 第一个急停线程** — `src/chaos_skill/src/intent_ingress.cpp:357`
被 join 的线程阻塞在 `robot_->stop().get()`(最长 ~5 s,idle-stop 路径 ~15 s),期间节点所有订阅/action 回调全部停摆——恰恰发生在最需要响应的急停场景。

**M5. 跨 planner 目标劫持:`agent:<asset>` 源标签撞车** — `src/go2_vlm_nav/src/vlm_navigator_node.cpp:629`(+ `chaos_agent/src/agent_loop.cpp`)
go2_vlm_nav 与 chaos_agent 发出的 SkillIntent 源标签字节级相同(`"agent:"+asset_id`、`control_token` 均为空)。Executor 的 same-source in-flight 更新校验(executor.cpp:449/483)因此无法区分两个 planner:chaos_agent 与 vlm_nav 同时对一个 asset 跑时,一方会静默改写另一方的在飞导航目标。文档拓扑允许多 planner 并存,没有任何 launch/config 防线。复核确认。

**M6. SkillServer 与 IntentIngress 互相持有,shutdown 路径整体不可达(衍生发现)**
`src/chaos_skill/src/skill_server_main.cpp:129` + `src/chaos_skill/include/chaos_skill/intent_ingress.hpp:104`
两个被证伪的发现(见第三节)共同暴露了这个根因:`SkillServer` 以 `unique_ptr` 持有 `ingress_`,而 `IntentIngress` 以 `shared_ptr<Node>` 回持 SkillServer 节点 —— **shared_ptr 循环引用,`~SkillServer` 永远不执行**。结果:整个节点孤岛泄漏,`ingress_->stop()`、worker join、`Robot::close()` 全部不会运行;进程靠 exit 直接死掉,在飞技能被硬切断(运动兜底依赖 lease 过期,约 10 s 窗口)。原 H 级 UAF 发现形式上不可达,但这本身就是缺陷。组织者已人工核实循环引用成立。

### MQTT 桥

**M7. v1 bridge 按信封自报 channel 分派,而非真实到达 channel** — `src/go2_v1_bridge/src/commands.rs:48`
`dispatch()` 用 `cmd.channel`(任意文本字段)决定权限,回复却按真实到达 channel 路由;唯一的一致性检查是 release 构建里被编译掉的 `debug_assert_eq`。只要 broker ACL 允许写最低权限的 `mgmt_cmd`,就能伪造 `{"channel":"cmd","command":"move"}` 触达运动通道,通道隔离形同虚设。

**M8. DedupLedger 重放不看命令内容,冲突命令被静默吞掉** — `src/go2_v1_bridge/src/main.rs:367`
重复 `request_id` 直接重放缓存的成功响应且不比较命令体。README 承诺"冲突意图应被拒绝"。场景:平台用同一 id 先发 `move` 后发 `stop_move`——stop 永不发布,平台却收到"已接受"。**复核确认,且指出去重 TTL(120 s)短于命令最大有效期(300 s)这一结构性窗口**。

**M9. `expected_boot_id` 解析后从不校验,桥重启后过期命令可重放** — `src/go2_v1_bridge/src/envelope.rs:154`
`boot_id` 只用于 online/offline 时间戳;DedupLedger 是纯内存的,重启即丢。有效期 300 s 的命令在桥重启(或 120 s TTL 过后)被 broker/平台重投时会**再次执行**。`cancel_parent_id`/`cancel_root_id` 同样解析即弃。

### 建图与导航

**M10. 回环优化在 executor 回调内稠密求解 6(N-1)² Hessian,冻结整个节点数秒** — `src/go2_slam_backend/src/se3_graph.cpp:168`
稠密 LDLT + 每因子每迭代 12 次全量位姿拷贝,经 `try_loop → consider_keyframe → on_odometry` 在单线程 executor 的节点级互斥锁内同步执行。N≈500 关键帧(约 10 分钟建图)时每次回环冻结 20 Hz TF、占用栅格、`/body_pose` 数秒,DDS 队列深度 5 的云帧被丢弃,导航中触发保守停车或更糟——恰恰发生在应用回环校正的时刻。

**M11. 体素流哈希表无冲突解决,3 cm 体素互相驱逐** — `src/go2_semantic_map/go2_semantic_map/web/live_livo_bridge.py:215`
2²¹ 槽直映射哈希,不同 key 撞槽即覆盖(行 250-252),与类契约"已建图房间永不丢失"直接矛盾。复核指出碰撞在 ~10 万体素(一个房间)就出现,远早于原估 50 万:导出 PCD 出现随机孔洞、体素扫描间闪烁、语义上色错位,且统计里不可见。

**M12. AsyncColmapRecorder.clear() 与 worker 无同步,旧数据写入新数据集** — `src/go2_semantic_map/go2_semantic_map/web/live_livo_bridge.py:349`
网页点 Clear 时 worker 可能正在 `imwrite`/追加 `images.txt`:清前关键帧落进重置后的数据集,`_saved_count` 竞态复位导致同一 IMAGE_ID 两行不同位姿——COLMAP 输入静默损坏,所有异常被 `except: pass` 吞掉。

**M13. VLM 地标坐标系错:map→odom 强制按单位阵处理** — `src/go2_vlm_nav/src/vlm_navigator_node.cpp:772`
默认 `goal_frame=odom` 且 `goal_frame != map_frame` 时 `lookup_map_from_odom()` 直接返回单位阵,而语义地图的地标是 **map 系**(回环校正后 map→odom 为米级非零)。任何回环闭合后,VLM 拿到的地标相对坐标错掉整个校正量——默认配置下语义导航静默误导。复核确认无任何钳制/回退。

**M14.  elevation planner 障碍永不衰减** — `src/go2_terrain_planner/src/elevation_planner.cpp:69`
`low_n -= low_n / 4` 整数除法使计数 ≤3 永不衰减,而 `min_count` 恰为 3——达到过证据阈值的格子永久锁死;且衰减只在 `insert()` 内运行,离开视野的格子从不衰减。行人走过留下的幽灵障碍永久影响规划,累积到节点重启。

**M15. planner 速度话题名默认不匹配,机器人永远收不到速度** — `src/go2_bringup/launch/stack.launch.py:59` ↔ `src/go2_vlm_nav/launch/vlm_nav.launch.py:87`
stack 默认控制器输出 `/cmd_vel`(无任何订阅者——真机 Go2 驱动消费的是 `/go2/cmd_vel` 上的 `DriverVelocityCommand`),vlm_nav 默认桥接订阅 `/planner/cmd_vel`。默认参数启动整条链:路标规划照跑、技能层收不到 twist、`navigate_waypoint` 60 s 超时(或因 M3 的 in-flight 重置而永不超时)。文档写 `/planner/cmd_vel`,两个 launch 都是文档化独立入口。

**M16. gemma4 llama-server 内存兜底失效** — `scripts/start_gemma4_orin_server.sh:63`
`systemd-run --user` 探测失败(Jetson 无登录 linger 的常见情况)时静默 fallback 到无 cgroup 上限的直接 exec,且第 57 行仍打印 "MemoryMax=8500M"。15 GiB 统一内存上,KV cache 激增 + SLAM 栈可把 OOM killer 引向 fast_livo2 或 chaos_runtime——机器人运动中。另:头部注释仍写 5.5G(陈旧)。

### 传感器与时间同步

**M17. 触发-帧配对跨周期错标一整个触发周期** — `src/chaos_sensors/src/trigger_pair_node.cpp:163`
帧只与 `max_age_ms` 内"最新"触发配对,**无触发代数校验**:端到端延迟(曝光+传输+驱动缓冲)落入 (P, P+max_age] 时,帧被打上下一周期的边沿时间戳(10 Hz 下错 100 ms)。文件头注释声称"晚到的帧不会继承下一个边沿"——该延迟窗口下恰为假。FAST-LIVO2 用错误时间戳做运动补偿:0.5 m/s 时 5 cm 系统性扫描形变,且诊断计数完全正常、不可见。复核确认:即便 5 ms 曝光,Jetson 上 55-85 ms 的固有管线延迟加排队即可跨入窗口。这是**物理后果最大的中危项**。

**M18. mono16 热成像先压缩后定标,输出全黑/饱和** — `src/chaos_sensors/src/thermal_fusion_node.cpp:242` + `thermal_cloud_node.cpp:212`(同一缺陷两处复制)
配置固定 `thermal_min/max` 时,缩放施加在已被 255/65535 压到 8 bit 的图像上,双重量化且常全饱和。定标必须先于压缩。未复核(low 级),但两个文件同一缺陷说明复制粘贴已漂移。

### 固件与硬件(H4 之外)

**M19. 三处编译/链接级失败** —— 复核确认
- `main_user.c:57/64`:`HAL_UART_RxCpltCallback` 同一编译单元定义两次 —— 编译失败。
- `sync_trigger.h:12`:`g_sync_channels`/`g_sync_plans` 只 extern 无定义 —— 链接失败。
- `hardware/orin-nx-carrier/dts/orin-nx-carrier-sync.dtsi:38`:`TEGRA234_MAIN_GPIO(GPIO, N)` 字面量 `GPIO` 不存在该端口宏 —— dtc 编译失败;即便改了,模块引脚名与 main-GPIO 偏移也不是 1:1,需查 pinmux 表。

**M20. 帧重同步逻辑在错误字节上重启** — `sync_host.c:83`
只在 0x5A 上伪造帧头,从不在 0xA5 上重启;一个噪声字节可吞掉整个合法 CONFIG 帧(无 ACK、无诊断)。

**M21. UTC 日期合成错误** — `sync_time.c:157`
RMC 的 ddmmyy 日期字段从不解析,日期取自 DS3231 RTC:新板/电池没电时 UTC 差数天甚至数十年,或 UTC 日界附近整好差 24 h(salvage 补充)。全程无任何合理性检查,状态标志仍显示有效。

**M22. PPS 丢失在遥测中不可见** — `main_user.c:122`
`pps_age_ms` 硬编码 0,老化钩子全是空 stub。PPS 断开后状态永远 LOCKED,主机继续信任已自由运行的时钟。

### 其他

**M23. SkillRequest 文档契约不符:文档说"只校验不执行",实际立即执行** — `docs/agent-skill-layer.md:53` ↔ `src/chaos_skill/src/skill_server_main.cpp:282-289`
文档原文:"校验 token 在当前 hub 下是否可发(**不发执行**)";代码在 detached 线程里 `executor_->execute()` 并返回 `accepted=true`。按文档做dry-run 可行性检查的调用方会**意外驱动机器人运动**。组织者已人工核实(第一轮发现,第二轮未覆盖)。另有 busy() 竞态:快速两次调用都回 accepted 但只有一个执行。

**M24. OTA 会被无关的遥测中断误杀** — `src/chaos_runtime/src/coordinator.cpp:1054`(low 级未复核,但后果严重故收录)
里程计中断 >2 s(机器人 WiFi 漫游、或被更新的驱动栈重启,都是升级期间的常态)→ tick() 触发 NOT_READY halt → `harvest()` 调 `ota_->cancel()` —— 写到一半的固件镜像。OTA 应与运动 halt 解耦。

**M25. 感知层 arrive 判定坐标系不一致** — `src/chaos_skill/src/executor.cpp:805`(low 未复核)
`goal_frame=map` 时,arrive 检查直接用 map 系目标对比 odom 系 `/body_pose`,回环校正后到达判定错掉整个 map→odom 偏移。

---

## 三、证伪项(负结果,同样重要)

**F1. Go2 驱动关闭期 SDK 回调 UAF —— 证伪**(`src/chaos_runtime/src/go2/unitree_sdk_backend.cpp:108`)
两位复核 agent 分别通过**阅读上游源码 + 反汇编两个平台(x86_64/aarch64)的预编译 libunitree_sdk2.a** 证明:`subscriber_.reset()` 沿 `~DdsTopicChannel → ~DdsReaderListener` 同步执行,`MutexCond::Wait(0)` 为无限期阻塞等待,队列线程退出(即用户回调返回)后才返回——因为 backend 用 queuelen=1 订阅,回调只可能在该线程上。代码注释里"按值捕获所以安全"的理由确实是谬误,但结论在真实代码路径上成立。**教训**:humanoid 侧的 TelemetryGate 防的是另一个 SDK,不能照搬推断。

**F2. v1 bridge `/cmd_vel` 无 watchdog 导致无限行驶 —— 证伪(当前接线),但留两条真缺陷**
`src/go2_v1_bridge/src/main.rs:410` 确实单次无界发 Twist、expires_at 解析后从不执行——但复核端到端证明:**当前仓库里没有任何东西把 `/cmd_vel` Twist 桥到宇树执行器**(docs/go2-slam-agents.md:"nothing bridges it to the Unitree API yet";真机驱动消费 `/go2/cmd_vel` 上的 `DriverVelocityCommand` 且强制单调期限),所有现存 Twist 消费者(sim、kinematic_sim)都自带回零超时。遗留两个真问题:(a) `cmd/move` 返回 `accepted:true` 但**机器人根本不动**——比跑飞更隐蔽;(b) 一旦未来把 `/cmd_vel` 桥进宇树 API,缺失的期限/看门狗立即变成活的安全 bug,应在桥接落地前修掉。

**F3. SkillServer 析构期 UAF —— 形式上证伪**(`src/chaos_skill/src/skill_server_main.cpp:175`)
detached 线程捕获裸 `this` 属实,但 M6 的循环引用使 `~SkillServer` 永不执行——UAF 不可达是因为对象永不析构。真实后果转移到 M6(孤岛泄漏 + 硬切断在飞技能)。

**F4. IntentIngress::stop() join 挂数分钟 —— 同上,证伪**
`intent_ingress.cpp:95` 的 join 确会阻塞到 action timeout,但该路径随循环引用永不调用。进程是"立刻死、放弃在飞运动",而非"挂几分钟"。

---

## 四、低危/未复核清单(摘要,供排查)

| 位置 | 问题 |
|---|---|
| `chaos_runtime/src/runtime_node.cpp:631` | 接受握手超时与 executor 饥饿交织:TIMEOUT 结果丢失或 RCLError 逃出 executor 线程杀进程 |
| `coordinator.cpp:541` | velocity() 校验顺序违反 control.hpp 契约:坏 lease 先收到 BUSY/NOT_READY 而非 NO_CONTROL,客户端 lease 重获取逻辑失效 |
| `runtime_node.cpp:199` | robot_runtime 不像两个驱动节点那样校验 ros_domain_id,错域静默启动 |
| `asset_config.cpp:119` | namespace 未校验为绝对 ROS 命名空间,`"robot1"` 过 preflight、运行时静默错路由 |
| `chaos_skill/executor.cpp:731` | `timeout_s` 只钳下限且无 schema,LLM 幻觉值可永久占用执行器与 lease |
| `chaos_agent/agent_loop.cpp:589` | skill server 死后 agent 永久 wedge,无放弃/重试路径 |
| `agent_loop.cpp:370` | teammates_ 无界增长,任何同名 topic 发布者可注入 |
| `chaos_mqtt/gateway_node.cpp:338` | 非 UTF-8 字符串使 json dump 抛异常逃出回调,gateway 在重启循环中反复崩于同一条消息 |
| `chaos_mqtt/adapter_config.cpp:50` | chaos_announcement 用 `latest` 投递语义,断链期间公告互相覆盖/丢弃 |
| `chaos_mqtt/transport/mqtt.rs:616` | 反压窗口内 QoS 0 消息被静默 `continue` 丢弃,无日志 |
| `chaos_mqtt/transport/forwarding.rs:236`(salvage) | 限速窗口内第二个 terminal 事件覆盖第一个,违反"terminal 必达"承诺 |
| `chaos_mqtt/adapter_config.cpp:116` + `config.fleet.robot.example.json:32` | 命令 topic 三处不一致(`robots/<id>/commands` vs `robots/<name>/command` vs `robot.command` 路由键),按文档接线的平台命令静默无路由 |
| `go2_v1_bridge/main.rs:275`(salvage) | shutdown_tx 从不触发、无信号处理器:Ctrl-C 后 retained "online" 状态永不清除,平台看到僵尸在线 |
| `chaos_data/controller.cpp:156` | chrony 探测时间戳取探测前而非完成后,reference_age 系统性低估,边界样本被错误放行 |
| `chaos_data/recorder_supervisor.cpp:449` | posix_spawnp 无 close-on-exec 机制,worker 继承 journal fd 与 DDS socket |
| `chaos_data/session.cpp:340` | 段号 ≥10000 时 padding 计算下溢抛 length_error,录制永久失败 |
| `chaos_data/recorder_supervisor.cpp:202` | 析构 close+SIGTERM 同毫秒发出,worker 的 EOF 冲刷路径不可达,~64 MiB 缓存袋数据可丢 |
| `chaos_sensors/time_sync_node.cpp:322` | 有姿态四元数时协方差留全零(REP-145 语义=无限置信),下游 EKF 被坏样本锁死 |
| `chaos_sensors/time_sync_node.cpp:64`、`trigger_pair_node.cpp:208` | 时间戳构造默认 RCL_SYSTEM_TIME,use_sim_time 回放时减法抛异常 |
| `chaos_sensors/launch/trigger_pair.launch.py:14` | launch 默认 `missing_trigger=arrival` 覆盖节点的安全默认 `drop`:未同步帧以到达时间戳冒充同步帧 |
| `go2_slam_backend/slam_backend_node.cpp:438` | 同一帧云可被多次关键帧化,0.2 s 运动烘焙成畸变,回环后画鬼墙 |
| `lingao_ros/lingao_bringup/launch/bringup.launch.py:50` | `'imu_frame_id': 'imu_frame_id'` 字面量错误,EKF 永久丢弃全部 IMU 数据 |
| `go2_vlm_nav/vlm_navigator_node.cpp:381` | `consecutive_vlm_failures_`/`step_seq_` 跨线程无锁读写(UB) |
| `go2_vlm_nav/vlm_navigator_node.cpp:245` | 订阅 `/semantic_map/scene_graph_json`,但仓库内无人发布——活更新路径是死代码 |
| `sync_trigger.c:22` | TIM1(APB2,PPRE2=/1)实际 120 MHz 而非 240 MHz,IR 触发频率减半 |
| `sync_trigger.c:83`(salvage) | TIM1 是高级定时器,`HAL_TIM_OC_Start` 不置 BDTR.MOE,IR 通道无输出 |
| `sync_host.c:106`(salvage) | 帧类型从不校验,任何 CRC 合法帧都被当 CONFIG 解释 |
| `sync_time.c:129`(salvage) | `double nmea_s` 在 ISR 写、主循环读,无 volatile/临界区,32 位 MCU 上可撕裂 |
| `sync_pps.c:42` | 首个边沿即 LOCKED,绕过 3 样本校验;噪声毛刺可谎报锁定 |
| `orin-nx-carrier/dts:29` | EEPROM 节点挂在根下而非 `&i2c_c` 内,at24 永不 probe |
| `orin-nx-carrier/tools/gen_connections.py:372`(salvage) | NMEA 3.3V→1.8V 分压错网:Orin UART2_RXD(1.8V 域)直驱 3.3V 信号,**硬件级风险** |
| `CUBE.md:36`(salvage) | TRGO 再锚定在本地秒而非真实 PPS 沿,±20 ppm 晶体 → 绝对对齐误差 20-40 µs,与文档 <150 ns 预算差两个数量级 |
| `deploy/start-edge.sh:44`(salvage) | `ROS_AUTOMATIC_DISCOVERY_RANGE` 是 Iron+ 机制,Humble 上无效;`LOCALHOST` 配置实际不起作用 |
| `host_test/test_sync_core.c:190,147` | 负例测试读未初始化内存;30 Hz 周期检查 `err < 1000` 永远为真( vacuous ) |
| `chaos_sim/tools/viewer.py:23` | viewer 不支持新加的 `lingao` 模型 |

---

## 五、框架冗余分析(按收益排序)

### R1. 两套并行车载 planner 实现 + 五个 goal 生产者 【需 Owner 决策,最高结构收益】
`chaos_agent`(agent_loop.cpp 929 行)与 `go2_vlm_nav`(~2100 行)是两个独立的"LLM→token→SkillIntent"循环,共用同一 llama 端点、同一 skill_intent 话题、**同一源标签**(M5 的祸根)。go2_vlm_nav 复用了 chaos_agent 的 LlamaClient 但重写了决策循环/提示词/记忆/Hub 跟踪。下游 `/goal_pose` 与 `/initial_path` 的生产者多达五个:skill ServerPorts 桥、vlm_nav direct_goal、terrain_planner、scan_planner reference_path_publisher.py、lingao_frontier_explorer.py、go2_v1_bridge。**建议**:选定一个 planner(vlm_navigator 功能更全,或把 VLM 导航作为可配置 observer 折回 chaos_agent),其余删除;每个部署指定唯一 goal 生产者。可省 900-2100 行 + 2-4 个冗余生产者。**风险**:vlm_nav 尚未在硬件充分验证。

### R2. 双 MQTT 命令入口,v1 桥绕过 lease 仲裁红线 【需 Owner 决策】
chaos_mqtt C++ gateway(~2900 行,信封校验/时钟偏移/TTL/去重/lease 集成)与 go2_v1_bridge(~1073 行 Rust,同概念管线)并行。更关键的是 **v1 桥直写 `/cmd_vel`、`/initial_path`、`/goal_pose`,完全绕过 chaos_runtime 的 lease 仲裁、速度校验与 stop 屏障**——违反 docs/architecture.md:250 "控制只能经框架入口"的不变量和 vlm-navigation 文档自己的红线。`cargo_runner.cmake.in` 两份 90% 相同属确认重复。**建议**:明确平台保留哪个协议;无论哪个赢,v1 桥的原始 cmd_vel 旁路必须与 lease 仲裁调和。

### R3. 确认死代码(零风险删除)
- `src/go2_slam_backend/src/obstacle_cloud_node.cpp`(114 行)——CMakeLists 自己注释"尚无消费者",无任何 launch 引用。
- `src/chaos_data/chaos_data/rosbag_compat.py` + `test_rosbag_compat.py`(~246 行)——Python 包根本不安装,测试导入不存在的模块,迁移遗留纯死重。
- `src/chaos_sdk/sdk_core.cpp:150` `lease_transition()`——全仓库零调用,被 `lease_cache_transition` 取代。
- `chaos_agent` `request_stop()/stop_requested_`——无调用方。
- `backend.cpp:36` `createBackend()`——无调用方的包装。
- `yaw_speed` 字段——从 SDK 消息提取、校验、传递四段管道,无任何消费者。
- `chaos_mqtt` action observation 三路死分支(navigation/takeoff/land pool 与反馈订阅,dispatch 已路由到 send_skill)——数百行。
- `chaos_mqtt/transport` Rust `send_event` 事件路径——`#[allow(dead_code)]`,event_topic 硬编码为空。
- `protocol.cpp:20` `kNameSegmentPattern`——死静态。
- `urdf_api.update_lingao_mounts` 的 republish 参数——`publish_static_mounts` 从不实现,永远 False。
- `sync_core.c` `sync_channel_oc_compare()` + 指纹脉冲机制——固件无人调用,仅 host_test 演习。
- `hardware` `sync_board_on_pps_capture()` 双捕获入口——接上则 PPS 双计数。

### R4. Go2 与人形驱动 ~210 行近乎逐字重复
`go2_driver_core.cpp:219-352` 与 `humanoid/driver_core.cpp:179-267` 的 acceptCommand 校验链(~90 行)、两边的 step watchdog 状态机(~120 行)——**安全关键状态机的两份拷贝已经开始 subtle 漂移**(go2 在锁内重读时钟,humanoid 复用入口读数)。Stamp/VelocityCommand 传输类型也定义了两遍。必须合并为共享参数化实现。

### R5. 重复小工具(单条收益小、执行琐碎,但都在漂移)
`ros_stamp.hpp` 字节级重复(chaos_runtime vs chaos_sensors);`monotonicNs` 本地重实现 ×5(全部已依赖 chaos_core);yaw/四元数转换 ×5(agent_loop、server_ports、executor、pose_sync_buffer + scan_planner tf2);stamp→ns 内联转换 ×2 绕过 chaos_core 校验;PCD 解析 ×2;voxel key 打包 ×3;位姿时间戳插值 ×3( Eigen slerp / C++ / Python );OpenSSL sha256 样板 ×3;`ScopedFd` RAII ×2;UTF-8 校验 ×2(强弱不同!);canonicalize-with-fallback ×3;hostUs() ×2(有符号性已漂移);colormapId/percentileStretch ×2(同一 mono16 bug 已经因此复制到两处——M18 是活例)。

### R6. 词汇表三重簿记
技能的 capability 在三处声明且可漂移:词汇表 JSON、`capability_of()` 硬编码表(executor.cpp:238)、dispatch if/else 链(executor.cpp:608)——JSON 声明不驱动任何分派,新增技能必须三处同改,漂移不可见(已经发生:navigate_waypoint 只在一个 JSON 里)。应改为 vocabulary 驱动的表分派。

### R7. 三层并行 bringup 【需 Owner 决策】
chaos_bringup 资产驱动 planner(带 preflight 验证)、`go2_bringup/stack.launch.py`(硬编码 SLAM 栈)、bash 脚本族(start_full_livo_stack.sh 等)各自启动重叠子集,每个新脚本把 DDS domain 与启动顺序知识重新编码进 bash。是最大的组织性收益,但脚本里固化了 launch planner 尚不能表达的硬件顺序知识,需 owner 决策取舍。

### R8. 三条独立数据集记录管线
chaos_data(rosbag2+审计+导出)、vlm_nav dataset_recorder.cpp(182 行)、语义地图 COLMAP 记录器——三个独立 dataset writer,无共享 session/audit 契约。

### R9. 文档与仓库卫生
- README.md:107 与 docs/file-structure.md 仍把 `chaos_time_sync` 描述为活包——已在 819ca78 并入 chaos_sensors;file-structure 的包数/脚本数均过时,三个新包缺席所有结构文档。
- 仓库根已提交 scratch 文件:`build_merge_scratch_driver_bench.yaml`、`build_merge_scratch_rate_probe.py`(commit 信息自称 scratch)。
- `chaos_assets/cli.py` 与 `asset_config_main.cpp` 双 CLI 前端;`inventory.py` 与 `__init__.py` 重复导出。
- `run_shaoxing_go2.sh` 等三个 9 行 wrapper 只差环境变量。
- `chaos-edge.service` 与 vehicle_002 版逐行复制且已漂移(PYTHONNOUSERSITE 只在一处)。
- Jetson 工作区杂物:`clash-for-linux/`(199M)、`livo_stack_run.log`(11M)、`maps/`(522M)、`mobileclip_blt.ts`(572M)——建议挪出仓库目录或确认 gitignore 覆盖。

---

## 六、修复优先级建议

**第一梯队(安全/崩溃,本周)**:
1. H1 GIL 销毁 bug——任何用 feedback_callback 的 Python 客户端都在踩雷。
2. H3 纯转向死锁——VLM 导航核心功能 currently dead,且修复面明确。
3. M1 stop 三重失效 + M15 话题名不匹配——急停与速度通路是 navigation 上线的硬前提。
4. H2 llama_client 异常逃逸——一行 try/catch 级别的修复成本,换进程不死。
5. M17 触发配对跨周期——FAST-LIVO2 数据质量静默受损,加触发代数校验即可。

**第二梯队(正确性,两周内)**:
H5 Lingao 框架错(修 TF 冲突前必须先修这个)、M5 planner 撞车、M6 循环引用(修 shutdown 语义)、M7/M8/M9 v1 桥三连、M24 OTA/遥测解耦、M23 SkillRequest 契约(二选一:改代码为只校验,或改文档+重命名)、M13/M14。

**第三梯队(固件返工)**:
STM32 固件目前无法编译、无法链接、核心逻辑全错——建议作为独立任务系统返工(UART 回调模式、CCR1 捕获、时基常量、MOE、缺失定义、帧解析),并先让 host_test 真正能编译固件再谈部署。同步板 web 配置工具链(SimpleSensorSync Studio)可作为临时替代验证路径。

**冗余收敛**:R3 零风险死代码可立即删;R4 驱动合并是安全关键项,应排进下一次驱动改动;R1/R2/R7 需要 Owner 决策,建议在下一次架构会上定。

---

*评审执行:Claude(Opus 5.5)× 56 个子代理;对抗性复核 high 双票/medium 单票;关键裁决经组织者人工终审。评审副本:`/home/yunze/chaos_ros_jetson_review`(快照时间 2026-12-02,之后 Jetson 上的新改动不在其内)。*

# 双板协同部署指南：Intel NUC（FAST-LIVO2 + SLAM 导航）+ Jetson Orin NX（Gemma4 VLM）

本文档说明如何将本仓库拆分部署到两台机载计算平台，并通过**单独的千兆以太网口 + 固定 IP 的 DHCP（MAC 静态租约）**进行桥接互联：

- **Intel 12代 i5 NUC（建图与控制主控板）**：负责全部传感器驱动（Mid-360 / 海康相机 / 同步板）、`fast_livo2`、`go2_slam_backend`、`go2_terrain_planner`、`scan_planner`、`closed_loop_controller`、`chaos_skill` / `chaos_runtime` 以及 `vlm_navigator_node`（曝光时刻位姿 SLERP 插值、360° 激光自由扇区提取、L0–L3 安全门控）。
- **Jetson Orin NX（VLM 推理专机）**：独享 GPU 与 16 GiB 统一内存，专职运行 Gemma4 E4B 多模态推理服务（`llama-server`），消除单机与 SLAM 抢内存引发 OOM 的风险。

---

## 1. 架构与网口拓扑

```text
[传感器网口 192.168.123.0/24]                 [单独互联 ETH 口 10.42.0.0/24]
  Mid-360 (.132)                                  (千兆全双工 + 固定 IP DHCP)
  海康相机 (.64, MTU 9000)      ┌──────────────────────────┐         ┌─────────────────────────┐
  同步板 (.188)  ──(NIC 1)──▶   │  Intel 12代 i5 NUC       │         │  Jetson Orin NX         │
  底盘串口/网口                 │  ROS 2 DDS 锁死在 lo     │ ──HTTP─▶│  llama-server (:8081)   │
                                │  · FAST-LIVO2 + SLAM     │ ~60 KB  │  Gemma4 E4B (CUDA INT4) │
                                │  · Terrain/Scan Planner  │ @1-2Hz  │  (DEDICATED_VLM=true)   │
                                │  · vlm_navigator_node    │ ◀─JSON──│  10.42.0.2 (DHCP固定)   │
                                │  10.42.0.1 (DHCP Server) │  <100B  │                         │
                                └──────────────────────────┘         └─────────────────────────┘
```

### 为什么推荐「单独网口 + 仅走 HTTP 推理」（模式 1）
1. **带宽极小、零抖动**：`vlm_navigator_node` 在 NUC 本机完成去畸变缩放（`640×536` JPEG ≈ `45–65 KB`）与激光扇区提取，千兆网口传输耗时 `< 1 ms`，总带宽 `< 1 Mbps`。
2. **严守传感器网段隔离红线**：NUC 上的 ROS 2 DDS 依然锁死在 `lo`（`ROS_AUTOMATIC_DISCOVERY_RANGE=LOCALHOST`），绝不污染 `192.168.123.0/24` 上的 Livox Mid-360 与海康 GigE 相机流量。
3. **免跨机时间戳对齐**：`t_img` 曝光时刻位姿插值与 L0–L3 几何碰撞回退全部在 NUC 本机完成，Orin 只做无状态推理。

---

## 2. 单独网口配置（固定 IP 的 DHCP）

NUC 在单独网口上通过 NetworkManager `shared` 模式运行 DHCP Server（固定本机 `10.42.0.1/24`），并写入 `/etc/NetworkManager/dnsmasq-shared.d/chaos-dual-eth-static.conf` 按 Orin 的 MAC 地址永久绑定固定 IP `10.42.0.2`。

### Step 1：在 Orin NX 上查看互联口 MAC 地址
```bash
ip -br link show
# 记下插网线的网口名与 MAC，例如 eth0 / 48:b0:2d:aa:bb:cc
```

### Step 2：在 NUC 上配置固定 IP 的 DHCP Server
> 脚本内置安全红线：如果目标网口正承载 `192.168.123.0/24` 传感器网段，脚本会直接拒绝修改。

```bash
# Ubuntu Server 若未装 dnsmasq-base，先安装：
sudo apt-get update && sudo apt-get install -y dnsmasq-base

# 先 --dry-run 预览，确认网口名与 MAC 无误
./scripts/setup_dual_board_eth_dhcp.sh \
  --role nuc --iface enp2s0 --orin-mac 48:b0:2d:aa:bb:cc --dry-run

# 正式应用（默认 NUC=10.42.0.1/24，Orin 固定分配 10.42.0.2）
sudo ./scripts/setup_dual_board_eth_dhcp.sh \
  --role nuc --iface enp2s0 --orin-mac 48:b0:2d:aa:bb:cc
```

### Step 3：在 Orin NX 上配置单独网口为 DHCP 客户端
```bash
# 默认设置 ipv4.never-default=yes（避免抢占 Orin 自己的 Wi-Fi 路由）；
# 如需让 Orin 通过 NUC 的 NAT 共享上网，可追加 --default-route
sudo ./scripts/setup_dual_board_eth_dhcp.sh \
  --role orin --iface eth0
```

---

## 3. 启动与验收

### Step 1：在 Jetson Orin NX 上启动专机 Gemma4 VLM
手动启动：
```bash
DEDICATED_VLM=true HOST=0.0.0.0 PORT=8081 \
  ./scripts/start_gemma4_orin_server.sh
```
> 专机模式默认自动放宽：`MemoryMax=12000M`、`MemorySwapMax=0`、`--ctx-size 2048`、`--image-max-tokens 256`（也可通过环境变量微调）。

如需开机自启，可使用模板 [deploy/dual-board/gemma4-vlm.service](../deploy/dual-board/gemma4-vlm.service)：
```bash
sudo cp deploy/dual-board/gemma4-vlm.service /etc/systemd/system/
sudo systemctl daemon-reload
sudo systemctl enable --now gemma4-vlm.service
```

### Step 2：在 Intel NUC 上一键验收链路与推理延迟
```bash
./scripts/check_dual_board_bridge.sh --iface enp2s0 --orin-ip 10.42.0.2 --probe-vlm
```
检查项包括：
- 单独网口已与 `192.168.123.0/24` 传感器网段隔离
- 物理链路为 `1000Mb/s Full-Duplex`
- 静态 DHCP 租约已分配 `10.42.0.2`
- ICMP 延迟与 `http://10.42.0.2:8081/health`、`/v1/models` 正常
- `--probe-vlm` 实测单次推理端到端耗时

### Step 3：在 Intel NUC 上启动建图 + SLAM 导航 + 远端 VLM
> 注意：NUC（x86_64）须在本机单独 `colcon build`，不能复用 Orin（arm64）的 `install/` 目录。

```bash
# Lingao 一键栈（自动跳过本地 llama-server，连接 Orin 10.42.0.2:8081）
VLM_ENDPOINT=http://10.42.0.2:8081 \
DECISION_RATE_HZ=1.5 \
  ./scripts/start_lingao_vlm_system.sh
```
如果只单独启动 VLM 导航节点（例如搭配 Go2 的 `go2_bringup/stack.launch.py`）：
```bash
ros2 launch go2_vlm_nav vlm_nav.launch.py \
  vlm_endpoint:=http://10.42.0.2:8081 \
  vlm_model:=gemma-4-e4b \
  decision_rate_hz:=1.5
```

---

## 4. 可选：在该单独网口上开启跨板 ROS 2 互通（模式 2）

如果后续需要让 Orin NX 也运行 ROS 2 节点（例如卸载在线语义感知或跨板调试），**仅将 CycloneDDS 绑定到该单独网口并使用固定 IP 单播（禁用组播）**，同时启用 `chrony` 主从校时：

1. **配置环境变量**（两台机器 `ROS_DOMAIN_ID` 一致，分别填入各自的互联口名）：
   ```bash
   # NUC 侧
   ROS_DDS_MODE=dual BRIDGE_IFACE=enp2s0 source ./scripts/dual_board_env.sh

   # Orin NX 侧
   ROS_DDS_MODE=dual BRIDGE_IFACE=eth0 source ./scripts/dual_board_env.sh
   ```
   也可直接使用 XML 模板 [deploy/dual-board/cyclonedds-dual-unicast.xml.example](../deploy/dual-board/cyclonedds-dual-unicast.xml.example)。

2. **配置双机时间同步**（防止跨机 TF / 图像时间戳偏差）：
   - NUC：安装 [deploy/dual-board/chrony-nuc-server.conf.example](../deploy/dual-board/chrony-nuc-server.conf.example) 到 `/etc/chrony/conf.d/`
   - Orin NX：安装 [deploy/dual-board/chrony-orin-client.conf.example](../deploy/dual-board/chrony-orin-client.conf.example) 到 `/etc/chrony/conf.d/`

3. **带宽提醒**：跨机 ROS 2 时避免在 Orin 上订阅 `10 Hz` 原始未压缩图像（`/camera_front/image_raw`）或全量原始点云，仅订阅低频摘要/压缩图即可。

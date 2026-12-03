# 内外参标定指南(MV-CS050 + Livox Mid-360S + FAST-LIVO2)

适用范围:`refactor/sensor-umbrella` 分支的 vehicle_001 配置。
结论先行:**仓库里所有标定值都是 PLACEHOLDER,且这套 FAST-LIVO2 移植没有任何在线外参优化**(StateGroup 无外参状态、无 extrinsic_est_en),所以离线标定是唯一修正点——标错多少,SLAM 就偏多少。

## 0. 需要标定什么 / 写到哪里

| 项目 | 数值来源 | 写入位置 |
|---|---|---|
| 可见光相机内参 | 本指南 §1 自标定 | ① `/opt/chaos/hik/mvcs050_camera_info.yaml`(driver 用)② `src/fast_livo2/config/camera_go2_front.yaml`(VIO 用)|
| 雷达→可见光相机外参 Rcl/Pcl | §2 FAST-Calib | `src/fast_livo2/config/go2_mid360.yaml` `extrin_calib` |
| 雷达→热成像外参 Rcl/Pcl | §3(独立标定) | `src/chaos_sensors/config/thermal_cloud.yaml` |
| 雷达→IMU 外参 | Mid-360 出厂值,**已就位,不要动** | `go2_mid360.yaml` / `thermal_cloud.yaml` 的 `extrinsic_T/R` |
| Livox 驱动 JSON 外参 | **保持全零**(见 §2.6 坑) | `/opt/chaos/livox/MID360s_config.json` |

关键事实(已逐一在代码里核实):
- driver(camera_aravis2)**不会**按 binning 缩放 K:yaml 里的 K 必须直接对 2×2 binning 后的 1224×1024 流标定。yaml 的 `image_width/height` 与实际不符时 driver 只 WARN_ONCE 并改写宽高,K/D 照用旧值——静默错配。
- fast_livo2 **不订阅** CameraInfo topic,内参只从 `camera_go2_front.yaml` 的 `cam_*` 参数读。两套内参存储要手工保持一致。
- `camera_go2_front.yaml` 的 `scale` 必须保持 1.0(否则 VIOManager::processFrame 的步长计算会错位)。
- 外参约定统一为 `p_目标 = R * p_源 + T`,9 元矩阵**行主序**;`Rcl/Pcl` 的相机是光学系(z 前 x 右 y 下)。`Rcl/Pcl` 是 lidar→**可见光**相机,`thermal_cloud.yaml` 的 Rcl/Pcl 是 lidar→**热成像**相机——同名不同义,不能互相粘贴。

## 1. 相机内参(ROS2 原生路线,推荐)

**为什么不用 Kalibr**:Kalibr 只有 ROS1(docker + rosbags-convert 才能吃 ROS2 bag),而 ROS2 Jazzy 的 `camera_calibration` 原生运行、输出正好就是 driver 消费的 camera_calibration_parsers 格式。纯内参 Kalibr 没有增益。

### 1.1 准备
- 目标板:9×6 内角点、30 mm 方格(10×7 格,A3 横版),激光打印哑光纸,白边 ≥30 mm,粘到硬板(铝塑板/亚克力)上保证毫米级平整。**用卡尺量实际方格边长**(打印机几乎都会缩放,直接喂标称值会给 fx 带来 ~1% 误差),标定时传量到的值(如 `0.0298`)。
- 相机状态与运行时完全一致:binning 2×2、1224×1024、BayerRG8、曝光 5 ms(自动曝光关)。
- **对焦环先设好再标,标完不许再动**(变焦距=变 fx)。FAST-Calib 场景在 2–4 m、运行工作距离 1.5–2.5 m:建议对焦锁定在 ~2 m 并收光圈到 f/8–f/11,近端采集帧 ≥1.2 m,避免失焦糊掉角点(验证环节修正了原方案的 0.5 m 近端——在那个光圈下会脱焦)。
- 同步板必须上电且 CAM_1 已接相机 Line0(驱动只被 10 Hz 触发驱动,没有板子就没有流)。
- **MVS 客户端先退出**(GigE 控制通道互斥;MVS 会话残留会让 driver 全部寄存器写失败,直到退出 MVS 或相机断电)。
- 采集机(带 GUI 的工作站)与车端同 ROS 域:`export ROS_DOMAIN_ID=61` 且 `export RMW_IMPLEMENTATION=rmw_cyclonedds_cpp`(车端实测 FastDDS 会丢 ~2/3 帧)。
- 真实 topic 用 `ros2 topic list | grep -E 'image_raw|camera_info'` 确认——实际是 `.../sensors/front_camera/driver/vis/image_raw`(比 asset yaml 声明的多一段 `/driver/`),照抄声明会开一个永远收不到帧的窗口。

### 1.2 采集与求解
```bash
sudo apt install ros-jazzy-camera-calibration
ros2 run camera_calibration cameracalibrator \
  --size 9x6 --square 0.0298 --camera_name mvcs050 --no-service-check \
  image:=/<ns>/sensors/front_camera/driver/vis/image_raw
```
- `--no-service-check` 必须:camera_aravis2 没有 set_camera_info 服务,COMMIT 也无效,一切靠文件交付。
- 姿态协议:近(~1.2–1.5 m 板占大半画面)、远(2–3 m 板 ≥1/4 画宽)、四边贴边、两轴 ±45° 倾斜都要有;≥30 张有效,建议拍 40–60 张留丢弃余量。标定前可 `ros2 bag record` 2–3 分钟作存证,之后可回放复跑。
- 运动模糊预算:`blur_px ≈ v·曝光·fx/Z`(5 ms、fx≈750、Z=1.2 m 时 ~8 cm/s 才 0.5 px)。每个位姿**停稳等角点亮出再算**,移动要慢。
- 光照均匀漫射,哑光板,边角处不要过曝/死黑(畸变恰恰在最靠边的地方约束)。

### 1.3 结果门槛与交付
- 整体 RMS **≤0.3 px 好,≤0.5 px 可接受,>1.0 px 重拍**;单帧误差 >2× 整体就丢那几帧重跑。
- fx/fy 差 <0.3%;cx≈612±15、cy≈512±15;k1 |k1|<~0.3、p1/p2 在 1e-3~1e-4、k3 小;**全零畸变 = 拟合失败**,不是镜头完美。
- 复跑第二遍(回放 bag 或重拍),fx/fy 差 <0.5%、cx/cy 差 <2 px 才可信。
- 默认 `--k-coefficients 2`(k3=0);RMS 高就重跑 `--k-coefficients 3`。**绝不能用 4+**(会输出 rational_polynomial,fast_livo2 的 5 参 radtan 吃不下),也不能 fisheye(`makeCamera` 只认 Pinhole)。

交付两处(内容相同,手工保持一致):
1. **driver**:`sudo mkdir -p /opt/chaos/hik`(仓库没有脚本建它),写 `/opt/chaos/hik/mvcs050_camera_info.yaml`。模板:
   ```yaml
   image_width: 1224
   image_height: 1024
   camera_name: mvcs050
   camera_matrix: {rows: 3, cols: 3, data: [fx, 0, cx, 0, fy, cy, 0, 0, 1]}
   distortion_model: plumb_bob
   distortion_coefficients: {rows: 1, cols: 5, data: [k1, k2, p1, p2, k3]}
   rectification_matrix: {rows: 3, cols: 3, data: [1, 0, 0, 0, 1, 0, 0, 0, 1]}
   projection_matrix: {rows: 3, cols: 4, data: [fx, 0, cx, 0, 0, fy, cy, 0, 0, 0, 1, 0]}
   binning_x: 2
   binning_y: 2
   ```
   键名必须是 `distortion_coefficients`(ROS1 的 `distortion_parameters` 拼 ROS2 解析器不认,driver 会直接 FATAL)。改完**重启 driver**(camera_info 只在流建立时加载一次),确认 `ros2 topic echo .../driver/vis/camera_info` 是新值且日志无宽高不匹配 WARN_ONCE。
2. **fast_livo2**:`src/fast_livo2/config/camera_go2_front.yaml` 里 `cam_fx/cam_fy/cam_cx/cam_cy` 填同一组 K,`cam_d0..d4` = k1,k2,p1,p2,k3;`cam_width/cam_height` 保持 1224×1024、`scale` 保持 1.0。
- 可视化验收:`ros2 run image_proc rectify_node` 接 image_raw+camera_info,看真实直线(门框、墙缝)在画面边缘是否仍直。

## 2. 雷达→可见光相机外参(FAST-Calib,FAST-LIVO2 官方推荐)

作者 README §1.5 指定 hku-mars/FAST-Calib(arXiv 2507.17210),输出 Rcl/Pcl 直接可粘贴;Mid-360 上验证过,点对点误差 <6.5 mm。**不要**用官方 Livox-SDK/livox_camera_lidar_calibration(只验证过 Mid-40/Horizon/Tele-15、要 CustomMsg,与本车 xfer_format 0 冲突),也不要裸用 velo2cam(Mid-360 上找不到圆心,FAST-LIVO2 issue #165)。

### 2.1 目标板
velo2cam 式板:刚性平整板上 4 个通孔(r=0.12 m,孔心水平间距 0.5 m × 竖直 0.4 m,**整距**)+ 4 个 ArUco(DICT_6X6_250,布局 TL=1,TR=2,BR=4,BL=3,边长 0.16–0.20 m,marker 中心间距 1.1 m × 0.7 m)。CAD 在 FAST-Calib README 里有链接;ArUco 按精确比例打印并量尺核验。

### 2.2 工具与前置
- 前置 = §1 内参已完成(FAST-Calib 的 qr_params 要吃 K/D)。
- 主选:社区 ROS2 移植 `ichangjian/FAST-Calib-ROS2`(上游 issue #38 链接,单场景),在**独立标定工作区**编译;README 只测过 Humble,先在 Jazzy 编译试一下。
- 兜底:`pip install rosbags` → `rosbags-convert` 转 ROS1 bag,`ros:noetic` docker 里跑上游 ROS1 版(上游才有正式的多场景联合求解 `multi_fast_calib`)。
- 交叉验证工具(可选但强烈建议):`koide3/direct_visual_lidar_calibration`(DVLC,无靶标,ROS2 原生/docker)。

### 2.3 数据采集(每个场景)
1. 整车/支架**完全静止**。Mid-360 非重复扫描必须靠静止累积(单帧 ~2 万点太稀),FAST-Calib 会把 bag 里所有 PointCloud2 累成一团云;动起来会把板面糊掉、圆心悄悄偏掉。
2. `ros2 bag record <points_topic> -o sceneN --max-duration 5`(只录点云);同一时刻保存一张触发帧(image_synced,存 PNG)。
3. 板放 2–4 m、车正前方(默认距离过滤盒假设板沿 lidar +X;偏轴放置要用 `scripts/distance_filter_tool.py` 重调 x/y/z 范围),板要完整落在 Mid-360 竖直 FOV(-7°~+52°,**头顶和正下方没有视场**)与相机 FOV 的交集里,4 孔 + 4 marker 都要两边可见。
4. ≥3 个场景:板朝前/右/左摆(yaw ±20–30°,距离 2–4 m 变化)。**禁止移动中采靶标数据。**

### 2.4 求解与验收
- qr_params.yaml:填 1224×1024 的 K 与 k1,k2,p1,p2(**没有 k3 槽位**,会被丢弃——k3 显著时把场景控制在 ≤4 m,完整 5 参照常写进 fast_livo2);板尺寸按实物;距离过滤盒按场景调。
- 每场景跑解算,console 门禁:**必须正好 4 个圆 + 4 个 ArUco(1/2/4/3)**;圆心 RMSE 打印值 **<6.5 mm** 算过,>2 cm 该场景作废(SVD 照样会给矩阵,别被糊弄)。
- ≥3 个单场景结果一致性:旋转差 ~0.3–0.5°、平移差几毫米;正式多场景联合解用上游 ROS1 版。
- 看 `output/qr_detect.png` 与 `colored_cloud.pcd`:投影后的点云颜色要与图像结构对上。

### 2.5 写入与验证
- `single_calib_result.txt` / `multi_calib_result.txt` 本来就是 "# FAST-LIVO2 calibration format"(行主序 Rcl: [9] / Pcl: [3],p_cam = Rcl·p_lidar + Pcl),**原样粘贴**到 `go2_mid360.yaml extrin_calib`。
- **不要动**:`extrinsic_R/extrinsic_T`(Mid-360 出厂 lidar→IMU,已与作者配置一致;社区流传的 pcl5 fork 是反号版本,别抄)。**不要**把出厂 IMU 偏移填进 `/opt/chaos/livox/MID360s_config.json` 的 extrinsic_parameter——vendored 驱动会把 JSON 外参应用到**点云**上,再叠 fast_livo2/thermal_cloud 的 extrinsic_T 就把 4–5 cm 杠杆臂应用了两遍。保持全零。
- 方向自检:标定好的 Rcl 下,相机 +Z 应指向 lidar +X 前方场景;转置了的话远墙投影会跑到相机背后。
- 独立交叉验证(强烈建议):DVLC 录 5–10 段 10–15 s 静止 bag,`preprocess` → `initial_guess_manual`(手动选点,SuperGlue 是非商业许可)→ `calibrate`;其 `T_lidar_camera` 是 **camera→lidar,必须取逆**(R'=Rᵀ, t'=−Rᵀ·t)再与 Rcl/Pcl 对比,两法一致 <1°/2 cm 即强证据。
- 自栈投影验收:用最终 K/D + Rcl/Pcl 把累积点云(或 `/cloud_registered`)投到图上,Canny 边缘平均距离 <2 px,近中远都要查;左右不对称提示绕光轴的旋转误差。

### 2.6 时间对齐(启用 VIO 前必须查)
- 图像时间戳已经是触发沿 + `exposure_offset_us`(2500 µs = 5 ms 曝光中点),所以 `img_time_offset` 必须保持 0(再设一次会双重位移 ~2.5 ms)。
- 回放 bag 检查 Mid-360 扫描时间戳与 image_synced 时间戳偏差 **<0.02 s**;trigger_pair 诊断应只有 paired_frames(采标定数据时 `missing_trigger` 用 drop,别用 arrival——arrival 会把主机到达时间戳的帧混进标定集)。
- `exposure_time_init` 保持 0(它是加在图像时刻上的固定对齐偏移,不是"初始曝光秒数")。
- 若以后改曝光,**`exposure_offset_us` 要同步改成 ExposureTime/2**。

## 3. 雷达→热成像外参(AT600,独立标定)

`thermal_cloud.yaml` 的 Rcl/Pcl 是 lidar→**AT600 热像**光学系,与 §2 是两台不同相机,数值不能互抄。
- 热内参:thermal_cloud.yaml 里已有模块参数(256×192,fx=fy=266.7,cx=128,cy=96,零畸变),先按工厂值用,必要时用差分发射率/加热棋盘板自标(LWIR 下普通纸板棋盘几乎不可见)。
- 热外参两条路:① 对 AT600 热像单独跑一次 FAST-Calib——同一块板可用,前提是黑白区域有真实热对比(晒热/加热黑块),板放 2–3 m(fx≈266 时孔半径只剩 ~12 px,别太远);② 若独立测得 6-DoF 可见光→热像外参 (R_vt, p_vt),按 `Rcl_热 = R_vt·Rcl_可见`,`Pcl_热 = R_vt·Pcl_可见 + p_vt` 组合。
- `thermal_register_calib`(仓库里唯一的标定工具)输出的是**平面单应**,只管可见→热像素级配准,不能替代 6-DoF 外参。
- 验收:看 `/cloud_registered_thermal` 与 `/thermal/image_colored` 叠加;注意 `max_sync_diff_sec 0.20` 限制了上色精度上限。
- `extrinsic_T/R`(lidar→IMU 出厂值)同样保持不动;节点的编译内置默认值和 yaml 一样是工厂值,yaml 丢了也不会错,但别依赖它。

## 4. 启用与上线顺序

1. §1 内参完成 → 两处存储一致。
2. §2 外参完成 → 验证达标。
3. 修 `go2_mid360.yaml`:除了 Rcl/Pcl,还要把 `common.img_topic` 指到真实同步 topic,并把 `common.lid_topic/imu_topic` 从 `/livox/lidar`、`/livox/imu` 改成 asset 重映射后的真实 topic(asset 层发的是 `.../sensors/lidar/points`、`.../sensors/lidar/imu`;现在这个不匹配会让 SLAM 直接断粮,文档只提醒了 img_topic)。
4. 先 `img_en: 0` 跑 LIO-only,确认 200 Hz /livox/imu 链路稳定、`/cloud_registered` 正常。
5. `img_en: 1` 场地验证:VIO 初始化稳定、`/cloud_registered_rgb` 与图像边缘对齐、转弯无鬼影/漂移尖峰。失败 = 回到离线标定迭代,而不是等在线收敛(本移植没有在线优化)。
6. 勾掉 `docs/hikvision-mvcs050-driver.md` 的标定 TODO;`calibrationdata.tar.gz` + 实测方格边长存档。
7. 任何机械重装(相机/雷达重新紧固、镜头重新对焦)→ 内参/外参**全部重标**。

## 5. 高频坑速查

- 9 元矩阵全部**行主序**;列主序 dump(部分 OpenCV 工具)会静默转置旋转。
- DVLC 输出是 camera→lidar,直接粘贴 = 静默腐蚀投影;先取逆。
- `distortion_coefficients` 键名(ROS2)/ `distortion_parameters`(ROS1,不认)。
- binning 后必须直接标 1224×1024;若被迫用全分辨率标定,fx,cx、fy,cy 各除以 2(畸变不变)。
- 不要用 `--fix-principal-point/--fix-aspect-ratio/--zero-tangent-dist`。
- 资产层 static TF(`transform` 键)**不被** fast_livo2/thermal_cloud 读取——三处外参存储互不校验,只以标定结果为准,static TF 仅作 RViz 可视化(且注意 body 系 vs 光学系约定不同)。
- 采集机必须 CycloneDDS + 同 ROS 域;MVS 会话必须退出;同步板必须在线。
- scan_line 必须 4(Mid-360 线号 0..3),抄 Avia 的 6 会拆错扫描线。

## 附:参考来源
- FAST-LIVO2:README §1.5、issues #33/#62/#86/#119/#165/#252/#454、paper arXiv 2408.14035
- FAST-Calib:hku-mars/FAST-Calib(arXiv 2507.17210)、ichangjian/FAST-Calib-ROS2
- DVLC:koide3/direct_visual_lidar_calibration
- 作者同款硬件参考:hku-mars/LIV_handhold_2(Mid-360 + Hikvision + 硬同步)
- 本仓库核实:docs/hikvision-mvcs050-driver.md、docs/time_sync.md、docs/trigger_pair.md、src/chaos_sensors(thermal_cloud、trigger_pair、livox vendor)、src/fast_livo2(LIVMapper/vio/camera/config)

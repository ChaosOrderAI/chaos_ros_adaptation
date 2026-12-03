#!/usr/bin/env bash
# Unified launcher for Lingao UGV + FAST-LIVO2 (360° Mid-360 + Hikrobot RGB) +
# Go2/Lingao SLAM Backend + SCAN-Planner + Onboard Gemma4 E4B (:8081) + WebGL UI (:8080).
set -euo pipefail

root="$(cd "$(dirname "${BASH_SOURCE[0]}")/.." && pwd)"
cd "${root}"

set +u
source /opt/ros/jazzy/setup.bash
source "${root}/install/local_setup.bash"
set -u

# Force all ROS 2 DDS traffic strictly onto loopback (`lo`) with up to 64 local participants
# so 192.168.123.0/24 sensor NICs never carry DDS discovery/data traffic.
export RMW_IMPLEMENTATION=rmw_cyclonedds_cpp
export ROS_DOMAIN_ID="${ROS_DOMAIN_ID:-87}"
export ROS_AUTOMATIC_DISCOVERY_RANGE=LOCALHOST
export CYCLONEDDS_URI='<CycloneDDS><Domain><General><Interfaces><NetworkInterface name="lo"/></Interfaces></General><Discovery><ParticipantIndex>auto</ParticipantIndex><MaxAutoParticipantIndex>64</MaxAutoParticipantIndex></Discovery></Domain></CycloneDDS>'

WEB_PORT="${WEB_PORT:-8080}"
VLM_PORT="${VLM_PORT:-8081}"
DECISION_RATE_HZ="${DECISION_RATE_HZ:-1.0}"

pids=()
livo_pid=""
cleanup() {
  echo ""
  echo "[lingao_vlm_system] Shutting down stack cleanly..."
  if [[ -n "${livo_pid}" ]] && kill -0 "${livo_pid}" 2>/dev/null; then
    kill -INT "${livo_pid}" 2>/dev/null || true
    for _ in {1..25}; do
      kill -0 "${livo_pid}" 2>/dev/null || break
      sleep 0.2
    done
  fi
  for p in "${pids[@]}"; do
    kill -TERM "${p}" 2>/dev/null || true
  done
  wait 2>/dev/null || true
}
trap cleanup INT TERM EXIT

if ! ss -lnt | grep -q ":${VLM_PORT}\\b"; then
  echo "[lingao_vlm_system] 1/9 Starting quantized Gemma4 E4B llama-server (:${VLM_PORT})..."
  PORT="${VLM_PORT}" "${root}/scripts/start_gemma4_orin_server.sh" &
  pids+=("$!")
else
  echo "[lingao_vlm_system] 1/9 Reusing existing Gemma4 server on :${VLM_PORT}"
fi

if ! ss -lnt | grep -q ":${WEB_PORT}\\b"; then
  echo "[lingao_vlm_system] 2/9 Starting WebGL 3D & VLM UI (:${WEB_PORT})..."
  "${root}/scripts/run_semantic_web.sh" --port "${WEB_PORT}" --no-online-3d &
  pids+=("$!")
else
  echo "[lingao_vlm_system] 2/9 Reusing existing Web UI on :${WEB_PORT}"
fi

urdf_xml="$(xacro "${root}/src/lingao_ros/lingao_description/urdf/lingao_sensors.xacro")"
echo "[lingao_vlm_system] 3/9 Starting robot_state_publisher (lingao_sensors)..."
ros2 run robot_state_publisher robot_state_publisher --ros-args \
  -p "robot_description:=${urdf_xml}" &
pids+=("$!")

echo "[lingao_vlm_system] 4/9 Starting lingao_base_node (/dev/lingao)..."
ros2 run lingao_base lingao_base_node --ros-args \
  -p port_name:=/dev/lingao \
  -p port_baud:=230400 \
  -p odom_frame_id:=odom \
  -p base_frame_id:=base_footprint \
  -p pub_odom_tf:=false \
  -r /lingao_base_driver/odom:=/lingao/odom \
  -r /lingao_base_driver/cmd_vel:=/cmd_vel &
pids+=("$!")

echo "[lingao_vlm_system] 5/9 Starting chaos_time_sync_node (1.5s PPS warmup before LiDAR)..."
ros2 run chaos_sensors chaos_time_sync_node --ros-args \
  --params-file "${root}/src/chaos_sensors/config/time_sync.yaml" &
pids+=("$!")
sleep 1.5

echo "[lingao_vlm_system] 6/9 Starting livox_ros_driver2_node & Hikrobot camera (10 Hz)..."
ros2 run livox_ros_driver2 livox_ros_driver2_node --ros-args \
  -p xfer_format:=0 \
  -p multi_topic:=0 \
  -p data_src:=0 \
  -p publish_freq:=10.0 \
  -p output_data_type:=0 \
  -p frame_id:=livox_frame \
  -p user_config_path:=/opt/chaos/livox/MID360s_config.json &
pids+=("$!")

ros2 run camera_aravis2 camera_driver_gv --ros-args \
  -r __node:=hik_front_driver \
  --params-file "${root}/src/go2_semantic_map/config/hik_front_livo.yaml" &
pids+=("$!")

sleep 2.5

echo "[lingao_vlm_system] 7/9 Starting trigger_pair_node, go2_slam_backend & scan_planner..."
ros2 run chaos_sensors trigger_pair_node --ros-args \
  -p trigger_topic:=/board/trigger \
  -p image_topic:=/hik_front_driver/vis/image_raw \
  -p camera_info_topic:=/hik_front_driver/vis/camera_info \
  -p image_output_topic:=/camera_front/image_raw \
  -p camera_info_output_topic:=/camera_front/camera_info \
  -p board_channel:=CAM_1 \
  -p max_age_ms:=80.0 \
  -p exposure_offset_us:=2500 \
  -p missing_trigger:=arrival &
pids+=("$!")

ros2 run go2_slam_backend slam_backend_node --ros-args \
  --params-file "${root}/src/lingao_ros/lingao_bringup/params/lingao_slam_backend.yaml" &
pids+=("$!")

planner_share="$(ros2 pkg prefix scan_planner)/share/scan_planner"
ros2 run scan_planner scan_planner_node --ros-args \
  --params-file "${root}/src/go2_bringup/config/scan_planner.yaml" \
  -p fsm.navi_mode:=1 \
  -p grid_map.double_cylinder_radius:=0.22 \
  -p grid_map.double_cylinder_offset:=0.14 \
  -p grid_map.body_height:=0.32 \
  -r body_pose:=/body_pose \
  -r sensor_pose:=/aft_mapped_to_init \
  -r cloud:=/cloud_registered \
  -r move_base_simple/goal:=/goal_pose &
pids+=("$!")

ros2 run scan_planner closed_loop_controller --ros-args \
  --params-file "${planner_share}/config/controllers.yaml" \
  -r body_pose:=/body_pose \
  -r cmd_vel:=/cmd_vel &
pids+=("$!")

echo "[lingao_vlm_system] 8/9 Starting go2_vlm_nav + chaos_skill_server..."
ros2 launch go2_vlm_nav vlm_nav.launch.py \
  "vlm_endpoint:=http://127.0.0.1:${VLM_PORT}" \
  "decision_rate_hz:=${DECISION_RATE_HZ}" \
  publish_direct_goal:=true &
pids+=("$!")

sleep 1.5

echo "[lingao_vlm_system] 9/9 Starting fastlivo_mapping (RGB + 360° LiDAR LIVO)..."
ros2 run fast_livo2 fastlivo_mapping --ros-args \
  --params-file "${root}/src/fast_livo2/config/lingao_mid360.yaml" \
  --params-file "${root}/src/fast_livo2/config/camera_go2_front.yaml" \
  --params-file "${root}/src/go2_semantic_map/config/fast_livo2_export_override.yaml" \
  -p publish.tf_en:=false &
livo_pid="$!"
wait "${livo_pid}"

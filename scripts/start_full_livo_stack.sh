#!/usr/bin/env bash
# One-click full hardware LIVO mapping + 10 Hz Web Visualizer bringup on Jetson Orin.
#
# Starts in exact initialization order:
#   1. chaos_time_sync_node (192.168.123.188)
#   2. livox_ros_driver2_node (192.168.123.132, 10 Hz PointCloud2 + IMU)
#   3. camera_aravis2 hik_front_driver (192.168.123.64, 1224x1024 @ 10 Hz)
#   4. (waits 2.5s so camera_aravis2 finishes init before subscribers attach)
#   5. trigger_pair_node (-> /camera_front/image_raw)
#   6. go2_semantic_map Web Visualizer (:8080 + async COLMAP keyframe recorder)
#   7. fast_livo2 fastlivo_mapping (10 Hz LIVO + PCD save on clean Ctrl+C)
set -euo pipefail

root="$(cd "$(dirname "${BASH_SOURCE[0]}")/.." && pwd)"
cd "${root}"

set +u
# shellcheck disable=SC1091
source /opt/ros/jazzy/setup.bash
# shellcheck disable=SC1091
source "${root}/install/local_setup.bash"
set -u
export RMW_IMPLEMENTATION=rmw_cyclonedds_cpp
# CRITICAL: Keep all ROS 2 DDS image/cloud traffic strictly on loopback (`lo`) and off Domain 0!
# `enxec9a0c146641` (192.168.123.222) runs at 100Mb/s Half-Duplex; DDS multicast/unicast traffic
# to Go2's internal Domain 0 participants causes severe CSMA/CD collisions that drop 85% of
# Livox Mid-360 UDP packets and desynchronize LiDAR/IMU timestamps!
export ROS_DOMAIN_ID="${ROS_DOMAIN_ID:-87}"
export ROS_AUTOMATIC_DISCOVERY_RANGE=LOCALHOST
export CYCLONEDDS_URI='<CycloneDDS><Domain><General><Interfaces><NetworkInterface name="lo"/></Interfaces></General><Discovery><ParticipantIndex>auto</ParticipantIndex><MaxAutoParticipantIndex>64</MaxAutoParticipantIndex></Discovery></Domain></CycloneDDS>'

pids=()
livo_pid=""
web_unit="go2-web-$$"
livo_unit="go2-livo-$$"

cleanup() {
  echo ""
  echo "[full_livo_stack] Saving 3cm 360+RGB hybrid map, online 3D semantic map & stopping FAST-LIVO2..."
  curl -s --max-time 15 -X POST http://127.0.0.1:8080/api/live/save_pcd >/dev/null 2>&1 || true
  curl -s --max-time 30 -X POST http://127.0.0.1:8080/api/live/save_semantic \
    -H "Content-Type: application/json" -d '{"name":"live_online_latest"}' >/dev/null 2>&1 || true
  if [[ "${has_user_scope:-false}" == "true" ]]; then
    systemctl --user kill -s INT "${livo_unit}.scope" >/dev/null 2>&1 || true
  elif [[ -n "${livo_pid}" ]] && kill -0 "${livo_pid}" 2>/dev/null; then
    kill -INT "${livo_pid}" 2>/dev/null || true
  fi
  for _ in {1..40}; do
    if [[ -n "${livo_pid}" ]] && kill -0 "${livo_pid}" 2>/dev/null; then
      sleep 0.2
    else
      break
    fi
  done
  echo "[full_livo_stack] Stopping sensor drivers & web bridge..."
  for p in "${pids[@]}"; do
    if kill -0 "${p}" 2>/dev/null; then
      kill -TERM "${p}" 2>/dev/null || true
    fi
  done
  if [[ "${has_user_scope:-false}" == "true" ]]; then
    systemctl --user stop "${web_unit}.scope" "${livo_unit}.scope" >/dev/null 2>&1 || true
  fi
  wait 2>/dev/null || true
  echo "[full_livo_stack] All processes stopped."
}
trap cleanup INT TERM EXIT

ROBOT_MODEL="${ROBOT_MODEL:-lingao}"
if [[ "${ROBOT_MODEL}" == "lingao" ]]; then
  livo_cfg="${root}/src/fast_livo2/config/lingao_mid360.yaml"
  urdf_xml="$(xacro "${root}/src/lingao_ros/lingao_description/urdf/lingao_sensors.xacro")"
elif [[ "${ROBOT_MODEL}" == "go2" ]]; then
  livo_cfg="${root}/src/fast_livo2/config/go2_mid360.yaml"
  urdf_xml="$(cat "${root}/src/go2_bringup/urdf/go2_sensors.urdf")"
else
  echo "ERROR: Unsupported ROBOT_MODEL='${ROBOT_MODEL}' (expected 'lingao' or 'go2')" >&2
  exit 1
fi

echo "[full_livo_stack] 0/6 Starting robot_state_publisher (${ROBOT_MODEL})..."
ros2 run robot_state_publisher robot_state_publisher --ros-args \
  -p "robot_description:=${urdf_xml}" &
pids+=("$!")

echo "[full_livo_stack] 1/6 Starting chaos_time_sync_node..."
ros2 run chaos_sensors chaos_time_sync_node --ros-args \
  --params-file "${root}/src/chaos_sensors/config/time_sync.yaml" &
pids+=("$!")

echo "[full_livo_stack] 2/6 Starting livox_ros_driver2_node..."
ros2 run livox_ros_driver2 livox_ros_driver2_node --ros-args \
  -p xfer_format:=0 \
  -p multi_topic:=0 \
  -p data_src:=0 \
  -p publish_freq:=10.0 \
  -p output_data_type:=0 \
  -p frame_id:=livox_frame \
  -p user_config_path:=/opt/chaos/livox/MID360s_config.json &
pids+=("$!")

echo "[full_livo_stack] 3/6 Starting Hikrobot camera driver (10.0 Hz)..."
ros2 run camera_aravis2 camera_driver_gv --ros-args \
  -r __node:=hik_front_driver \
  --params-file "${root}/src/go2_semantic_map/config/hik_front_livo.yaml" &
pids+=("$!")

# Wait for camera_aravis2 to finish opening GigE device before subscribers connect.
sleep 2.5

echo "[full_livo_stack] 4/6 Starting trigger_pair_node..."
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

has_user_scope=false
if systemd-run --user --scope -p MemoryHigh=4G -p MemoryMax=5G -p MemorySwapMax=0 true >/dev/null 2>&1; then
  has_user_scope=true
fi

echo "[full_livo_stack] 5/6 Starting Live Web Visualizer (:8080, bounded to 5G RAM, 0 Swap)..."
web_cmd=("${root}/scripts/run_semantic_web.sh" --port 8080 --use-clip)
if [[ "${has_user_scope}" == "true" ]]; then
  systemd-run --user --scope --unit="${web_unit}" -p MemoryHigh=4G -p MemoryMax=5G -p MemorySwapMax=0 "${web_cmd[@]}" &
else
  (ulimit -v 8388608; exec "${web_cmd[@]}") &
fi
pids+=("$!")

# Wait so Mid-360 finishes switching to Normal mode (~20k pts/scan) before FAST-LIVO2 starts.
sleep 2.5

echo "[full_livo_stack] 6/6 Starting fastlivo_mapping (bounded to 4.8G RAM, 0 Swap)..."
livo_cmd=(
  ros2 run fast_livo2 fastlivo_mapping --ros-args
  --params-file "${livo_cfg}"
  --params-file "${root}/src/fast_livo2/config/camera_go2_front.yaml"
  --params-file "${root}/src/go2_semantic_map/config/fast_livo2_export_override.yaml"
)
if [[ "${has_user_scope}" == "true" ]]; then
  systemd-run --user --scope --unit="${livo_unit}" -p MemoryHigh=4G -p MemoryMax=4800M -p MemorySwapMax=0 "${livo_cmd[@]}" &
else
  # Fallback virtual address cap if user systemd bus is unavailable
  (ulimit -v 8388608; exec "${livo_cmd[@]}") &
fi
livo_pid="$!"

wait "${livo_pid}"

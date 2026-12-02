#!/usr/bin/env bash
# Lingao UGV autonomous frontier exploration + FAST-LIVO2 mapping + Web Visualizer (:8080).
#
# Usage:
#   ./scripts/start_lingao_explore_mapping.sh              # live exploration (publishes /goal_pose -> /cmd_vel)
#   PUBLISH_GOALS=false ./scripts/start_lingao_explore_mapping.sh  # stationary test (no motion goals sent)
#   ENABLE_ONLINE_3D=true ./scripts/start_lingao_explore_mapping.sh  # enable online PTv3 3D semantics (heavy RAM)
#   ENABLE_SEMANTIC_WEB=false ./scripts/start_lingao_explore_mapping.sh  # disable Web UI (:8080)
set -euo pipefail

root="$(cd "$(dirname "${BASH_SOURCE[0]}")/.." && pwd)"
cd "${root}"

# Guard against duplicate stack launches (prevents /dev/lingao contention & 15 GiB OOM freeze).
existing_pids="$(pgrep -x 'fastlivo_mapping|lingao_base_node|scan_planner_node|livox_ros_driver2_node' || true)"
if [[ -n "${existing_pids}" ]]; then
  echo "[lingao_explore] ERROR: Conflicting SLAM/robot nodes already running (PIDs: ${existing_pids//$'\n'/ })." >&2
  echo "[lingao_explore] Stop the existing stack first before launching another instance." >&2
  exit 1
fi

set +u
source /opt/ros/jazzy/setup.bash
source "${root}/install/local_setup.bash"
set -u

export RMW_IMPLEMENTATION=rmw_cyclonedds_cpp
export ROS_DOMAIN_ID="${ROS_DOMAIN_ID:-87}"
export ROS_AUTOMATIC_DISCOVERY_RANGE=LOCALHOST
export CYCLONEDDS_URI='<CycloneDDS><Domain><General><Interfaces><NetworkInterface name="lo"/></Interfaces></General><Discovery><ParticipantIndex>auto</ParticipantIndex><MaxAutoParticipantIndex>64</MaxAutoParticipantIndex></Discovery></Domain></CycloneDDS>'

PUBLISH_GOALS="${PUBLISH_GOALS:-true}"
ENABLE_SEMANTIC_WEB="${ENABLE_SEMANTIC_WEB:-true}"
ENABLE_ONLINE_3D="${ENABLE_ONLINE_3D:-false}"
LIVE_MAX_POINTS="${LIVE_MAX_POINTS:-600000}"

has_systemd_scope=false
if systemd-run --user --scope -p MemoryMax=4500M -p MemorySwapMax=0 true >/dev/null 2>&1; then
  has_systemd_scope=true
fi

pids=()
cleanup() {
  echo ""
  echo "[lingao_explore] Stopping exploration & mapping stack..."
  for p in "${pids[@]}"; do
    if kill -0 "${p}" 2>/dev/null; then
      kill -TERM "${p}" 2>/dev/null || true
    fi
  done
  wait 2>/dev/null || true
  echo "[lingao_explore] Stopped."
}
trap cleanup INT TERM EXIT

urdf_xml="$(xacro "${root}/src/lingao_ros/lingao_description/urdf/lingao_sensors.xacro")"
echo "[lingao_explore] 1/7 Starting robot_state_publisher..."
ros2 run robot_state_publisher robot_state_publisher --ros-args \
  -p "robot_description:=${urdf_xml}" &
pids+=("$!")

echo "[lingao_explore] 2/8 Starting lingao_base_node (/dev/lingao)..."
ros2 run lingao_base lingao_base_node --ros-args \
  -p port_name:=/dev/lingao \
  -p port_baud:=230400 \
  -p odom_frame_id:=odom \
  -p base_frame_id:=base_footprint \
  -p pub_odom_tf:=false \
  -r /lingao_base_driver/odom:=/lingao/odom \
  -r /lingao_base_driver/cmd_vel:=/cmd_vel &
pids+=("$!")

echo "[lingao_explore] 3/8 Starting chaos_time_sync_node..."
ros2 run chaos_sensors chaos_time_sync_node --ros-args \
  --params-file "${root}/src/chaos_sensors/config/time_sync.yaml" &
pids+=("$!")

echo "[lingao_explore] 4/8 Starting livox_ros_driver2_node..."
ros2 run livox_ros_driver2 livox_ros_driver2_node --ros-args \
  -p xfer_format:=0 \
  -p multi_topic:=0 \
  -p data_src:=0 \
  -p publish_freq:=10.0 \
  -p output_data_type:=0 \
  -p frame_id:=livox_frame \
  -p user_config_path:=/opt/chaos/livox/MID360s_config.json &
pids+=("$!")

# Wait for Livox Mid-360 Normal mode + PTP time sync to settle before starting FAST-LIVO2
# so fastlivo_mapping never sees the initial uptime->epoch timestamp jump.
sleep 5.0

echo "[lingao_explore] 5/8 Starting fastlivo_mapping (lingao_mid360.yaml, LIO mode)..."
livo_cmd=(
  ros2 run fast_livo2 fastlivo_mapping --ros-args
  --params-file "${root}/src/fast_livo2/config/lingao_mid360.yaml"
  --params-file "${root}/src/fast_livo2/config/camera_go2_front.yaml"
  -p common.img_en:=0
  -p local_map.half_map_size:=40
  -p local_map.sliding_thresh:=6.0
  -p pcd_save.pcd_save_en:=true
  -p pcd_save.filter_size_pcd:=0.02
  -p publish.tf_en:=false
)
if [[ "${has_systemd_scope}" == "true" ]]; then
  systemd-run --user --scope -p MemoryMax=4500M -p MemorySwapMax=0 "${livo_cmd[@]}" &
else
  "${livo_cmd[@]}" &
fi
pids+=("$!")

echo "[lingao_explore] 5/7 Starting go2_slam_backend..."
ros2 run go2_slam_backend slam_backend_node --ros-args \
  --params-file "${root}/src/lingao_ros/lingao_bringup/params/lingao_slam_backend.yaml" &
pids+=("$!")

echo "[lingao_explore] 6/7 Starting scan_planner_node (navi_mode=1) & closed_loop_controller..."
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

echo "[lingao_explore] 7/7 Starting lingao_frontier_explorer.py (publish_goals=${PUBLISH_GOALS}) & Web UI (:8080, online_3d=${ENABLE_ONLINE_3D})..."
if [[ "${ENABLE_SEMANTIC_WEB}" == "true" ]]; then
  if ! ss -ltn | grep -q ':8080 '; then
    web_cmd=("${root}/scripts/run_semantic_web.sh" --port 8080 --live-max-points "${LIVE_MAX_POINTS}")
    web_mem_max="2500M"
    if [[ "${ENABLE_ONLINE_3D}" != "true" ]]; then
      web_cmd+=(--no-online-3d)
    else
      web_mem_max="4500M"
    fi
    if [[ "${has_systemd_scope}" == "true" ]]; then
      systemd-run --user --scope -p "MemoryMax=${web_mem_max}" -p MemorySwapMax=0 "${web_cmd[@]}" &
    else
      "${web_cmd[@]}" &
    fi
    pids+=("$!")
  else
    echo "[lingao_explore] Port 8080 already listening; reusing existing Web UI."
  fi
fi

ros2 run lingao_bringup lingao_frontier_explorer.py --ros-args \
  -p publish_goals:="${PUBLISH_GOALS}" &
pids+=("$!")

wait

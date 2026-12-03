#!/usr/bin/env bash
# Step 1: Run FAST-LIVO2 in LIVO mapping + COLMAP/RGB-PCD export mode.
#
# Prerequisites:
#   - Livox Mid-360 driver publishing /livox/lidar and /livox/imu
#   - Front Hikrobot camera publishing /camera_front/image_raw
#
# Press Ctrl+C once when done mapping so FAST-LIVO2 flushes:
#   ~/.ros/fast_livo2/Log/pcd/all_downsampled_points.pcd
#   ~/.ros/fast_livo2/Log/Colmap/images/ + sparse/0/images.txt
#
# Then run Step 2:
#   ./scripts/build_semantic_from_fast_livo2.sh <scene_name>
set -euo pipefail

if [[ ! -f /opt/ros/jazzy/setup.bash ]]; then
  echo "ERROR: ROS 2 Jazzy not found at /opt/ros/jazzy/setup.bash" >&2
  exit 1
fi

root="$(cd "$(dirname "${BASH_SOURCE[0]}")/.." && pwd)"
set +u
# shellcheck disable=SC1091
source /opt/ros/jazzy/setup.bash
if [[ -f "${root}/install/local_setup.bash" ]]; then
  # shellcheck disable=SC1091
  source "${root}/install/local_setup.bash"
fi
set -u
export RMW_IMPLEMENTATION="${RMW_IMPLEMENTATION:-rmw_cyclonedds_cpp}"
export ROS_DOMAIN_ID="${ROS_DOMAIN_ID:-87}"
export ROS_AUTOMATIC_DISCOVERY_RANGE="${ROS_AUTOMATIC_DISCOVERY_RANGE:-LOCALHOST}"
export CYCLONEDDS_URI="${CYCLONEDDS_URI:-<CycloneDDS><Domain><General><Interfaces><NetworkInterface name=\"lo\"/></Interfaces></General></Domain></CycloneDDS>}"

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
cam_cfg="${root}/src/fast_livo2/config/camera_go2_front.yaml"
override_cfg="${root}/src/go2_semantic_map/config/fast_livo2_export_override.yaml"

rsp_pid=""
cleanup_rsp() {
  if [[ -n "${rsp_pid}" ]] && kill -0 "${rsp_pid}" 2>/dev/null; then
    kill -TERM "${rsp_pid}" 2>/dev/null || true
    wait "${rsp_pid}" 2>/dev/null || true
  fi
}
trap cleanup_rsp EXIT

echo "[run_fast_livo2_mapping] Starting robot_state_publisher (${ROBOT_MODEL})..."
ros2 run robot_state_publisher robot_state_publisher --ros-args \
  -p "robot_description:=${urdf_xml}" &
rsp_pid="$!"

echo "[run_fast_livo2_mapping] Configs:"
echo "  - ${livo_cfg}"
echo "  - ${cam_cfg}"
echo "  - ${override_cfg}"
echo "[run_fast_livo2_mapping] Checking sensor topics..."
active="$(ros2 topic list 2>/dev/null || true)"
for t in /livox/lidar /livox/imu /camera_front/image_raw; do
  if ! grep -qx "${t}" <<< "${active}"; then
    echo "[run_fast_livo2_mapping] WARNING: topic '${t}' not currently active." >&2
  fi
done

echo "[run_fast_livo2_mapping] Starting fastlivo_mapping (Ctrl+C once when finished to save PCD)..."
ros2 run fast_livo2 fastlivo_mapping --ros-args \
  --params-file "${livo_cfg}" \
  --params-file "${cam_cfg}" \
  --params-file "${override_cfg}" \
  "$@"

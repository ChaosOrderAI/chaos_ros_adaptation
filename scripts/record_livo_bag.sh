#!/usr/bin/env bash
# Phase 0 helper: record a ROS 2 MCAP bag for FAST-LIVO2 + semantic mapping.
#
# Usage:
#   ./scripts/record_livo_bag.sh [output_dir] [--with-slam]
#
# Examples:
#   ./scripts/record_livo_bag.sh bags/livo_corridor_01
#   ./scripts/record_livo_bag.sh bags/livo_corridor_01 --with-slam
set -euo pipefail

if [[ ! -f /opt/ros/jazzy/setup.bash ]]; then
  echo "ERROR: ROS 2 Jazzy not found at /opt/ros/jazzy/setup.bash" >&2
  exit 1
fi

set +u
# shellcheck disable=SC1091
source /opt/ros/jazzy/setup.bash
root="$(cd "$(dirname "${BASH_SOURCE[0]}")/.." && pwd)"
if [[ -f "${root}/install/local_setup.bash" ]]; then
  # shellcheck disable=SC1091
  source "${root}/install/local_setup.bash"
fi
set -u

out_dir=""
with_slam=false

for arg in "$@"; do
  case "${arg}" in
    --with-slam)
      with_slam=true
      ;;
    -h|--help)
      sed -n '2,10p' "$0"
      exit 0
      ;;
    *)
      if [[ -z "${out_dir}" ]]; then
        out_dir="${arg}"
      else
        echo "Unknown argument: ${arg}" >&2
        exit 1
      fi
      ;;
  esac
done

if [[ -z "${out_dir}" ]]; then
  ts="$(date +%Y%m%d_%H%M%S)"
  out_dir="${root}/bags/livo_${ts}"
fi

mkdir -p "$(dirname "${out_dir}")"

topics=(
  /livox/lidar
  /livox/imu
  /camera_front/image_raw
  /camera_front/camera_info
)

if [[ "${with_slam}" == true ]]; then
  topics+=(
    /aft_mapped_to_init
    /cloud_registered
    /cloud_registered_rgb
    /tf
    /tf_static
    /map
  )
fi

echo "[record_livo_bag] Output directory : ${out_dir}"
echo "[record_livo_bag] Storage format   : mcap"
echo "[record_livo_bag] Topics           : ${topics[*]}"
echo "[record_livo_bag] Checking active ROS 2 topics..."

active_topics="$(ros2 topic list 2>/dev/null || true)"
for t in /livox/lidar /livox/imu /camera_front/image_raw; do
  if ! grep -qx "${t}" <<< "${active_topics}"; then
    echo "[record_livo_bag] WARNING: topic '${t}' is not currently advertised." >&2
  fi
done

echo "[record_livo_bag] Starting recording (Ctrl+C to stop)..."
exec ros2 bag record -s mcap -o "${out_dir}" "${topics[@]}"

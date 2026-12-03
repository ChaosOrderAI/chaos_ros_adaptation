#!/usr/bin/env bash
# Start the LAN-accessible Live FAST-LIVO2 & 3D Semantic Map Web Visualizer on Jetson Orin.
#
# Usage:
#   ./scripts/run_semantic_web.sh [--port 8080] [--maps-root maps/semantic] [--use-clip] [--no-ros]
set -euo pipefail

root="$(cd "$(dirname "${BASH_SOURCE[0]}")/.." && pwd)"
cd "${root}"

# Source ROS 2 Jazzy so the live FAST-LIVO2 topic bridge (rclpy) connects automatically.
if [[ -f /opt/ros/jazzy/setup.bash ]]; then
  set +u
  # shellcheck disable=SC1091
  source /opt/ros/jazzy/setup.bash
  if [[ -f "${root}/install/local_setup.bash" ]]; then
    # shellcheck disable=SC1091
    source "${root}/install/local_setup.bash"
  fi
  set -u
fi

# Ensure live source tree takes precedence over any older colcon build/ copy.
export PYTHONPATH="${root}/src/go2_semantic_map:${PYTHONPATH:-}"
export RMW_IMPLEMENTATION="${RMW_IMPLEMENTATION:-rmw_cyclonedds_cpp}"
export ROS_DOMAIN_ID="${ROS_DOMAIN_ID:-87}"
export ROS_AUTOMATIC_DISCOVERY_RANGE="${ROS_AUTOMATIC_DISCOVERY_RANGE:-LOCALHOST}"
export CYCLONEDDS_URI="${CYCLONEDDS_URI:-<CycloneDDS><Domain><General><Interfaces><NetworkInterface name=\"lo\"/></Interfaces></General><Discovery><ParticipantIndex>auto</ParticipantIndex><MaxAutoParticipantIndex>64</MaxAutoParticipantIndex></Discovery></Domain></CycloneDDS>}"

py="${root}/.venv-semantic/bin/python"
if [[ ! -x "${py}" ]]; then
  py="python3"
fi

# Generate a demo map if maps/semantic has no sessions yet so the Semantic tab is immediately usable.
if [[ ! -d "${root}/maps/semantic" ]] || ! find "${root}/maps/semantic" -maxdepth 2 -name semantic_map.json | grep -q .; then
  echo "[run_semantic_web] No semantic maps found; generating demo_office scene..."
  "${py}" -m go2_semantic_map.web.demo_scene --out-dir "${root}/maps/semantic/demo_office"
fi

exec "${py}" -m go2_semantic_map.web.server --maps-root "${root}/maps/semantic" --host 0.0.0.0 "$@"

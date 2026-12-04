#!/usr/bin/env bash
# Dual-board (Intel NUC + Jetson Orin NX) ROS 2 / VLM environment helper.
#
# Usage (source in a shell or launch script):
#   # Mode 1 (recommended): NUC runs all ROS 2 on loopback (`lo`), Orin serves Gemma4 HTTP
#   source ./scripts/dual_board_env.sh
#
#   # Mode 2 (optional): Cross-board ROS 2 over dedicated ETH port (unicast, no multicast)
#   ROS_DDS_MODE=dual BRIDGE_IFACE=enp2s0 source ./scripts/dual_board_env.sh
#
#   # Print resolved exports without modifying the current shell:
#   ROS_DDS_MODE=dual BRIDGE_IFACE=enp2s0 ./scripts/dual_board_env.sh --print

_dual_board_is_sourced=0
if [[ "${BASH_SOURCE[0]}" != "${0}" ]]; then
  _dual_board_is_sourced=1
fi

_dual_board_fail() {
  echo "[dual_board_env] ERROR: $*" >&2
  if [[ "${_dual_board_is_sourced}" -eq 1 ]]; then
    return 1
  fi
  exit 1
}

_dual_board_check_sensor_guardrail() {
  local iface="$1"
  if command -v ip >/dev/null 2>&1; then
    if ip -4 -o addr show dev "${iface}" 2>/dev/null | grep -qE '192\.168\.123\.'; then
      _dual_board_fail "Interface '${iface}' carries sensor subnet 192.168.123.0/24; refusing to bind cross-board DDS to it!"
    fi
  fi
}

_dual_board_apply() {
  export RMW_IMPLEMENTATION="${RMW_IMPLEMENTATION:-rmw_cyclonedds_cpp}"
  export ROS_DOMAIN_ID="${ROS_DOMAIN_ID:-87}"
  export NUC_IP="${NUC_IP:-10.42.0.1}"
  export ORIN_IP="${ORIN_IP:-10.42.0.2}"
  export VLM_PORT="${VLM_PORT:-8081}"
  export VLM_ENDPOINT="${VLM_ENDPOINT:-http://${ORIN_IP}:${VLM_PORT}}"
  export ROS_DDS_MODE="${ROS_DDS_MODE:-local}"

  # Ensure libcurl / curl never routes local or dedicated-ETH VLM traffic through system HTTP/SOCKS proxies.
  local vlm_host=""
  vlm_host="$(echo "${VLM_ENDPOINT}" | sed -E 's|^https?://([^/:]+).*$|\1|')"
  local extra_no_proxy="127.0.0.1,localhost,${NUC_IP},${ORIN_IP}"
  if [[ -n "${vlm_host}" && ",${extra_no_proxy}," != *",${vlm_host},"* ]]; then
    extra_no_proxy="${extra_no_proxy},${vlm_host}"
  fi
  if [[ -n "${NO_PROXY:-}" ]]; then
    export NO_PROXY="${NO_PROXY},${extra_no_proxy}"
  else
    export NO_PROXY="${extra_no_proxy}"
  fi
  export no_proxy="${NO_PROXY}"

  case "${ROS_DDS_MODE}" in
    local)
      export ROS_AUTOMATIC_DISCOVERY_RANGE="LOCALHOST"
      export CYCLONEDDS_URI='<CycloneDDS><Domain><General><Interfaces><NetworkInterface name="lo"/></Interfaces></General><Discovery><ParticipantIndex>auto</ParticipantIndex><MaxAutoParticipantIndex>64</MaxAutoParticipantIndex></Discovery></Domain></CycloneDDS>'
      ;;
    dual)
      if [[ -z "${BRIDGE_IFACE:-}" ]]; then
        _dual_board_fail "ROS_DDS_MODE=dual requires BRIDGE_IFACE=<dedicated_eth_nic> (e.g., enp2s0 on NUC or eth0 on Orin)."
        return 1
      fi
      _dual_board_check_sensor_guardrail "${BRIDGE_IFACE}" || return 1
      export ROS_AUTOMATIC_DISCOVERY_RANGE="SUBNET"
      export CYCLONEDDS_URI="<CycloneDDS><Domain><General><Interfaces><NetworkInterface name=\"${BRIDGE_IFACE}\"/></Interfaces><AllowMulticast>false</AllowMulticast></General><Discovery><ParticipantIndex>auto</ParticipantIndex><MaxAutoParticipantIndex>64</MaxAutoParticipantIndex><Peers><Peer address=\"${NUC_IP}\"/><Peer address=\"${ORIN_IP}\"/></Peers></Discovery></Domain></CycloneDDS>"
      ;;
    *)
      _dual_board_fail "Unsupported ROS_DDS_MODE='${ROS_DDS_MODE}' (expected 'local' or 'dual')."
      return 1
      ;;
  esac
}

if _dual_board_apply; then
  if [[ "${_dual_board_is_sourced}" -eq 0 ]]; then
    if [[ "${1:-}" == "--print" || -z "${1:-}" ]]; then
      printf 'export RMW_IMPLEMENTATION=%q\n' "${RMW_IMPLEMENTATION}"
      printf 'export ROS_DOMAIN_ID=%q\n' "${ROS_DOMAIN_ID}"
      printf 'export ROS_AUTOMATIC_DISCOVERY_RANGE=%q\n' "${ROS_AUTOMATIC_DISCOVERY_RANGE}"
      printf 'export CYCLONEDDS_URI=%q\n' "${CYCLONEDDS_URI}"
      printf 'export NUC_IP=%q\n' "${NUC_IP}"
      printf 'export ORIN_IP=%q\n' "${ORIN_IP}"
      printf 'export VLM_ENDPOINT=%q\n' "${VLM_ENDPOINT}"
      printf 'export NO_PROXY=%q\n' "${NO_PROXY}"
      printf 'export no_proxy=%q\n' "${no_proxy}"
    else
      echo "Usage: [ROS_DDS_MODE=local|dual] [BRIDGE_IFACE=<eth>] source $0" >&2
      exit 2
    fi
  fi
fi

unset -f _dual_board_fail _dual_board_check_sensor_guardrail _dual_board_apply
unset _dual_board_is_sourced

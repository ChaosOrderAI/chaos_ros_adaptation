#!/usr/bin/env bash
# Configure a dedicated Ethernet port between the Intel NUC (FAST-LIVO2 + SLAM + Nav)
# and Jetson Orin NX (Gemma4 VLM) using Static-IP DHCP (DHCP MAC->IP reservation).
#
# NUC acts as the DHCP server on its dedicated ETH port (default 10.42.0.1/24 via
# NetworkManager `ipv4.method shared` + dnsmasq-shared.d static host reservation)
# and always assigns the fixed IP (default 10.42.0.2) to Orin NX's MAC address.
# Orin NX stays a clean DHCP client on its dedicated ETH port.
#
# Safety guardrail: refuses to touch any interface holding 192.168.123.0/24
# (Livox Mid-360 / Hikrobot GigE / InfiniteSense sync board / Unitree Go2).
set -euo pipefail

ROLE=""
IFACE=""
ORIN_MAC=""
NUC_CIDR="10.42.0.1/24"
ORIN_IP="10.42.0.2"
ORIN_HOSTNAME="orin-nx"
CON_NAME="chaos-dual-eth"
NEVER_DEFAULT="true"
DRY_RUN="false"
ACTION="apply"

usage() {
  cat <<'EOF'
Usage:
  # 1) On NUC (DHCP server with fixed IP reservation for Orin NX):
  sudo ./scripts/setup_dual_board_eth_dhcp.sh \
    --role nuc --iface enp2s0 --orin-mac 48:b0:2d:aa:bb:cc

  # 2) On Orin NX (DHCP client on dedicated ETH port):
  sudo ./scripts/setup_dual_board_eth_dhcp.sh \
    --role orin --iface eth0

  # Inspect status or preview commands without modifying anything:
  ./scripts/setup_dual_board_eth_dhcp.sh --role nuc --iface enp2s0 --orin-mac 48:b0:2d:aa:bb:cc --dry-run
  ./scripts/setup_dual_board_eth_dhcp.sh --status --iface enp2s0
  sudo ./scripts/setup_dual_board_eth_dhcp.sh --remove --role nuc --con-name chaos-dual-eth

Options:
  --role nuc|orin          Host role (required for apply/remove)
  --iface <ifname>         Dedicated Ethernet interface (e.g., enp2s0, eth0)
  --orin-mac <MAC>         Orin NX ETH MAC address (required for --role nuc)
  --nuc-cidr <ip/prefix>   NUC fixed IP/CIDR on dedicated port (default: 10.42.0.1/24)
  --orin-ip <ip>           Fixed DHCP IP reserved for Orin NX (default: 10.42.0.2)
  --orin-hostname <name>   Hostname announced by dnsmasq for Orin (default: orin-nx)
  --con-name <name>        NetworkManager connection name (default: chaos-dual-eth)
  --default-route          (orin only) Allow Orin to use NUC shared ETH as default gateway (NAT internet)
  --dry-run                Print actions without executing them
  --status                 Show current interface, NetworkManager, and DHCP lease status
  --remove                 Remove the NetworkManager connection (and dnsmasq reservation on nuc)
  -h, --help               Show this help message
EOF
}

while [[ $# -gt 0 ]]; do
  case "$1" in
    --role) ROLE="${2:-}"; shift 2 ;;
    --iface) IFACE="${2:-}"; shift 2 ;;
    --orin-mac) ORIN_MAC="${2:-}"; shift 2 ;;
    --nuc-cidr) NUC_CIDR="${2:-}"; shift 2 ;;
    --orin-ip) ORIN_IP="${2:-}"; shift 2 ;;
    --orin-hostname) ORIN_HOSTNAME="${2:-}"; shift 2 ;;
    --con-name) CON_NAME="${2:-}"; shift 2 ;;
    --default-route) NEVER_DEFAULT="false"; shift ;;
    --dry-run) DRY_RUN="true"; shift ;;
    --status) ACTION="status"; shift ;;
    --remove) ACTION="remove"; shift ;;
    -h|--help) usage; exit 0 ;;
    *)
      echo "[setup_dual_eth] ERROR: Unknown argument '$1'" >&2
      usage >&2
      exit 2
      ;;
  esac
done

DNSMASQ_DIR="/etc/NetworkManager/dnsmasq-shared.d"
DNSMASQ_CONF="${DNSMASQ_DIR}/${CON_NAME}-static.conf"

run_cmd() {
  if [[ "${DRY_RUN}" == "true" ]]; then
    printf '[dry-run]'
    printf ' %q' "$@"
    printf '\n'
  else
    "$@"
  fi
}

require_root() {
  if [[ "${DRY_RUN}" == "false" && "${EUID}" -ne 0 ]]; then
    echo "[setup_dual_eth] ERROR: Must run as root (use sudo), or pass --dry-run." >&2
    exit 1
  fi
}

validate_ipv4() {
  local ip="$1"
  [[ "${ip}" =~ ^([0-9]{1,3}\.){3}[0-9]{1,3}$ ]] || return 1
  local IFS=.
  # shellcheck disable=SC2206
  local octets=(${ip})
  for o in "${octets[@]}"; do
    (( o >= 0 && o <= 255 )) || return 1
  done
}

validate_cidr() {
  local cidr="$1"
  [[ "${cidr}" == */* ]] || return 1
  local ip="${cidr%/*}"
  local prefix="${cidr#*/}"
  validate_ipv4 "${ip}" || return 1
  [[ "${prefix}" =~ ^[0-9]+$ ]] && (( prefix >= 8 && prefix <= 30 ))
}

validate_mac() {
  local mac="$1"
  [[ "${mac}" =~ ^([0-9a-fA-F]{2}:){5}[0-9a-fA-F]{2}$ ]]
}

check_sensor_subnet_guardrail() {
  local iface="$1"
  if [[ -z "${iface}" ]]; then
    return 0
  fi
  if [[ "${NUC_CIDR}" == 192.168.123.* || "${ORIN_IP}" == 192.168.123.* ]]; then
    echo "[setup_dual_eth] ERROR: Refusing to use 192.168.123.0/24 (reserved for LiDAR/camera/sync/Go2 sensor network)." >&2
    exit 1
  fi
  if command -v ip >/dev/null 2>&1; then
    if ip -4 -o addr show dev "${iface}" 2>/dev/null | grep -qE '192\.168\.123\.'; then
      echo "[setup_dual_eth] ERROR: Interface '${iface}' currently carries sensor subnet 192.168.123.0/24!" >&2
      echo "[setup_dual_eth] Use a dedicated second Ethernet port so Mid-360/Hikrobot traffic stays isolated." >&2
      exit 1
    fi
  fi
}

show_status() {
  echo "=== Dual-Board Dedicated ETH Status ==="
  if command -v ip >/dev/null 2>&1; then
    if [[ -n "${IFACE}" ]]; then
      ip -br addr show dev "${IFACE}" 2>/dev/null || echo "Interface '${IFACE}' not found."
    else
      ip -br addr
    fi
  fi
  if command -v nmcli >/dev/null 2>&1; then
    echo ""
    echo "--- NetworkManager connection (${CON_NAME}) ---"
    nmcli -t -f NAME,TYPE,DEVICE,STATE con show "${CON_NAME}" 2>/dev/null || echo "Connection '${CON_NAME}' not configured."
  fi
  if [[ -f "${DNSMASQ_CONF}" ]]; then
    echo ""
    echo "--- Static DHCP reservation (${DNSMASQ_CONF}) ---"
    cat "${DNSMASQ_CONF}"
  fi
  if [[ -n "${IFACE}" && -f "/var/lib/NetworkManager/dnsmasq-${IFACE}.leases" ]]; then
    echo ""
    echo "--- Active DHCP leases ---"
    cat "/var/lib/NetworkManager/dnsmasq-${IFACE}.leases"
  fi
}

if [[ "${ACTION}" == "status" ]]; then
  show_status
  exit 0
fi

if [[ "${ROLE}" != "nuc" && "${ROLE}" != "orin" ]]; then
  echo "[setup_dual_eth] ERROR: --role must be 'nuc' or 'orin'." >&2
  usage >&2
  exit 2
fi

if [[ "${ACTION}" == "remove" ]]; then
  require_root
  if ! command -v nmcli >/dev/null 2>&1; then
    echo "[setup_dual_eth] ERROR: nmcli not found." >&2
    exit 1
  fi
  if nmcli con show "${CON_NAME}" >/dev/null 2>&1 || [[ "${DRY_RUN}" == "true" ]]; then
    run_cmd nmcli con delete "${CON_NAME}"
  fi
  if [[ "${ROLE}" == "nuc" && ( -f "${DNSMASQ_CONF}" || "${DRY_RUN}" == "true" ) ]]; then
    run_cmd rm -f "${DNSMASQ_CONF}"
  fi
  echo "[setup_dual_eth] Removed '${CON_NAME}' (${ROLE})."
  exit 0
fi

# Apply flow
if [[ -z "${IFACE}" ]]; then
  echo "[setup_dual_eth] ERROR: --iface <eth> is required." >&2
  exit 2
fi
if ! command -v nmcli >/dev/null 2>&1 && [[ "${DRY_RUN}" == "false" ]]; then
  echo "[setup_dual_eth] ERROR: nmcli (NetworkManager) is required." >&2
  exit 1
fi

check_sensor_subnet_guardrail "${IFACE}"
require_root

if [[ "${DRY_RUN}" == "false" ]] && command -v ip >/dev/null 2>&1; then
  if ! ip link show dev "${IFACE}" >/dev/null 2>&1; then
    echo "[setup_dual_eth] ERROR: Interface '${IFACE}' does not exist. Available interfaces:" >&2
    ip -br link >&2
    exit 1
  fi
fi

if [[ "${ROLE}" == "nuc" ]]; then
  if [[ -z "${ORIN_MAC}" ]]; then
    echo "[setup_dual_eth] ERROR: --orin-mac <MAC> is required for --role nuc." >&2
    exit 2
  fi
  if ! validate_mac "${ORIN_MAC}"; then
    echo "[setup_dual_eth] ERROR: Invalid MAC address '${ORIN_MAC}' (expected xx:xx:xx:xx:xx:xx)." >&2
    exit 2
  fi
  if ! validate_cidr "${NUC_CIDR}"; then
    echo "[setup_dual_eth] ERROR: Invalid --nuc-cidr '${NUC_CIDR}' (e.g. 10.42.0.1/24)." >&2
    exit 2
  fi
  if ! validate_ipv4 "${ORIN_IP}"; then
    echo "[setup_dual_eth] ERROR: Invalid --orin-ip '${ORIN_IP}' (e.g. 10.42.0.2)." >&2
    exit 2
  fi
  if [[ "${NUC_CIDR%/*}" == "${ORIN_IP}" ]]; then
    echo "[setup_dual_eth] ERROR: NUC IP (${NUC_CIDR%/*}) and Orin IP (${ORIN_IP}) must differ." >&2
    exit 2
  fi

  if [[ "${DRY_RUN}" == "false" ]] && ! command -v dnsmasq >/dev/null 2>&1; then
    echo "[setup_dual_eth] ERROR: 'dnsmasq' (dnsmasq-base) is not installed; NetworkManager shared DHCP needs it." >&2
    echo "[setup_dual_eth] Install via: sudo apt-get update && sudo apt-get install -y dnsmasq-base" >&2
    exit 1
  fi

  orin_mac_lower="$(echo "${ORIN_MAC}" | tr '[:upper:]' '[:lower:]')"
  echo "[setup_dual_eth] Configuring NUC dedicated ETH '${IFACE}' as Static-IP DHCP server:"
  echo "  Connection : ${CON_NAME}"
  echo "  NUC IP     : ${NUC_CIDR}"
  echo "  Orin Lease : ${orin_mac_lower} -> ${ORIN_IP} (${ORIN_HOSTNAME})"

  run_cmd mkdir -p "${DNSMASQ_DIR}"
  if [[ "${DRY_RUN}" == "true" ]]; then
    echo "[dry-run] write ${DNSMASQ_CONF}:"
    echo "  dhcp-host=${orin_mac_lower},${ORIN_HOSTNAME},${ORIN_IP},infinite"
  else
    cat > "${DNSMASQ_CONF}" <<EOF
# Managed by scripts/setup_dual_board_eth_dhcp.sh (${CON_NAME})
# Static DHCP lease for dedicated Orin NX VLM board over ${IFACE}.
dhcp-host=${orin_mac_lower},${ORIN_HOSTNAME},${ORIN_IP},infinite
EOF
  fi

  if [[ "${DRY_RUN}" == "false" ]] && nmcli con show "${CON_NAME}" >/dev/null 2>&1; then
    run_cmd nmcli con modify "${CON_NAME}" \
      connection.interface-name "${IFACE}" \
      connection.autoconnect yes \
      ipv4.method shared \
      ipv4.addresses "${NUC_CIDR}" \
      ipv6.method ignore
  else
    run_cmd nmcli con add type ethernet \
      ifname "${IFACE}" \
      con-name "${CON_NAME}" \
      connection.autoconnect yes \
      ipv4.method shared \
      ipv4.addresses "${NUC_CIDR}" \
      ipv6.method ignore
  fi

  # Restart connection so dnsmasq reloads the static dhcp-host file cleanly.
  if [[ "${DRY_RUN}" == "false" ]]; then
    nmcli con down "${CON_NAME}" >/dev/null 2>&1 || true
  fi
  run_cmd nmcli con up "${CON_NAME}"

  echo "[setup_dual_eth] Done. Connect Orin NX to '${IFACE}' and verify with:"
  echo "  ./scripts/check_dual_board_bridge.sh --iface ${IFACE} --orin-ip ${ORIN_IP}"
else
  # Orin NX DHCP client role
  echo "[setup_dual_eth] Configuring Orin NX dedicated ETH '${IFACE}' as DHCP client:"
  echo "  Connection   : ${CON_NAME}"
  echo "  never-default: ${NEVER_DEFAULT}"

  if [[ "${DRY_RUN}" == "false" ]] && nmcli con show "${CON_NAME}" >/dev/null 2>&1; then
    run_cmd nmcli con modify "${CON_NAME}" \
      connection.interface-name "${IFACE}" \
      connection.autoconnect yes \
      ipv4.method auto \
      ipv4.never-default "${NEVER_DEFAULT}" \
      ipv6.method ignore
  else
    run_cmd nmcli con add type ethernet \
      ifname "${IFACE}" \
      con-name "${CON_NAME}" \
      connection.autoconnect yes \
      ipv4.method auto \
      ipv4.never-default "${NEVER_DEFAULT}" \
      ipv6.method ignore
  fi
  run_cmd nmcli con up "${CON_NAME}"

  echo "[setup_dual_eth] Done. Verify assigned fixed IP with: ip -br addr show dev ${IFACE}"
fi

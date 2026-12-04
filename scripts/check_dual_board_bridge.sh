#!/usr/bin/env bash
# Verify dedicated ETH bridge, Static-IP DHCP lease, and Gemma4 VLM endpoint
# between Intel NUC (SLAM + Nav) and Jetson Orin NX (Gemma4 VLM).
set -euo pipefail

IFACE=""
ORIN_IP="${ORIN_IP:-10.42.0.2}"
VLM_PORT="${VLM_PORT:-8081}"
VLM_MODEL="${VLM_MODEL:-gemma-4-e4b}"
PROBE_VLM="false"

usage() {
  cat <<'EOF'
Usage: ./scripts/check_dual_board_bridge.sh [OPTIONS]

Options:
  --iface <ifname>   Dedicated ETH interface on NUC (optional, checks link speed/duplex & DHCP lease)
  --orin-ip <ip>     Fixed DHCP IP of Orin NX (default: 10.42.0.2)
  --port <port>      Gemma4 llama-server port (default: 8081)
  --model <alias>    Model alias for --probe-vlm (default: gemma-4-e4b)
  --probe-vlm        Send a tiny test completion to measure real HTTP RTT over ETH
  -h, --help         Show this help
EOF
}

while [[ $# -gt 0 ]]; do
  case "$1" in
    --iface) IFACE="${2:-}"; shift 2 ;;
    --orin-ip) ORIN_IP="${2:-}"; shift 2 ;;
    --port) VLM_PORT="${2:-}"; shift 2 ;;
    --model) VLM_MODEL="${2:-}"; shift 2 ;;
    --probe-vlm) PROBE_VLM="true"; shift ;;
    -h|--help) usage; exit 0 ;;
    *) echo "[check_dual_bridge] ERROR: Unknown option '$1'" >&2; usage >&2; exit 2 ;;
  esac
done

failures=0
pass() { echo "[PASS] $*"; }
warn() { echo "[WARN] $*"; }
fail() { echo "[FAIL] $*" >&2; failures=$((failures + 1)); }

echo "=== Dual-Board ETH Bridge Diagnostics (Orin=${ORIN_IP}:${VLM_PORT}) ==="

# 1. Dedicated interface checks
if [[ -n "${IFACE}" ]]; then
  if ip link show dev "${IFACE}" >/dev/null 2>&1; then
    addr_line="$(ip -4 -o addr show dev "${IFACE}" | awk '{print $4}' | tr '\n' ' ')"
    if [[ "${addr_line}" == *192.168.123.* ]]; then
      fail "Interface ${IFACE} carries sensor subnet 192.168.123.0/24 (${addr_line})! Must use a separate NIC."
    elif [[ -n "${addr_line}" ]]; then
      pass "Interface ${IFACE} isolated from sensor subnet (IPv4: ${addr_line% })"
    else
      fail "Interface ${IFACE} has no IPv4 address assigned."
    fi

    if command -v ethtool >/dev/null 2>&1; then
      eth_info="$(ethtool "${IFACE}" 2>/dev/null || true)"
      speed="$(echo "${eth_info}" | awk -F': ' '/Speed:/{print $2}')"
      duplex="$(echo "${eth_info}" | awk -F': ' '/Duplex:/{print $2}')"
      link="$(echo "${eth_info}" | awk -F': ' '/Link detected:/{print $2}')"
      if [[ "${link}" == "yes" ]]; then
        if [[ "${duplex}" == "Full" ]]; then
          pass "Link up on ${IFACE}: ${speed:-unknown} ${duplex}-Duplex"
        else
          fail "Link on ${IFACE} is not Full-Duplex (${speed:-unknown} ${duplex:-unknown})!"
        fi
      else
        fail "No physical Ethernet carrier detected on ${IFACE}."
      fi
    fi

    lease_file="/var/lib/NetworkManager/dnsmasq-${IFACE}.leases"
    if [[ -f "${lease_file}" ]]; then
      if grep -qw "${ORIN_IP}" "${lease_file}"; then
        pass "Static DHCP lease active for ${ORIN_IP}: $(grep -w "${ORIN_IP}" "${lease_file}")"
      else
        warn "Lease file ${lease_file} exists, but ${ORIN_IP} not listed yet."
      fi
    else
      warn "No NetworkManager dnsmasq lease file at ${lease_file} (expected only on NUC DHCP server)."
    fi
  else
    fail "Interface '${IFACE}' does not exist."
  fi
fi

# 2. ICMP reachability & RTT
if ping_out="$(ping -c 3 -W 1 "${ORIN_IP}" 2>&1)"; then
  rtt="$(echo "${ping_out}" | awk -F'/' '/rtt|round-trip/{print $5 " ms"}')"
  pass "ICMP ping to ${ORIN_IP} OK (avg RTT: ${rtt:-n/a})"
else
  fail "ICMP ping to ${ORIN_IP} failed."
fi

# 3. Gemma4 HTTP /health & /v1/models
endpoint="http://${ORIN_IP}:${VLM_PORT}"
if command -v curl >/dev/null 2>&1; then
  if health_body="$(curl --noproxy '*' -sf --max-time 3 "${endpoint}/health" 2>/dev/null)"; then
    pass "Gemma4 /health OK (${endpoint}/health): ${health_body}"
  else
    fail "Gemma4 /health unreachable at ${endpoint}/health"
  fi

  if models_body="$(curl --noproxy '*' -sf --max-time 3 "${endpoint}/v1/models" 2>/dev/null)"; then
    pass "OpenAI /v1/models reachable (${#models_body} bytes)"
  else
    warn "OpenAI /v1/models did not respond at ${endpoint}/v1/models"
  fi

  if [[ "${PROBE_VLM}" == "true" ]]; then
    payload="$(printf '{"model":"%s","messages":[{"role":"user","content":"Reply with OK"}],"max_tokens":8,"temperature":0.0}' "${VLM_MODEL}")"
    t0_ms="$(date +%s%3N)"
    if probe_out="$(curl --noproxy '*' -sf --max-time 15 -H 'Content-Type: application/json' -d "${payload}" "${endpoint}/v1/chat/completions" 2>/dev/null)"; then
      t1_ms="$(date +%s%3N)"
      dt_ms="$((t1_ms - t0_ms))"
      pass "VLM completion probe succeeded in ${dt_ms} ms (${#probe_out} bytes)"
    else
      fail "VLM completion probe failed at ${endpoint}/v1/chat/completions"
    fi
  fi
else
  fail "'curl' is required to probe HTTP endpoints."
fi

echo ""
if [[ "${failures}" -eq 0 ]]; then
  echo "All dual-board bridge checks passed."
  exit 0
else
  echo "${failures} check(s) failed." >&2
  exit 1
fi

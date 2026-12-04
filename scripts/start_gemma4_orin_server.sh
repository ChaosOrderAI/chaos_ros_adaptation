#!/usr/bin/env bash
# Launch quantized Gemma4 E4B multimodal llama-server on Jetson Orin (15–16 GiB unified RAM)
# with strict cgroup memory cap and MemorySwapMax=0 so CUDA/nvmap pages never stall on swap.
#
# Single-board mode (default, shares RAM with SLAM/navigation):
#   ./scripts/start_gemma4_orin_server.sh
#
# Dedicated dual-board VLM mode (Orin NX runs Gemma4 only, bridged to NUC via dedicated ETH):
#   DEDICATED_VLM=true HOST=10.42.0.2 PORT=8081 ./scripts/start_gemma4_orin_server.sh
#   # Or bind all interfaces (recommended when started by systemd before DHCP finishes):
#   DEDICATED_VLM=true ./scripts/start_gemma4_orin_server.sh
set -euo pipefail

if [[ "${1:-}" == "-h" || "${1:-}" == "--help" ]]; then
  cat <<'EOF'
Usage: [ENV_VARS] ./scripts/start_gemma4_orin_server.sh

Environment variables:
  DEDICATED_VLM     true|false (default: false)
                    When true, uses dedicated Orin NX VLM defaults:
                      HOST=0.0.0.0, MEM_MAX=12000M, CTX_SIZE=2048, IMAGE_MAX_TOKENS=256
  HOST              Listen address (default: 127.0.0.1, or 0.0.0.0 if DEDICATED_VLM=true)
  PORT              Listen port (default: 8081)
  MODEL_ALIAS       Served OpenAI model alias (default: gemma-4-e4b)
  MODEL_GGUF        Path to Gemma4 GGUF model
  MMPROJ_GGUF       Path to multimodal projector GGUF
  LLAMA_SERVER_BIN  Path to llama-server binary
  MEM_MAX           systemd cgroup MemoryMax (default: 8500M, or 12000M if DEDICATED_VLM=true)
  CTX_SIZE          Context window tokens (default: 1024, or 2048 if DEDICATED_VLM=true)
  IMAGE_MAX_TOKENS  Max vision tokens per image (default: 128, or 256 if DEDICATED_VLM=true)
  GPU_LAYERS        Number of GPU layers (default: 99)
  PARALLEL          Concurrent slots (default: 1)
EOF
  exit 0
fi

DEDICATED_VLM="${DEDICATED_VLM:-false}"
if [[ "${DEDICATED_VLM}" == "true" ]]; then
  default_host="0.0.0.0"
  default_mem_max="12000M"
  default_ctx_size="2048"
  default_img_tokens="256"
else
  default_host="127.0.0.1"
  default_mem_max="8500M"
  default_ctx_size="1024"
  default_img_tokens="128"
fi

MODEL_GGUF="${MODEL_GGUF:-/home/nvidia/models/gemma4/gemma-4-E4B-it-Q4_0.gguf}"
MMPROJ_GGUF="${MMPROJ_GGUF:-/home/nvidia/models/gemma4/mmproj-gemma-4-E4B-it-Q8_0.gguf}"
MODEL_ALIAS="${MODEL_ALIAS:-gemma-4-e4b}"
HOST="${HOST:-${default_host}}"
PORT="${PORT:-8081}"
MEM_MAX="${MEM_MAX:-${default_mem_max}}"
CTX_SIZE="${CTX_SIZE:-${default_ctx_size}}"
IMAGE_MAX_TOKENS="${IMAGE_MAX_TOKENS:-${default_img_tokens}}"
GPU_LAYERS="${GPU_LAYERS:-99}"
PARALLEL="${PARALLEL:-1}"

if [[ -z "${LLAMA_SERVER_BIN:-}" ]]; then
  if [[ -x "/home/nvidia/llama.cpp/build/bin/llama-server" ]]; then
    LLAMA_SERVER_BIN="/home/nvidia/llama.cpp/build/bin/llama-server"
  else
    LLAMA_SERVER_BIN="llama-server"
  fi
fi

if ! command -v "${LLAMA_SERVER_BIN}" >/dev/null 2>&1; then
  echo "[gemma4_orin] ERROR: '${LLAMA_SERVER_BIN}' not found in PATH." >&2
  exit 1
fi
if [[ ! -f "${MODEL_GGUF}" ]]; then
  echo "[gemma4_orin] ERROR: GGUF model not found at ${MODEL_GGUF}" >&2
  exit 1
fi
if [[ ! -f "${MMPROJ_GGUF}" ]]; then
  echo "[gemma4_orin] ERROR: multimodal projector GGUF not found at ${MMPROJ_GGUF}" >&2
  exit 1
fi

server_args=(
  "${LLAMA_SERVER_BIN}"
  --model "${MODEL_GGUF}"
  --mmproj "${MMPROJ_GGUF}"
  --alias "${MODEL_ALIAS}"
  --host "${HOST}"
  --port "${PORT}"
  --n-gpu-layers "${GPU_LAYERS}"
  --load-mode none
  --flash-attn on
  --cache-type-k q8_0
  --cache-type-v q8_0
  --reasoning off
  --reasoning-budget 0
  --image-max-tokens "${IMAGE_MAX_TOKENS}"
  --ctx-size "${CTX_SIZE}"
  --batch-size 512
  --ubatch-size 512
  --poll 80
  --parallel "${PARALLEL}"
)

# NOTE: Do NOT set MemoryHigh close to working set on Jetson unified memory with Swap=0:
# CUDA/nvmap pages are non-reclaimable, so cgroup v2 MemoryHigh synchronous reclaim
# stalls inference threads. Use a hard OOM guard MemoryMax + MemorySwapMax=0 only.
echo "[gemma4_orin] Starting Gemma4 E4B on http://${HOST}:${PORT} (dedicated=${DEDICATED_VLM}, ctx=${CTX_SIZE}, img_tokens=${IMAGE_MAX_TOKENS}, MemoryMax=${MEM_MAX}, Swap=0)..."
if systemd-run --user --scope -p "MemoryMax=${MEM_MAX}" -p MemorySwapMax=0 true >/dev/null 2>&1; then
  exec systemd-run --user --scope --unit="go2-gemma4-$$" \
    -p "MemoryMax=${MEM_MAX}" -p MemorySwapMax=0 \
    "${server_args[@]}"
else
  exec "${server_args[@]}"
fi

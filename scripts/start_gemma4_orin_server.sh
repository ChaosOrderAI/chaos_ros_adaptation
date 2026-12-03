#!/usr/bin/env bash
# Launch quantized Gemma4 E4B multimodal llama-server on Jetson Orin (15 GiB unified RAM)
# with strict cgroup memory cap (MemoryMax=5.5G, MemorySwapMax=0) so SLAM & control never OOM.
#
# Usage:
#   MODEL_GGUF=/path/to/gemma-4-E4B-it-Q4_K_M.gguf \
#   MMPROJ_GGUF=/path/to/mmproj-gemma-4-E4B-f16.gguf \
#   ./scripts/start_gemma4_orin_server.sh
set -euo pipefail

MODEL_GGUF="${MODEL_GGUF:-/home/nvidia/models/gemma4/gemma-4-E4B-it-Q4_0.gguf}"
MMPROJ_GGUF="${MMPROJ_GGUF:-/home/nvidia/models/gemma4/mmproj-gemma-4-E4B-it-Q8_0.gguf}"
HOST="${HOST:-127.0.0.1}"
PORT="${PORT:-8081}"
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
  --alias "gemma-4-e4b"
  --host "${HOST}"
  --port "${PORT}"
  --n-gpu-layers 99
  --load-mode none
  --flash-attn on
  --cache-type-k q8_0
  --cache-type-v q8_0
  --reasoning off
  --reasoning-budget 0
  --image-max-tokens 128
  --ctx-size 1024
  --batch-size 512
  --ubatch-size 512
  --poll 80
  --parallel 1
)

# NOTE: Do NOT set MemoryHigh close to working set on Jetson unified memory with Swap=0:
# CUDA/nvmap pages are non-reclaimable, so cgroup v2 MemoryHigh synchronous reclaim
# stalls inference threads. Use a hard OOM guard MemoryMax=8500M + MemorySwapMax=0 only.
echo "[gemma4_orin] Starting Gemma4 E4B on http://${HOST}:${PORT} (MemoryMax=8500M, Swap=0)..."
if systemd-run --user --scope -p MemoryMax=8500M -p MemorySwapMax=0 true >/dev/null 2>&1; then
  exec systemd-run --user --scope --unit="go2-gemma4-$$" \
    -p MemoryMax=8500M -p MemorySwapMax=0 \
    "${server_args[@]}"
else
  exec "${server_args[@]}"
fi

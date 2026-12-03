#!/usr/bin/env bash
# Reproducible uv environment setup for go2_semantic_map on Jetson Orin (ROS 2 Jazzy + CUDA 13.2).
set -euo pipefail

root="$(cd "$(dirname "${BASH_SOURCE[0]}")/.." && pwd)"
cd "${root}"

export PATH="${HOME}/.local/bin:${PATH}"
if ! command -v uv >/dev/null 2>&1; then
  echo "[setup_semantic_env] Installing uv..."
  curl -LsSf https://astral.sh/uv/install.sh | sh
fi

venv_dir="${root}/.venv-semantic"
if [[ ! -d "${venv_dir}" ]]; then
  echo "[setup_semantic_env] Creating ${venv_dir} (--system-site-packages)..."
  uv venv --python 3.12 --system-site-packages "${venv_dir}"
fi

echo "[setup_semantic_env] Installing CUDA 13 PyTorch + perception + rosbags dependencies..."
uv pip install --python "${venv_dir}/bin/python" \
  --index-url https://download.pytorch.org/whl/cu130 \
  --extra-index-url https://pypi.org/simple \
  --index-strategy unsafe-best-match \
  "numpy<2" torch torchvision scipy pyyaml pillow ultralytics open-clip-torch point-transformer-v3 rosbags pytest

echo "[setup_semantic_env] Installing go2_semantic_map in editable mode..."
uv pip install --python "${venv_dir}/bin/python" --no-deps -e "${root}/src/go2_semantic_map"

echo "[setup_semantic_env] Done. Activate with: source ${venv_dir}/bin/activate"

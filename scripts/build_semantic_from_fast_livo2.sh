#!/usr/bin/env bash
# Step 2: Build a full-scene 3D panoptic semantic map + scene graph from FAST-LIVO2 output,
# ready for immediate viewing in the LAN Web Visualizer.
#
# Usage:
#   ./scripts/build_semantic_from_fast_livo2.sh <scene_name> [--2d] [extra args...]
#
# Examples:
#   ./scripts/build_semantic_from_fast_livo2.sh corridor_01
#   ./scripts/build_semantic_from_fast_livo2.sh lab_01 --extra-vocab "fire extinguisher" "red toolbox"
#   ./scripts/build_semantic_from_fast_livo2.sh lab_01 --preset-3d ptv3_scannet --skip-clip
#   ./scripts/build_semantic_from_fast_livo2.sh lab_01 --2d   # legacy 2D YOLOE lifting mode
set -euo pipefail

if [[ $# -lt 1 ]] || [[ "$1" == "-h" ]] || [[ "$1" == "--help" ]]; then
  sed -n '2,13p' "$0"
  exit 0
fi

scene_name="$1"
shift

pipeline_stage="3d-panoptic"
if [[ $# -ge 1 ]] && [[ "$1" == "--2d" ]]; then
  pipeline_stage="all"
  shift
fi

root="$(cd "$(dirname "${BASH_SOURCE[0]}")/.." && pwd)"
cd "${root}"

py="${root}/.venv-semantic/bin/python"
if [[ ! -x "${py}" ]]; then
  echo "ERROR: ${py} not found. Run ./scripts/setup_semantic_env.sh first." >&2
  exit 1
fi

livo_log="${HOME}/.ros/fast_livo2/Log"
if [[ -f "${livo_log}/Colmap_async/sparse/0/images.txt" ]] && ls "${livo_log}/Colmap_async/images/"* >/dev/null 2>&1; then
  colmap_dir="${livo_log}/Colmap_async"
else
  colmap_dir="${livo_log}/Colmap"
fi
pcd_file="${livo_log}/pcd/hybrid_dense_map.pcd"
if [[ ! -f "${pcd_file}" ]]; then
  pcd_file="${livo_log}/pcd/all_raw_points.pcd"
fi
if [[ ! -f "${pcd_file}" ]]; then
  pcd_file="${livo_log}/pcd/all_downsampled_points.pcd"
fi

has_colmap=0
if [[ -f "${colmap_dir}/sparse/0/images.txt" ]]; then
  has_colmap=1
elif [[ "${pipeline_stage}" == "all" ]]; then
  echo "ERROR: Legacy --2d pipeline requires COLMAP output at ${colmap_dir}/sparse/0/images.txt" >&2
  exit 1
fi
if [[ ! -f "${pcd_file}" ]]; then
  echo "ERROR: FAST-LIVO2 PCD not found under ${livo_log}/pcd/" >&2
  echo "Ensure FAST-LIVO2 exited cleanly with Ctrl+C so savePCD() completed." >&2
  exit 1
fi

out_dir="${root}/maps/semantic/${scene_name}"
mkdir -p "${out_dir}"

echo "[build_semantic] Mode         : ${pipeline_stage}"
echo "[build_semantic] Input COLMAP : ${colmap_dir} (present=${has_colmap})"
echo "[build_semantic] Input PCD    : ${pcd_file}"
echo "[build_semantic] Output Dir   : ${out_dir}"

# Preserve FAST-LIVO2 full-density raw RGB PCD + downsampled PCD for the Web Visualizer.
if [[ -f "${livo_log}/pcd/all_raw_points.pcd" ]]; then
  cp -f "${livo_log}/pcd/all_raw_points.pcd" "${out_dir}/raw_rgb.pcd"
fi
cp -f "${pcd_file}" "${out_dir}/background.pcd"

colmap_args=()
if [[ "${has_colmap}" -eq 1 ]]; then
  echo "[build_semantic] 1/2 Generating Phase-0 LiDAR-to-camera projection verification images..."
  "${py}" -m go2_semantic_map.offline.verify_projection \
    --colmap-dir "${colmap_dir}" \
    --pcd "${pcd_file}" \
    --out-dir "${out_dir}/proj_verify" \
    --max-frames 15
  colmap_args=(--colmap-dir "${colmap_dir}")
else
  echo "[build_semantic] 1/2 No COLMAP camera keyframes found; running pure 360° 3D point cloud mode."
fi

echo "[build_semantic] 2/2 Running offline 3D semantic mapping pipeline (${pipeline_stage})..."
"${py}" -m go2_semantic_map.offline.run_offline_pipeline "${pipeline_stage}" \
  "${colmap_args[@]}" \
  --pcd "${pcd_file}" \
  --out-dir "${out_dir}" \
  "$@"

echo ""
lan_ip="$(hostname -I 2>/dev/null | awk '{print $1}')"
echo "[build_semantic] Done! Output saved to: ${out_dir}"
echo "[build_semantic] Open the Web UI (http://${lan_ip:-127.0.0.1}:8080) and click '刷新' to view '${scene_name}'."

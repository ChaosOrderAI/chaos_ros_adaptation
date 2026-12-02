"""Phase 0 calibration & projection verification tool.

Projects local LiDAR points onto undistorted camera images colored by depth so you can
visually verify intrinsics, Rcl/Pcl extrinsics, and camera-LiDAR time alignment.

Usage:
  # From COLMAP + PCD export:
  python -m go2_semantic_map.offline.verify_projection \
      --colmap-dir ~/.ros/fast_livo2/Log/Colmap \
      --pcd ~/.ros/fast_livo2/Log/pcd/all_downsampled_points.pcd \
      --out-dir /tmp/proj_verify

  # From ROS 2 bag:
  python -m go2_semantic_map.offline.verify_projection \
      --bag bags/livo_corridor_01 --out-dir /tmp/proj_verify
"""

from __future__ import annotations

import argparse
from pathlib import Path

import cv2
import numpy as np

from ..core.calibration import CameraCalibration, RigidTransform, load_calibration
from ..core.projector import build_zbuffer_visibility
from .bag_adapter import iter_bag_keyframes
from .colmap_adapter import iter_colmap_keyframes


def render_projection_overlay(
    image_bgr: np.ndarray,
    pts_world: np.ndarray,
    T_cam_world: RigidTransform,
    calib: CameraCalibration,
    min_depth: float = 0.5,
    max_depth: float = 10.0,
    point_radius: int = 2,
    use_zbuffer: bool = True,
) -> tuple[np.ndarray, dict[str, float]]:
    """Overlay depth-colored LiDAR points onto an undistorted BGR image."""
    overlay = image_bgr.copy()
    u, v, z, valid_idx = calib.project_points(pts_world, T_cam_world, min_depth=min_depth, max_depth=max_depth)

    if valid_idx.size == 0:
        stats = {"total_pts": float(pts_world.shape[0]), "in_fov": 0.0, "visible": 0.0}
        return overlay, stats

    if use_zbuffer:
        vis = build_zbuffer_visibility(u, v, z, calib.width, calib.height, cell_px=4, margin_m=0.15)
        u_draw, v_draw, z_draw = u[vis], v[vis], z[vis]
    else:
        u_draw, v_draw, z_draw = u, v, z

    # Sort far-to-near so nearer points paint on top.
    order = np.argsort(-z_draw)
    u_draw = np.rint(u_draw[order]).astype(np.int32)
    v_draw = np.rint(v_draw[order]).astype(np.int32)
    z_draw = z_draw[order]

    z_norm = np.clip((z_draw - min_depth) / max(max_depth - min_depth, 1e-3), 0.0, 1.0)
    gray_vals = (z_norm * 255.0).astype(np.uint8).reshape(-1, 1)
    colors = cv2.applyColorMap(gray_vals, cv2.COLORMAP_TURBO).reshape(-1, 3)

    for px, py, col in zip(u_draw, v_draw, colors):
        cv2.circle(overlay, (int(px), int(py)), point_radius, (int(col[0]), int(col[1]), int(col[2])), -1)

    hud = (
        f"pts={pts_world.shape[0]} in_fov={valid_idx.size} vis={z_draw.size} "
        f"depth=[{float(z_draw.min()):.2f}, med={float(np.median(z_draw)):.2f}, {float(z_draw.max()):.2f}]m"
    )
    cv2.rectangle(overlay, (8, 8), (min(overlay.shape[1] - 8, 760), 40), (0, 0, 0), -1)
    cv2.putText(overlay, hud, (16, 30), cv2.FONT_HERSHEY_SIMPLEX, 0.62, (255, 255, 255), 1, cv2.LINE_AA)

    stats = {
        "total_pts": float(pts_world.shape[0]),
        "in_fov": float(valid_idx.size),
        "visible": float(z_draw.size),
        "depth_min": float(z_draw.min()),
        "depth_median": float(np.median(z_draw)),
        "depth_max": float(z_draw.max()),
    }
    return overlay, stats


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(description="Verify FAST-LIVO2 LiDAR-to-camera projection alignment.")
    parser.add_argument("--livo-config", default="src/fast_livo2/config/go2_mid360.yaml")
    parser.add_argument("--camera-config", default="src/fast_livo2/config/camera_go2_front.yaml")
    parser.add_argument("--colmap-dir", default=None, help="Path to FAST-LIVO2 Log/Colmap directory.")
    parser.add_argument("--pcd", default=None, help="Path to global PCD (used with --colmap-dir).")
    parser.add_argument("--bag", default=None, help="Path to ROS 2 bag directory.")
    parser.add_argument("--out-dir", required=True, help="Output directory for overlay PNGs.")
    parser.add_argument("--max-frames", type=int, default=15)
    parser.add_argument("--min-depth", type=float, default=0.5)
    parser.add_argument("--max-depth", type=float, default=10.0)
    args = parser.parse_args(argv)

    calib = load_calibration(args.livo_config, args.camera_config)
    out = Path(args.out_dir)
    out.mkdir(parents=True, exist_ok=True)

    if args.bag:
        kfs = iter_bag_keyframes(args.bag, calib, max_keyframes=args.max_frames)
    elif args.colmap_dir and args.pcd:
        kfs = iter_colmap_keyframes(args.colmap_dir, args.pcd, calib, max_keyframes=args.max_frames)
    else:
        parser.error("Provide either --bag OR both --colmap-dir and --pcd.")
        return 2

    count = 0
    for kf in kfs:
        overlay, stats = render_projection_overlay(
            kf.image_bgr_undistorted,
            kf.local_pts_odom,
            kf.T_cam_odom,
            calib,
            min_depth=args.min_depth,
            max_depth=args.max_depth,
        )
        out_path = out / f"proj_{kf.index:04d}.png"
        cv2.imwrite(str(out_path), overlay)
        print(
            f"[verify_projection] {out_path.name}: in_fov={int(stats['in_fov'])} "
            f"vis={int(stats['visible'])} med_z={stats.get('depth_median', 0.0):.2f}m"
        )
        count += 1

    print(f"[verify_projection] Wrote {count} overlay image(s) to {out}")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())

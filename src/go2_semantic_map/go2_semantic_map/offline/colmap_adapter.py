"""Offline adapter for FAST-LIVO2 COLMAP + PCD export (Log/Colmap + Log/pcd)."""

from __future__ import annotations

from dataclasses import dataclass
from pathlib import Path
from typing import Iterator

import cv2
import numpy as np

from ..core.calibration import CameraCalibration, RigidTransform
from ..core.scene_graph import read_pcd_xyz


@dataclass
class OfflineKeyframe:
    index: int
    stamp_ns: int
    image_name: str
    image_bgr_undistorted: np.ndarray
    T_odom_imu: RigidTransform
    T_cam_odom: RigidTransform
    T_map_odom: RigidTransform
    local_pts_odom: np.ndarray          # (N, 3) float64


def parse_colmap_images_txt(path: str | Path) -> list[tuple[int, str, RigidTransform]]:
    """Parse COLMAP sparse/0/images.txt produced by FAST-LIVO2 VIOManager::dumpDataForColmap().

    Returns list of (image_id, image_name, T_cam_world).
    """
    entries: list[tuple[int, str, RigidTransform]] = []
    with Path(path).open("r", encoding="utf-8") as f:
        lines = [ln.strip() for ln in f if ln.strip() and not ln.strip().startswith("#")]

    # COLMAP images.txt has 2 lines per image: pose header + 2D points line.
    for i in range(0, len(lines), 2):
        parts = lines[i].split()
        if len(parts) < 10:
            continue
        img_id = int(parts[0])
        qw, qx, qy, qz = (float(parts[1]), float(parts[2]), float(parts[3]), float(parts[4]))
        tx, ty, tz = (float(parts[5]), float(parts[6]), float(parts[7]))
        name = " ".join(parts[9:])
        T_cam_world = RigidTransform.from_quat_wxyz(qw, qx, qy, qz, np.array([tx, ty, tz], dtype=np.float64))
        entries.append((img_id, name, T_cam_world))
    return entries


def iter_colmap_keyframes(
    colmap_dir: str | Path,
    pcd_path: str | Path,
    calib: CameraCalibration,
    min_translation_m: float = 0.30,
    min_rotation_deg: float = 15.0,
    local_radius_m: float = 12.0,
    max_keyframes: int | None = None,
) -> Iterator[OfflineKeyframe]:
    """Yield motion-gated keyframes from a FAST-LIVO2 COLMAP + PCD export.

    Note: FAST-LIVO2's dumpDataForColmap() writes undistorted PNGs and T_f_w (cam <- odom).
    """
    cdir = Path(colmap_dir)
    images_txt = cdir / "sparse" / "0" / "images.txt"
    images_dir = cdir / "images"
    if not images_txt.exists():
        raise FileNotFoundError(f"COLMAP images.txt not found: {images_txt}")

    global_pts = read_pcd_xyz(pcd_path)
    entries = parse_colmap_images_txt(images_txt)

    from ..core.gpu_accel import cuda_available

    global_pts_gpu = None
    if global_pts.shape[0] >= 4096 and cuda_available():
        import torch

        global_pts_gpu = torch.as_tensor(global_pts, dtype=torch.float32, device="cuda")

    last_T_odom_imu: RigidTransform | None = None
    yielded = 0
    r2 = float(local_radius_m * local_radius_m)
    for img_id, img_name, T_cam_odom in entries:
        T_odom_imu = calib.T_odom_imu_from_cam_odom(T_cam_odom)
        if last_T_odom_imu is not None:
            dt = float(np.linalg.norm(T_odom_imu.t - last_T_odom_imu.t))
            drot = T_odom_imu.rotation_angle_deg(last_T_odom_imu)
            if dt < min_translation_m and drot < min_rotation_deg:
                continue

        img_file = images_dir / img_name
        if not img_file.exists():
            continue
        img = cv2.imread(str(img_file), cv2.IMREAD_COLOR)
        if img is None:
            continue

        # Slice local sphere around camera origin in odom frame (GPU when available).
        cam_origin_odom = T_cam_odom.inverse().t
        if global_pts.shape[0] > 0:
            if global_pts_gpu is not None:
                import torch

                orig_t = torch.as_tensor(cam_origin_odom, dtype=torch.float32, device="cuda")
                diff_t = global_pts_gpu - orig_t[None, :]
                in_r = torch.sum(diff_t * diff_t, dim=-1) <= r2
                sel_idx = torch.nonzero(in_r, as_tuple=False).squeeze(-1).cpu().numpy()
                local_pts = global_pts[sel_idx]
            else:
                diff = global_pts - cam_origin_odom[None, :]
                dist2 = np.einsum("ij,ij->i", diff, diff)
                local_pts = global_pts[dist2 <= r2]
        else:
            local_pts = np.empty((0, 3), dtype=np.float64)

        last_T_odom_imu = T_odom_imu
        yield OfflineKeyframe(
            index=yielded,
            stamp_ns=int(img_id) * 100_000_000,
            image_name=img_name,
            image_bgr_undistorted=img,
            T_odom_imu=T_odom_imu,
            T_cam_odom=T_cam_odom,
            T_map_odom=RigidTransform.identity(),
            local_pts_odom=local_pts,
        )
        yielded += 1
        if max_keyframes is not None and yielded >= max_keyframes:
            break

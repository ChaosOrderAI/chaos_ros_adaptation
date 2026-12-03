"""Occlusion-aware 2D mask to 3D point cloud lifting (mask erosion + pixel-bin Z-buffer)."""

from __future__ import annotations

from dataclasses import dataclass
from typing import Sequence

import cv2
import numpy as np

from .calibration import CameraCalibration, RigidTransform
from .gpu_accel import cuda_available, gpu_extract_masked_points, gpu_zbuffer_visibility
from ..perception.base import Detection2D


@dataclass
class ProjectionConfig:
    min_depth_m: float = 0.50
    max_depth_m: float = 10.0
    mask_erode_px: int = 3
    zbuffer_cell_px: int = 4
    zbuffer_margin_m: float = 0.15


@dataclass
class MaskedPoints3D:
    detection: Detection2D
    points_world: np.ndarray     # (K, 3) float64
    depths: np.ndarray           # (K,) float32
    center_depth: float          # foreground reference depth near mask center


def build_zbuffer_visibility(
    u: np.ndarray,
    v: np.ndarray,
    z: np.ndarray,
    width: int,
    height: int,
    cell_px: int = 4,
    margin_m: float = 0.15,
) -> np.ndarray:
    """Return boolean mask of points visible in a coarse pixel-grid Z-buffer.

    Points whose depth exceeds the nearest depth in their pixel cell by more than
    `margin_m` are treated as occluded background bleed-through and rejected.
    """
    n = z.shape[0]
    if n == 0:
        return np.empty(0, dtype=bool)
    if n >= 4096 and cuda_available():
        import torch

        u_t = torch.as_tensor(np.asarray(u, dtype=np.float32), device="cuda")
        v_t = torch.as_tensor(np.asarray(v, dtype=np.float32), device="cuda")
        z_t = torch.as_tensor(np.asarray(z, dtype=np.float32), device="cuda")
        return gpu_zbuffer_visibility(
            u_t, v_t, z_t, width=width, height=height, cell_px=cell_px, margin_m=margin_m
        ).cpu().numpy()
    cell_px = max(1, int(cell_px))
    grid_w = (width + cell_px - 1) // cell_px
    grid_h = (height + cell_px - 1) // cell_px

    cx = np.clip((u.astype(np.int32)) // cell_px, 0, grid_w - 1)
    cy = np.clip((v.astype(np.int32)) // cell_px, 0, grid_h - 1)
    cell_id = cy * grid_w + cx

    min_z = np.full(grid_w * grid_h, np.inf, dtype=np.float32)
    np.minimum.at(min_z, cell_id, z)
    return z <= (min_z[cell_id] + float(margin_m))


def erode_mask(mask: np.ndarray, erode_px: int) -> np.ndarray:
    """Morphologically erode a binary mask to suppress edge LiDAR-to-background leakage."""
    mask_bool = np.asarray(mask, dtype=bool)
    if erode_px <= 0 or not np.any(mask_bool):
        return mask_bool
    ksize = 2 * int(erode_px) + 1
    kernel = cv2.getStructuringElement(cv2.MORPH_ELLIPSE, (ksize, ksize))
    eroded = cv2.erode(mask_bool.astype(np.uint8), kernel) > 0
    # Fallback if mask is too thin and completely vanishes under erosion.
    return eroded if np.any(eroded) else mask_bool


def extract_masked_points(
    pts_world: np.ndarray,
    T_cam_world: RigidTransform,
    calib: CameraCalibration,
    detections: Sequence[Detection2D],
    cfg: ProjectionConfig | None = None,
) -> list[MaskedPoints3D]:
    """Project local 3D point cloud once, apply Z-buffer, and slice visible points per 2D mask."""
    if cfg is None:
        cfg = ProjectionConfig()
    if not detections or pts_world.size == 0:
        return []
    if pts_world.shape[0] >= 512 and cuda_available():
        return gpu_extract_masked_points(pts_world, T_cam_world, calib, detections, cfg)

    pts_world = np.asarray(pts_world, dtype=np.float64)
    u, v, z, valid_idx = calib.project_points(
        pts_world,
        T_cam_world,
        min_depth=cfg.min_depth_m,
        max_depth=cfg.max_depth_m,
    )
    if valid_idx.size == 0:
        return []

    vis = build_zbuffer_visibility(
        u, v, z, calib.width, calib.height, cell_px=cfg.zbuffer_cell_px, margin_m=cfg.zbuffer_margin_m
    )
    u_vis = np.clip(np.rint(u[vis]).astype(np.int32), 0, calib.width - 1)
    v_vis = np.clip(np.rint(v[vis]).astype(np.int32), 0, calib.height - 1)
    z_vis = z[vis]
    pts_vis = pts_world[valid_idx[vis]]

    results: list[MaskedPoints3D] = []
    for det in detections:
        mask = det.mask
        if mask.shape[0] != calib.height or mask.shape[1] != calib.width:
            mask = cv2.resize(
                mask.astype(np.uint8), (calib.width, calib.height), interpolation=cv2.INTER_NEAREST
            ) > 0
        eroded = erode_mask(mask, cfg.mask_erode_px)

        in_mask = eroded[v_vis, u_vis]
        if not np.any(in_mask):
            continue

        obj_pts = pts_vis[in_mask]
        obj_z = z_vis[in_mask]
        # Reference foreground depth: 35th percentile biases away from residual background points.
        center_depth = float(np.percentile(obj_z, 35.0))
        results.append(
            MaskedPoints3D(
                detection=det,
                points_world=obj_pts,
                depths=obj_z,
                center_depth=center_depth,
            )
        )
    return results

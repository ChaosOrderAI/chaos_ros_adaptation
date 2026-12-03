"""3D voxel downsampling, pure-SciPy DBSCAN clustering, and AABB / Yaw-OBB fitting."""

from __future__ import annotations

from collections import deque
from dataclasses import dataclass

import numpy as np
from scipy.spatial import ConvexHull, cKDTree


@dataclass
class ClusteringConfig:
    voxel_size_m: float = 0.04
    dbscan_eps_m: float = 0.12
    dbscan_min_samples: int = 8
    min_points: int = 15
    max_points_per_instance: int = 2000


@dataclass
class AABB:
    min_pt: np.ndarray  # (3,) float64
    max_pt: np.ndarray  # (3,) float64

    @property
    def extent(self) -> np.ndarray:
        return np.maximum(self.max_pt - self.min_pt, 0.0)

    @property
    def center(self) -> np.ndarray:
        return 0.5 * (self.min_pt + self.max_pt)

    @property
    def volume(self) -> float:
        e = self.extent
        return float(e[0] * e[1] * e[2])

    def inflated(self, margin: float) -> AABB:
        return AABB(min_pt=self.min_pt - margin, max_pt=self.max_pt + margin)

    def iou_3d(self, other: AABB) -> float:
        inter_min = np.maximum(self.min_pt, other.min_pt)
        inter_max = np.minimum(self.max_pt, other.max_pt)
        inter_ext = np.maximum(inter_max - inter_min, 0.0)
        inter_vol = float(inter_ext[0] * inter_ext[1] * inter_ext[2])
        if inter_vol <= 0.0:
            return 0.0
        union = self.volume + other.volume - inter_vol
        return inter_vol / union if union > 1e-9 else 0.0

    def surface_distance(self, other: AABB) -> float:
        delta = np.maximum(0.0, np.maximum(self.min_pt - other.max_pt, other.min_pt - self.max_pt))
        return float(np.linalg.norm(delta))

    def to_dict(self) -> dict:
        return {
            "min": [round(float(x), 4) for x in self.min_pt],
            "max": [round(float(x), 4) for x in self.max_pt],
        }

    @classmethod
    def from_dict(cls, d: dict) -> AABB:
        return cls(
            min_pt=np.asarray(d["min"], dtype=np.float64),
            max_pt=np.asarray(d["max"], dtype=np.float64),
        )


@dataclass
class YawOBB:
    """Horizontal (Z-axis aligned) minimum-area oriented bounding box."""

    center: np.ndarray  # (3,) float64
    extent: np.ndarray  # (3,) float64 [length_x, width_y, height_z]
    yaw_rad: float

    def to_dict(self) -> dict:
        return {
            "center": [round(float(x), 4) for x in self.center],
            "extent": [round(float(x), 4) for x in self.extent],
            "yaw_rad": round(float(self.yaw_rad), 4),
        }

    @classmethod
    def from_dict(cls, d: dict) -> YawOBB:
        return cls(
            center=np.asarray(d["center"], dtype=np.float64),
            extent=np.asarray(d["extent"], dtype=np.float64),
            yaw_rad=float(d["yaw_rad"]),
        )


@dataclass
class Instance3D:
    points: np.ndarray      # (N, 3) float64
    centroid: np.ndarray    # (3,) float64
    aabb: AABB
    yaw_obb: YawOBB


def voxel_downsample(
    pts: np.ndarray,
    voxel_size: float,
    aux: np.ndarray | None = None,
    max_points: int | None = None,
) -> np.ndarray | tuple[np.ndarray, np.ndarray]:
    """Fast pure-NumPy voxel centroid downsampling."""
    pts = np.asarray(pts, dtype=np.float64)
    if pts.shape[0] == 0:
        return (pts, np.empty(0)) if aux is not None else pts

    if voxel_size > 0.0:
        keys = np.floor(pts / float(voxel_size)).astype(np.int64)
        _, inv, counts = np.unique(keys, axis=0, return_inverse=True, return_counts=True)
        n_vox = counts.shape[0]
        down = np.zeros((n_vox, 3), dtype=np.float64)
        np.add.at(down, inv, pts)
        down /= counts[:, None]

        if aux is not None:
            aux_arr = np.asarray(aux, dtype=np.float64)
            down_aux = np.zeros(n_vox, dtype=np.float64)
            np.add.at(down_aux, inv, aux_arr)
            down_aux /= counts
        else:
            down_aux = None
    else:
        down = pts.copy()
        down_aux = np.asarray(aux, dtype=np.float64).copy() if aux is not None else None

    if max_points is not None and down.shape[0] > max_points:
        step = max(1, down.shape[0] // max_points)
        idx = np.linspace(0, down.shape[0] - 1, max_points, dtype=np.int64)
        down = down[idx]
        if down_aux is not None:
            down_aux = down_aux[idx]

    if aux is not None:
        return down, down_aux
    return down


def dbscan_3d(
    pts: np.ndarray,
    eps: float,
    min_samples: int,
    use_gpu: bool | None = None,
) -> np.ndarray:
    """GPU Triton (for >= 256 pts) or SciPy KDTree DBSCAN returning cluster labels (-1 for noise)."""
    n = pts.shape[0]
    labels = np.full(n, -1, dtype=np.int32)
    if n < min_samples:
        return labels

    from .gpu_accel import gpu_feature_aware_dbscan, triton_cuda_available

    run_gpu = triton_cuda_available() if use_gpu is None else (bool(use_gpu) and triton_cuda_available())
    if run_gpu and (n >= 256 or use_gpu is True):
        return gpu_feature_aware_dbscan(pts, None, eps=float(eps), min_samples=int(min_samples), feat_sim_thresh=0.0)

    tree = cKDTree(pts)
    neighbors = tree.query_ball_point(pts, r=float(eps))
    visited = np.zeros(n, dtype=bool)
    cluster_id = 0

    for i in range(n):
        if visited[i]:
            continue
        visited[i] = True
        nbrs = neighbors[i]
        if len(nbrs) < min_samples:
            continue

        labels[i] = cluster_id
        queue = deque(nbrs)
        while queue:
            j = queue.popleft()
            if not visited[j]:
                visited[j] = True
                j_nbrs = neighbors[j]
                if len(j_nbrs) >= min_samples:
                    queue.extend(j_nbrs)
            if labels[j] == -1:
                labels[j] = cluster_id
        cluster_id += 1

    return labels


def fit_aabb(pts: np.ndarray) -> AABB:
    return AABB(min_pt=np.min(pts, axis=0), max_pt=np.max(pts, axis=0))


def fit_yaw_obb(pts: np.ndarray) -> YawOBB:
    """Fit Z-aligned minimum-area oriented bounding box via 2D convex hull rotating calipers."""
    aabb = fit_aabb(pts)
    z_min, z_max = float(aabb.min_pt[2]), float(aabb.max_pt[2])
    z_center = 0.5 * (z_min + z_max)
    z_extent = max(z_max - z_min, 1e-3)

    xy = pts[:, :2]
    if xy.shape[0] < 3:
        return YawOBB(center=aabb.center, extent=np.maximum(aabb.extent, 1e-3), yaw_rad=0.0)

    try:
        hull = ConvexHull(xy)
    except Exception:
        return YawOBB(center=aabb.center, extent=np.maximum(aabb.extent, 1e-3), yaw_rad=0.0)

    hull_pts = xy[hull.vertices]
    edges = np.roll(hull_pts, -1, axis=0) - hull_pts
    angles = np.arctan2(edges[:, 1], edges[:, 0])

    best_area = np.inf
    best_obb: YawOBB | None = None
    for yaw in angles:
        c, s = float(np.cos(yaw)), float(np.sin(yaw))
        R = np.array([[c, s], [-s, c]], dtype=np.float64)
        rot = hull_pts @ R.T
        min_xy = rot.min(axis=0)
        max_xy = rot.max(axis=0)
        ext_xy = np.maximum(max_xy - min_xy, 1e-3)
        area = float(ext_xy[0] * ext_xy[1])
        if area < best_area:
            best_area = area
            center_rot = 0.5 * (min_xy + max_xy)
            center_xy = center_rot @ R  # R^T transposed = R
            best_obb = YawOBB(
                center=np.array([center_xy[0], center_xy[1], z_center], dtype=np.float64),
                extent=np.array([ext_xy[0], ext_xy[1], z_extent], dtype=np.float64),
                yaw_rad=float(yaw),
            )

    if best_obb is None:
        return YawOBB(center=aabb.center, extent=np.maximum(aabb.extent, 1e-3), yaw_rad=0.0)
    return best_obb


def extract_instance_3d(
    pts_world: np.ndarray,
    depths: np.ndarray,
    center_depth: float,
    cfg: ClusteringConfig | None = None,
) -> Instance3D | None:
    """Voxel-filter + DBSCAN cluster masked 3D points and pick the foreground principal cluster."""
    if cfg is None:
        cfg = ClusteringConfig()
    if pts_world.shape[0] < cfg.min_points:
        return None

    pts_down, depths_down = voxel_downsample(
        pts_world,
        voxel_size=cfg.voxel_size_m,
        aux=depths,
        max_points=cfg.max_points_per_instance,
    )
    if pts_down.shape[0] < cfg.min_points:
        return None

    labels = dbscan_3d(pts_down, eps=cfg.dbscan_eps_m, min_samples=cfg.dbscan_min_samples)
    unique_labels = [int(lbl) for lbl in np.unique(labels) if lbl >= 0]
    if not unique_labels:
        return None

    # Pick cluster balancing size and proximity to foreground reference depth.
    best_cluster_pts: np.ndarray | None = None
    best_score = -np.inf
    for cid in unique_labels:
        mask = labels == cid
        count = int(np.sum(mask))
        if count < cfg.min_points:
            continue
        med_depth = float(np.median(depths_down[mask]))
        depth_penalty = abs(med_depth - center_depth)
        score = float(count) / (1.0 + 2.0 * depth_penalty)
        if score > best_score:
            best_score = score
            best_cluster_pts = pts_down[mask]

    if best_cluster_pts is None:
        return None

    return Instance3D(
        points=best_cluster_pts,
        centroid=np.mean(best_cluster_pts, axis=0),
        aabb=fit_aabb(best_cluster_pts),
        yaw_obb=fit_yaw_obb(best_cluster_pts),
    )

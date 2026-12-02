"""Camera intrinsics, LiDAR-IMU-Camera extrinsics, undistortion, and 3D->2D projection.

Single source of truth:
  - src/fast_livo2/config/go2_mid360.yaml  (extrinsic_R/T, Rcl/Pcl)
  - src/fast_livo2/config/camera_go2_front.yaml (cam_width/height, fx/fy/cx/cy, d0..d4)
"""

from __future__ import annotations

from dataclasses import dataclass
from pathlib import Path
from typing import Any

import cv2
import numpy as np
from scipy.spatial.transform import Rotation
import yaml


@dataclass(frozen=True)
class RigidTransform:
    """SE(3) rigid transform: p_dst = R @ p_src + t."""

    R: np.ndarray  # (3, 3) float64
    t: np.ndarray  # (3,) float64

    @classmethod
    def identity(cls) -> RigidTransform:
        return cls(R=np.eye(3, dtype=np.float64), t=np.zeros(3, dtype=np.float64))

    @classmethod
    def from_matrix(cls, mat: np.ndarray) -> RigidTransform:
        mat = np.asarray(mat, dtype=np.float64)
        if mat.shape != (4, 4):
            raise ValueError(f"Expected 4x4 matrix, got {mat.shape}")
        return cls(R=mat[:3, :3].copy(), t=mat[:3, 3].copy())

    @classmethod
    def from_quat_wxyz(cls, qw: float, qx: float, qy: float, qz: float, t: np.ndarray) -> RigidTransform:
        # scipy Rotation expects scalar-last [qx, qy, qz, qw]
        R = Rotation.from_quat([qx, qy, qz, qw]).as_matrix()
        return cls(R=R.astype(np.float64), t=np.asarray(t, dtype=np.float64).reshape(3))

    def as_matrix(self) -> np.ndarray:
        M = np.eye(4, dtype=np.float64)
        M[:3, :3] = self.R
        M[:3, 3] = self.t
        return M

    def inverse(self) -> RigidTransform:
        R_inv = self.R.T
        t_inv = -(R_inv @ self.t)
        return RigidTransform(R=R_inv, t=t_inv)

    def compose(self, other: RigidTransform) -> RigidTransform:
        return RigidTransform(R=self.R @ other.R, t=self.R @ other.t + self.t)

    def __matmul__(self, other: RigidTransform) -> RigidTransform:
        return self.compose(other)

    def transform_points(self, pts: np.ndarray) -> np.ndarray:
        """Transform Nx3 points."""
        pts = np.asarray(pts, dtype=np.float64)
        if pts.size == 0:
            return pts.reshape(0, 3)
        return (pts @ self.R.T) + self.t

    def rotation_angle_deg(self, other: RigidTransform) -> float:
        rel_R = self.R.T @ other.R
        trace = float(np.clip((np.trace(rel_R) - 1.0) * 0.5, -1.0, 1.0))
        return float(np.degrees(np.arccos(trace)))

    def yaw_rad(self) -> float:
        return float(np.arctan2(self.R[1, 0], self.R[0, 0]))

    @staticmethod
    def interpolate(t0: RigidTransform, t1: RigidTransform, alpha: float) -> RigidTransform:
        """Linear translation + SLERP rotation interpolation for alpha in [0, 1]."""
        alpha = float(np.clip(alpha, 0.0, 1.0))
        t = (1.0 - alpha) * t0.t + alpha * t1.t
        r_rel = Rotation.from_matrix(t0.R.T @ t1.R)
        rotvec = r_rel.as_rotvec() * alpha
        R = t0.R @ Rotation.from_rotvec(rotvec).as_matrix()
        return RigidTransform(R=R, t=t)


@dataclass
class CameraCalibration:
    """Calibrated pinhole camera + LiDAR/IMU extrinsics."""

    width: int
    height: int
    K: np.ndarray               # (3, 3) float64
    D: np.ndarray               # (5,) float64 [k1, k2, p1, p2, k3]
    T_imu_lidar: RigidTransform
    T_cam_lidar: RigidTransform
    T_cam_imu: RigidTransform
    _map1: np.ndarray | None = None
    _map2: np.ndarray | None = None

    @property
    def fx(self) -> float:
        return float(self.K[0, 0])

    @property
    def fy(self) -> float:
        return float(self.K[1, 1])

    @property
    def cx(self) -> float:
        return float(self.K[0, 2])

    @property
    def cy(self) -> float:
        return float(self.K[1, 2])

    def _ensure_undistort_maps(self) -> None:
        if self._map1 is None or self._map2 is None:
            self._map1, self._map2 = cv2.initUndistortRectifyMap(
                self.K,
                self.D,
                None,
                self.K,
                (self.width, self.height),
                cv2.CV_32FC1,
            )

    def undistort_image(self, img: np.ndarray) -> np.ndarray:
        """Undistort BGR/RGB/Gray image while preserving K (matches FAST-LIVO2)."""
        if img.shape[1] != self.width or img.shape[0] != self.height:
            img = cv2.resize(img, (self.width, self.height), interpolation=cv2.INTER_LINEAR)
        if np.allclose(self.D, 0.0):
            return img.copy()
        self._ensure_undistort_maps()
        return cv2.remap(img, self._map1, self._map2, interpolation=cv2.INTER_LINEAR)

    def T_cam_odom(self, T_odom_imu: RigidTransform) -> RigidTransform:
        """Compute world(odom) -> camera_optical transform from /aft_mapped_to_init."""
        return self.T_cam_imu @ T_odom_imu.inverse()

    def T_odom_imu_from_cam_odom(self, T_cam_odom: RigidTransform) -> RigidTransform:
        """Recover odom -> base_link(imu) from COLMAP T_f_w (cam <- odom)."""
        return T_cam_odom.inverse() @ self.T_cam_imu

    def project_points(
        self,
        pts_world: np.ndarray,
        T_cam_world: RigidTransform,
        min_depth: float = 0.1,
        max_depth: float = 100.0,
    ) -> tuple[np.ndarray, np.ndarray, np.ndarray, np.ndarray]:
        """Project Nx3 world points into undistorted image pixels.

        Returns:
            u: (M,) float32 pixel x for valid points
            v: (M,) float32 pixel y for valid points
            z: (M,) float32 camera-frame depth for valid points
            valid_idx: (M,) int64 indices into pts_world
        """
        pts = np.asarray(pts_world, dtype=np.float64)
        if pts.size == 0:
            empty_f = np.empty(0, dtype=np.float32)
            return empty_f, empty_f, empty_f, np.empty(0, dtype=np.int64)

        if pts.shape[0] >= 4096:
            from .gpu_accel import cuda_available, gpu_project_points

            if cuda_available():
                u_t, v_t, z_t, idx_t = gpu_project_points(
                    pts, T_cam_world, self, min_depth=min_depth, max_depth=max_depth
                )
                return (
                    u_t.cpu().numpy(),
                    v_t.cpu().numpy(),
                    z_t.cpu().numpy(),
                    idx_t.cpu().numpy(),
                )

        pts_cam = T_cam_world.transform_points(pts)
        z_all = pts_cam[:, 2]
        depth_mask = (z_all >= min_depth) & (z_all <= max_depth)
        idx_d = np.flatnonzero(depth_mask)
        if idx_d.size == 0:
            empty_f = np.empty(0, dtype=np.float32)
            return empty_f, empty_f, empty_f, np.empty(0, dtype=np.int64)

        pc = pts_cam[idx_d]
        inv_z = 1.0 / pc[:, 2]
        u_d = self.fx * (pc[:, 0] * inv_z) + self.cx
        v_d = self.fy * (pc[:, 1] * inv_z) + self.cy

        in_img = (u_d >= 0.0) & (u_d < self.width - 1e-3) & (v_d >= 0.0) & (v_d < self.height - 1e-3)
        valid_idx = idx_d[in_img]
        return (
            u_d[in_img].astype(np.float32),
            v_d[in_img].astype(np.float32),
            pc[in_img, 2].astype(np.float32),
            valid_idx,
        )


def _extract_ros_params(data: dict[str, Any]) -> dict[str, Any]:
    if "/**" in data and "ros__parameters" in data["/**"]:
        return data["/**"]["ros__parameters"]
    for val in data.values():
        if isinstance(val, dict) and "ros__parameters" in val:
            return val["ros__parameters"]
    return data


def load_calibration(livo_yaml: str | Path, camera_yaml: str | Path) -> CameraCalibration:
    """Load camera intrinsics and LiDAR-IMU-Camera extrinsics from FAST-LIVO2 YAMLs."""
    livo_path = Path(livo_yaml)
    cam_path = Path(camera_yaml)

    with livo_path.open("r", encoding="utf-8") as f:
        livo_params = _extract_ros_params(yaml.safe_load(f))
    with cam_path.open("r", encoding="utf-8") as f:
        cam_params = _extract_ros_params(yaml.safe_load(f))

    ext = livo_params["extrin_calib"]
    R_il = np.asarray(ext["extrinsic_R"], dtype=np.float64).reshape(3, 3)
    t_il = np.asarray(ext["extrinsic_T"], dtype=np.float64).reshape(3)
    R_cl = np.asarray(ext["Rcl"], dtype=np.float64).reshape(3, 3)
    p_cl = np.asarray(ext["Pcl"], dtype=np.float64).reshape(3)

    T_imu_lidar = RigidTransform(R=R_il, t=t_il)
    T_cam_lidar = RigidTransform(R=R_cl, t=p_cl)
    T_cam_imu = T_cam_lidar @ T_imu_lidar.inverse()

    scale = float(cam_params.get("scale", 1.0))
    width = int(round(float(cam_params["cam_width"]) * scale))
    height = int(round(float(cam_params["cam_height"]) * scale))
    fx = float(cam_params["cam_fx"]) * scale
    fy = float(cam_params["cam_fy"]) * scale
    cx = float(cam_params["cam_cx"]) * scale
    cy = float(cam_params["cam_cy"]) * scale

    K = np.array(
        [
            [fx, 0.0, cx],
            [0.0, fy, cy],
            [0.0, 0.0, 1.0],
        ],
        dtype=np.float64,
    )
    D = np.array(
        [
            float(cam_params.get("cam_d0", 0.0)),
            float(cam_params.get("cam_d1", 0.0)),
            float(cam_params.get("cam_d2", 0.0)),
            float(cam_params.get("cam_d3", 0.0)),
            float(cam_params.get("cam_d4", 0.0)),
        ],
        dtype=np.float64,
    )

    return CameraCalibration(
        width=width,
        height=height,
        K=K,
        D=D,
        T_imu_lidar=T_imu_lidar,
        T_cam_lidar=T_cam_lidar,
        T_cam_imu=T_cam_imu,
    )

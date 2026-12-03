"""Tests for occlusion-aware Z-buffer lifting, DBSCAN foreground extraction, and Yaw-OBB."""

import numpy as np

from go2_semantic_map.core.calibration import CameraCalibration, RigidTransform
from go2_semantic_map.core.clustering import ClusteringConfig, extract_instance_3d, fit_yaw_obb
from go2_semantic_map.core.projector import ProjectionConfig, extract_masked_points
from go2_semantic_map.perception.base import Detection2D


def _make_simple_calib(w: int = 640, h: int = 480) -> CameraCalibration:
    K = np.array([[500.0, 0.0, w / 2.0], [0.0, 500.0, h / 2.0], [0.0, 0.0, 1.0]], dtype=np.float64)
    # Camera optical frame coincides with IMU/world when robot is at identity:
    # camera Z = world +X (forward), camera X = world -Y (right), camera Y = world -Z (down)
    R_cam_imu = np.array([[0.0, -1.0, 0.0], [0.0, 0.0, -1.0], [1.0, 0.0, 0.0]], dtype=np.float64)
    T_ci = RigidTransform(R=R_cam_imu, t=np.zeros(3))
    return CameraCalibration(
        width=w,
        height=h,
        K=K,
        D=np.zeros(5),
        T_imu_lidar=RigidTransform.identity(),
        T_cam_lidar=T_ci,
        T_cam_imu=T_ci,
    )


def _sample_box_surface(center: np.ndarray, extent: np.ndarray, step: float = 0.04) -> np.ndarray:
    xs = np.arange(center[0] - extent[0] / 2, center[0] + extent[0] / 2 + 1e-6, step)
    ys = np.arange(center[1] - extent[1] / 2, center[1] + extent[1] / 2 + 1e-6, step)
    zs = np.arange(center[2] - extent[2] / 2, center[2] + extent[2] / 2 + 1e-6, step)
    pts = []
    # Front face (facing camera at x=0) + top face
    yy, zz = np.meshgrid(ys, zs)
    front = np.column_stack([np.full(yy.size, center[0] - extent[0] / 2), yy.ravel(), zz.ravel()])
    pts.append(front)
    xx, yy2 = np.meshgrid(xs, ys)
    top = np.column_stack([xx.ravel(), yy2.ravel(), np.full(xx.size, center[2] + extent[2] / 2)])
    pts.append(top)
    return np.concatenate(pts, axis=0)


def test_zbuffer_and_dbscan_reject_background_wall_bleed() -> None:
    calib = _make_simple_calib()
    T_cam_world = calib.T_cam_odom(RigidTransform.identity())

    # Foreground chair at x=3.0m, y=0.0m, z=0.0m
    chair_pts = _sample_box_surface(np.array([3.0, 0.0, 0.0]), np.array([0.5, 0.5, 0.8]), step=0.03)
    # Dense background wall at x=6.0m spanning behind the chair
    wy = np.arange(-2.5, 2.5, 0.05)
    wz = np.arange(-1.5, 1.5, 0.05)
    yy, zz = np.meshgrid(wy, wz)
    wall_pts = np.column_stack([np.full(yy.size, 6.0), yy.ravel(), zz.ravel()])
    world_pts = np.concatenate([chair_pts, wall_pts], axis=0)

    # Create a slightly oversized 2D mask around the chair (so wall points bleed near its edges!)
    u, v, _z, _idx = calib.project_points(chair_pts, T_cam_world)
    x1 = max(0, int(np.floor(u.min())) - 8)
    y1 = max(0, int(np.floor(v.min())) - 8)
    x2 = min(calib.width, int(np.ceil(u.max())) + 8)
    y2 = min(calib.height, int(np.ceil(v.max())) + 8)
    mask = np.zeros((calib.height, calib.width), dtype=bool)
    mask[y1:y2, x1:x2] = True

    det = Detection2D(
        label="chair",
        category_group="object",
        score=0.92,
        bbox_xyxy=np.array([x1, y1, x2, y2], dtype=np.float32),
        mask=mask,
    )

    masked = extract_masked_points(
        world_pts,
        T_cam_world,
        calib,
        [det],
        cfg=ProjectionConfig(min_depth_m=0.5, max_depth_m=10.0, mask_erode_px=3, zbuffer_cell_px=4, zbuffer_margin_m=0.15),
    )
    assert len(masked) == 1

    inst = extract_instance_3d(
        masked[0].points_world,
        masked[0].depths,
        masked[0].center_depth,
        cfg=ClusteringConfig(voxel_size_m=0.04, dbscan_eps_m=0.15, dbscan_min_samples=6, min_points=12),
    )
    assert inst is not None
    # Chair depth must stay near 3.0m, NOT bleed to the 6.0m wall!
    assert inst.aabb.max_pt[0] < 3.6, f"Background wall leaked into chair AABB: {inst.aabb}"
    assert abs(inst.centroid[0] - 3.0) < 0.35


def test_yaw_obb_rotated_box() -> None:
    rng = np.random.default_rng(42)
    # 1.2m x 0.4m x 0.6m box rotated by 35 degrees around Z
    raw = np.column_stack(
        [
            rng.uniform(-0.6, 0.6, 400),
            rng.uniform(-0.2, 0.2, 400),
            rng.uniform(0.0, 0.6, 400),
        ]
    )
    yaw = np.radians(35.0)
    R = np.array([[np.cos(yaw), -np.sin(yaw), 0.0], [np.sin(yaw), np.cos(yaw), 0.0], [0.0, 0.0, 1.0]])
    pts = raw @ R.T + np.array([2.0, -1.0, 0.0])

    obb = fit_yaw_obb(pts)
    ext_sorted = np.sort(obb.extent[:2])
    assert np.isclose(ext_sorted[0], 0.4, atol=0.08)
    assert np.isclose(ext_sorted[1], 1.2, atol=0.08)
    assert np.isclose(obb.extent[2], 0.6, atol=0.05)

"""Tests for FAST-LIVO2 calibration loading, SE(3) transforms, and 3D->2D projection."""

from pathlib import Path

import numpy as np

from go2_semantic_map.core.calibration import RigidTransform, load_calibration


REPO_ROOT = Path(__file__).resolve().parents[3]
LIVO_CFG = REPO_ROOT / "src" / "fast_livo2" / "config" / "go2_mid360.yaml"
CAM_CFG = REPO_ROOT / "src" / "fast_livo2" / "config" / "camera_go2_front.yaml"


def test_load_real_repo_calibration() -> None:
    calib = load_calibration(LIVO_CFG, CAM_CFG)
    assert calib.width == 1224
    assert calib.height == 1024
    assert np.isclose(calib.fx, 1831.53, atol=1e-2)
    assert np.isclose(calib.fy, 1831.15, atol=1e-2)
    assert np.isclose(np.linalg.det(calib.T_cam_lidar.R), 1.0, atol=1e-3)
    assert np.isclose(np.linalg.det(calib.T_cam_imu.R), 1.0, atol=1e-3)

    # Verify T_cam_imu @ T_imu_lidar == T_cam_lidar
    reconstructed = calib.T_cam_imu @ calib.T_imu_lidar
    assert np.allclose(reconstructed.R, calib.T_cam_lidar.R, atol=1e-6)
    assert np.allclose(reconstructed.t, calib.T_cam_lidar.t, atol=1e-6)


def test_cam_odom_round_trip_and_projection() -> None:
    calib = load_calibration(LIVO_CFG, CAM_CFG)

    # Arbitrary robot pose in odom
    yaw = np.radians(30.0)
    R_oi = np.array(
        [[np.cos(yaw), -np.sin(yaw), 0.0], [np.sin(yaw), np.cos(yaw), 0.0], [0.0, 0.0, 1.0]]
    )
    T_odom_imu = RigidTransform(R=R_oi, t=np.array([2.5, -1.0, 0.35]))
    T_cam_odom = calib.T_cam_odom(T_odom_imu)

    # Round-trip recovery from COLMAP T_f_w
    recovered = calib.T_odom_imu_from_cam_odom(T_cam_odom)
    assert np.allclose(recovered.R, T_odom_imu.R, atol=1e-6)
    assert np.allclose(recovered.t, T_odom_imu.t, atol=1e-6)

    # Place a point 4.0 m directly on the optical axis in camera frame -> must project to (cx, cy)
    p_cam = np.array([[0.0, 0.0, 4.0]])
    p_odom = T_cam_odom.inverse().transform_points(p_cam)
    u, v, z, idx = calib.project_points(p_odom, T_cam_odom, min_depth=0.5, max_depth=10.0)
    assert idx.tolist() == [0]
    assert np.isclose(u[0], calib.cx, atol=1e-3)
    assert np.isclose(v[0], calib.cy, atol=1e-3)
    assert np.isclose(z[0], 4.0, atol=1e-4)


def test_undistort_preserves_shape() -> None:
    calib = load_calibration(LIVO_CFG, CAM_CFG)
    dummy = np.zeros((calib.height, calib.width, 3), dtype=np.uint8)
    undist = calib.undistort_image(dummy)
    assert undist.shape == dummy.shape
    assert undist.dtype == np.uint8


def test_se3_interpolation() -> None:
    t0 = RigidTransform.identity()
    yaw = np.radians(90.0)
    t1 = RigidTransform(
        R=np.array([[np.cos(yaw), -np.sin(yaw), 0.0], [np.sin(yaw), np.cos(yaw), 0.0], [0.0, 0.0, 1.0]]),
        t=np.array([2.0, 0.0, 0.0]),
    )
    mid = RigidTransform.interpolate(t0, t1, 0.5)
    assert np.allclose(mid.t, np.array([1.0, 0.0, 0.0]), atol=1e-6)
    assert np.isclose(np.degrees(mid.yaw_rad()), 45.0, atol=1e-4)

"""End-to-end offline pipeline test on a synthetic FAST-LIVO2 COLMAP + PCD dataset."""

from pathlib import Path

import cv2
import numpy as np
from scipy.spatial.transform import Rotation

from go2_semantic_map.core.calibration import CameraCalibration, RigidTransform
from go2_semantic_map.core.query import SemanticQueryEngine
from go2_semantic_map.core.scene_graph import SemanticSceneGraph, write_pcd_xyzrgb
from go2_semantic_map.offline.colmap_adapter import iter_colmap_keyframes
from go2_semantic_map.offline.run_offline_pipeline import run_stage1, run_stage3
from go2_semantic_map.offline.verify_projection import render_projection_overlay
from go2_semantic_map.perception.base import Detection2D
from go2_semantic_map.perception.mock_backend import MockPerceptionBackend


def test_offline_colmap_e2e_and_projection_verify(tmp_path: Path) -> None:
    w, h = 640, 480
    K = np.array([[500.0, 0.0, w / 2.0], [0.0, 500.0, h / 2.0], [0.0, 0.0, 1.0]], dtype=np.float64)
    R_ci = np.array([[0.0, -1.0, 0.0], [0.0, 0.0, -1.0], [1.0, 0.0, 0.0]], dtype=np.float64)
    T_ci = RigidTransform(R=R_ci, t=np.zeros(3))
    calib = CameraCalibration(
        width=w,
        height=h,
        K=K,
        D=np.zeros(5),
        T_imu_lidar=RigidTransform.identity(),
        T_cam_lidar=T_ci,
        T_cam_imu=T_ci,
    )

    # Synthetic PCD with a cabinet at x=[3.2, 3.8], y=[-0.4, 0.4], z=[0.0, 1.2]
    rng = np.random.default_rng(7)
    cab_pts = rng.uniform([3.2, -0.4, 0.0], [3.8, 0.4, 1.2], size=(600, 3))
    pcd_path = tmp_path / "all_downsampled_points.pcd"
    write_pcd_xyzrgb(pcd_path, cab_pts, np.full((cab_pts.shape[0], 3), 200, dtype=np.uint8))

    # Write synthetic COLMAP directory matching FAST-LIVO2 dumpDataForColmap()
    colmap_dir = tmp_path / "Colmap"
    (colmap_dir / "images").mkdir(parents=True)
    (colmap_dir / "sparse" / "0").mkdir(parents=True)

    kf_poses = [
        RigidTransform(R=np.eye(3), t=np.array([0.0, 0.0, 0.6])),
        RigidTransform(R=np.eye(3), t=np.array([0.4, 0.1, 0.6])),
        RigidTransform(R=np.eye(3), t=np.array([0.8, -0.1, 0.6])),
    ]
    cam_poses: list[RigidTransform] = []
    lines = ["# Image list\n"]
    for idx, T_oi in enumerate(kf_poses, start=1):
        name = f"{idx:05d}.png"
        cv2.imwrite(str(colmap_dir / "images" / name), np.full((h, w, 3), 90, dtype=np.uint8))
        T_co = calib.T_cam_odom(T_oi)
        cam_poses.append(T_co)
        qx, qy, qz, qw = Rotation.from_matrix(T_co.R).as_quat()
        tx, ty, tz = T_co.t
        lines.append(f"{idx} {qw:.6f} {qx:.6f} {qy:.6f} {qz:.6f} {tx:.6f} {ty:.6f} {tz:.6f} 1 {name}\n")
        lines.append("0.0 0.0 -1\n")
    (colmap_dir / "sparse" / "0" / "images.txt").write_text("".join(lines), encoding="utf-8")

    # 1. Verify Phase 0 projection overlay
    kfs = list(iter_colmap_keyframes(colmap_dir, pcd_path, calib, min_translation_m=0.25))
    assert len(kfs) == 3
    overlay, stats = render_projection_overlay(kfs[0].image_bgr_undistorted, kfs[0].local_pts_odom, kfs[0].T_cam_odom, calib)
    assert overlay.shape == (h, w, 3)
    assert stats["in_fov"] > 200
    assert stats["visible"] > 50

    # 2. Verify Phase 1 Stage 1 + Stage 3 offline pipeline
    def synthetic_detector(_img: np.ndarray, call_idx: int) -> list[Detection2D]:
        u, v, _z, _valid = calib.project_points(cab_pts, cam_poses[call_idx])
        x1 = max(0, int(np.floor(u.min())) - 2)
        y1 = max(0, int(np.floor(v.min())) - 2)
        x2 = min(w, int(np.ceil(u.max())) + 2)
        y2 = min(h, int(np.ceil(v.max())) + 2)
        mask = np.zeros((h, w), dtype=bool)
        mask[y1:y2, x1:x2] = True
        return [
            Detection2D(
                label="cabinet",
                category_group="object",
                score=0.91,
                bbox_xyxy=np.array([x1, y1, x2, y2], dtype=np.float32),
                mask=mask,
            )
        ]

    work_dir = tmp_path / "work"
    out_dir = tmp_path / "map_out"
    cfg = {
        "keyframe": {"min_translation_m": 0.25, "min_rotation_deg": 15.0, "sliding_window_radius_m": 10.0},
        "projection": {"min_depth_m": 0.5, "max_depth_m": 10.0, "mask_erode_px": 1, "zbuffer_cell_px": 4, "zbuffer_margin_m": 0.25},
        "clustering": {"voxel_size_m": 0.04, "dbscan_eps_m": 0.18, "dbscan_min_samples": 5, "min_points": 12},
        "tracker": {"min_observations": 2},
    }

    run_stage1(
        calib=calib,
        cfg=cfg,
        work_dir=work_dir,
        backend=MockPerceptionBackend(synthetic_detector),
        colmap_dir=str(colmap_dir),
        pcd_path=str(pcd_path),
    )
    json_path = run_stage3(calib=calib, cfg=cfg, work_dir=work_dir, out_dir=out_dir)
    assert json_path.exists()

    sg = SemanticSceneGraph.load(out_dir)
    assert len(sg.objects) == 1
    assert sg.objects[0].label == "cabinet"
    assert sg.objects[0].observations == 3

    engine = SemanticQueryEngine(sg)
    res = engine.query("cabinet")
    assert len(res) == 1
    assert abs(res[0].centroid[0] - 3.5) < 0.25

"""GPU vs CPU parity & edge-case tests for Jetson Orin zero-cuSOLVER GPU kernels."""

from __future__ import annotations

from pathlib import Path

import cv2
import numpy as np
import pytest

from go2_semantic_map.core import gpu_accel as ga
from go2_semantic_map.core.calibration import CameraCalibration, RigidTransform
from go2_semantic_map.core.clustering import AABB, dbscan_3d, fit_yaw_obb
from go2_semantic_map.core.panoptic_map import (
    DensePanopticVoxelMap,
    PanopticMapConfig,
    _feature_aware_dbscan,
    attach_colmap_crops_to_objects,
)
from go2_semantic_map.core.projector import (
    ProjectionConfig,
    build_zbuffer_visibility,
    extract_masked_points,
)
from go2_semantic_map.core.scene_graph import SemanticObject
from go2_semantic_map.perception.base import Detection2D
from go2_semantic_map.perception.base_3d import (
    PointCloudSegResult,
    estimate_normals,
    prepare_hybrid_colors,
)


pytestmark = pytest.mark.skipif(
    not ga.triton_cuda_available(),
    reason="Requires CUDA + Triton runtime on Jetson/NVIDIA GPU",
)


def _make_calib(w: int = 640, h: int = 480) -> CameraCalibration:
    K = np.array([[520.0, 0.0, w / 2.0], [0.0, 520.0, h / 2.0], [0.0, 0.0, 1.0]], dtype=np.float64)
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


def test_gpu_hybrid_colors_and_normals_parity() -> None:
    gx, gy = np.meshgrid(np.linspace(-1.5, 1.5, 45), np.linspace(-1.5, 1.5, 45))
    pts = np.column_stack([gx.ravel(), gy.ravel(), 0.25 * gx.ravel() - 0.15 * gy.ravel()]).astype(np.float32)

    rgb = np.zeros((len(pts), 3), dtype=np.uint8)
    rgb[::4] = [210, 120, 60]

    c_cpu, t_cpu = prepare_hybrid_colors(pts, rgb, nn_radius_m=0.18, neutral_gray=148, use_gpu=False)
    c_gpu, t_gpu = prepare_hybrid_colors(pts, rgb, nn_radius_m=0.18, neutral_gray=148, use_gpu=True)
    assert np.array_equal(t_cpu, t_gpu)
    assert np.allclose(c_cpu, c_gpu, atol=1e-4)

    origins = np.array([[0.0, 0.0, 1.5]], dtype=np.float32)
    n_cpu = estimate_normals(pts, sensor_origins=origins, k=20, use_gpu=False)
    n_gpu = estimate_normals(pts, sensor_origins=origins, k=20, use_gpu=True)
    cos_sim = np.sum(n_cpu * n_gpu, axis=1)
    assert float(np.mean(cos_sim)) > 0.999
    assert float(np.min(cos_sim)) > 0.99

    # Degenerate collinear scan line + isolated outlier must produce finite unit normals
    line_pts = np.column_stack([np.linspace(0.0, 2.0, 60), np.zeros(60), np.zeros(60)]).astype(np.float32)
    outlier = np.array([[10.0, 10.0, 5.0]], dtype=np.float32)
    mixed = np.vstack([line_pts, outlier])
    n_deg = estimate_normals(mixed, sensor_origins=origins, k=10, use_gpu=True)
    assert np.all(np.isfinite(n_deg))
    assert np.allclose(np.linalg.norm(n_deg, axis=1), 1.0, atol=1e-4)


def test_gpu_smooth_and_feature_aware_dbscan_parity() -> None:
    rng = np.random.default_rng(123)
    # Two spatially overlapping clusters separated purely by feature cosine similarity, plus a 3rd distant cluster
    c1 = rng.normal([0.0, 0.0, 0.4], 0.035, size=(300, 3)).astype(np.float32)
    c2 = rng.normal([0.09, 0.0, 0.4], 0.035, size=(300, 3)).astype(np.float32)
    c3 = rng.normal([1.5, -1.2, 0.4], 0.035, size=(250, 3)).astype(np.float32)
    noise = np.array([[4.0, 4.0, 1.0], [-4.0, 3.0, 0.5]], dtype=np.float32)
    pts = np.vstack([c1, c2, c3, noise])

    feats = np.zeros((len(pts), 16), dtype=np.float16)
    feats[:300, 0] = 1.0
    feats[300:600, 1] = 1.0
    feats[600:850, 2] = 1.0
    feats[850:, 3] = 1.0

    l_cpu = _feature_aware_dbscan(pts, feats, eps=0.14, min_samples=8, feat_sim_thresh=0.55, use_gpu=False)
    l_gpu = _feature_aware_dbscan(pts, feats, eps=0.14, min_samples=8, feat_sim_thresh=0.55, use_gpu=True)
    assert np.array_equal(l_cpu, l_gpu)

    # Pure-geometry dbscan_3d parity
    g_cpu = dbscan_3d(pts, eps=0.14, min_samples=8, use_gpu=False)
    g_gpu = dbscan_3d(pts, eps=0.14, min_samples=8, use_gpu=True)
    assert np.array_equal(g_cpu, g_gpu)

    # Voxel smoothing parity with injected speckle noise
    pmap_cpu = DensePanopticVoxelMap(PanopticMapConfig(voxel_size_m=0.03, smooth_knn=9, smooth_radius_m=0.12))
    pmap_gpu = DensePanopticVoxelMap(PanopticMapConfig(voxel_size_m=0.03, smooth_knn=9, smooth_radius_m=0.12))
    sem_ids = np.zeros(len(pts), dtype=np.int32)
    sem_ids[300:600] = 1
    sem_ids[::37] = 2  # isolated speckle noise
    scores = np.full(len(pts), 0.85, dtype=np.float32)
    scores[::37] = 0.30
    seg = PointCloudSegResult(sem_ids=sem_ids, sem_scores=scores, class_names=("chair", "table", "wall"))

    pmap_cpu.integrate_cloud(pts, None, seg)
    pmap_gpu.integrate_cloud(pts, None, seg)
    pmap_cpu._smooth_voxel_semantics(use_gpu=False)
    pmap_gpu._smooth_voxel_semantics(use_gpu=True)
    assert np.array_equal(pmap_cpu.voxel_sem_id, pmap_gpu.voxel_sem_id)


def test_gpu_projection_zbuffer_lifting_and_colmap_crops(tmp_path: Path) -> None:
    calib = _make_calib(640, 480)
    T_cw = calib.T_cam_odom(RigidTransform.identity())

    # 8,000 points across foreground object (x=2.5m) and background wall (x=5.5m) -> triggers >= 4096 GPU path
    yy, zz = np.meshgrid(np.linspace(-0.3, 0.3, 40), np.linspace(-0.3, 0.3, 40))
    fg = np.column_stack([np.full(yy.size, 2.5), yy.ravel(), zz.ravel()])
    by, bz = np.meshgrid(np.linspace(-2.0, 2.0, 80), np.linspace(-1.5, 1.5, 80))
    bg = np.column_stack([np.full(by.size, 5.5), by.ravel(), bz.ravel()])
    pts_world = np.vstack([fg, bg])

    u, v, z, idx = calib.project_points(pts_world, T_cw, min_depth=0.5, max_depth=10.0)
    assert len(idx) > 4500

    vis = build_zbuffer_visibility(u, v, z, calib.width, calib.height, cell_px=4, margin_m=0.15)
    assert vis.dtype == bool and int(np.sum(vis)) < len(z)

    mask = np.zeros((calib.height, calib.width), dtype=bool)
    # Tight mask + 2px edge bleed around fg projection [258..382, 178..302] -> 3px erosion + Z-buffer rejects all 5.5m bg!
    mask[176:304, 256:384] = True
    det = Detection2D(
        label="box",
        category_group="object",
        score=0.9,
        bbox_xyxy=np.array([256, 176, 384, 304], dtype=np.float32),
        mask=mask,
    )
    lifted = extract_masked_points(pts_world, T_cw, calib, [det], ProjectionConfig())
    assert len(lifted) == 1
    assert float(np.max(lifted[0].points_world[:, 0])) < 3.0

    # Verify attach_colmap_crops_to_objects GPU vs CPU exact crop selection parity
    colmap_dir = tmp_path / "colmap"
    (colmap_dir / "images").mkdir(parents=True)
    (colmap_dir / "sparse" / "0").mkdir(parents=True)
    img = np.full((calib.height, calib.width, 3), 180, dtype=np.uint8)
    cv2.imwrite(str(colmap_dir / "images" / "00001.jpg"), img)

    from scipy.spatial.transform import Rotation

    qx, qy, qz, qw = Rotation.from_matrix(T_cw.R).as_quat()
    tx, ty, tz = T_cw.t
    (colmap_dir / "sparse" / "0" / "images.txt").write_text(
        f"1 {qw} {qx} {qy} {qz} {tx} {ty} {tz} 1 00001.jpg\n0 0 -1\n",
        encoding="utf-8",
    )

    def _make_obj() -> SemanticObject:
        return SemanticObject(
            id="obj_0001",
            label="box",
            category_group="object",
            top_labels=[{"label": "box", "score": 0.9}],
            status="confirmed",
            observations=3,
            confidence=0.9,
            centroid=np.mean(fg, axis=0),
            aabb=AABB(min_pt=np.min(fg, axis=0), max_pt=np.max(fg, axis=0)),
            yaw_obb=fit_yaw_obb(fg),
            points_map=fg.copy(),
        )

    obj_cpu = [_make_obj()]
    obj_gpu = [_make_obj()]
    n_c = attach_colmap_crops_to_objects(obj_cpu, colmap_dir, calib, pts_world, use_gpu=False)
    n_g = attach_colmap_crops_to_objects(obj_gpu, colmap_dir, calib, pts_world, use_gpu=True)
    assert n_c == 1 and n_g == 1
    assert obj_cpu[0].crop_image is not None and obj_gpu[0].crop_image is not None
    assert abs(obj_cpu[0].crop_image.shape[0] - obj_gpu[0].crop_image.shape[0]) <= 2
    assert abs(obj_cpu[0].crop_image.shape[1] - obj_gpu[0].crop_image.shape[1]) <= 2

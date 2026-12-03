"""Tests for multi-view fusion, dynamic filtering, loop-closure reprojection, persistence, and query."""

from pathlib import Path

import numpy as np

from go2_semantic_map.core.calibration import CameraCalibration, RigidTransform
from go2_semantic_map.core.clustering import ClusteringConfig
from go2_semantic_map.core.projector import ProjectionConfig
from go2_semantic_map.core.query import SemanticQueryEngine, compute_nav_standoff_pose
from go2_semantic_map.core.scene_graph import SemanticSceneGraph
from go2_semantic_map.core.tracker import SemanticObjectTracker, TrackerConfig
from go2_semantic_map.perception.base import Detection2D


def _make_calib() -> CameraCalibration:
    w, h = 640, 480
    K = np.array([[500.0, 0.0, w / 2.0], [0.0, 500.0, h / 2.0], [0.0, 0.0, 1.0]], dtype=np.float64)
    R_ci = np.array([[0.0, -1.0, 0.0], [0.0, 0.0, -1.0], [1.0, 0.0, 0.0]], dtype=np.float64)
    T_ci = RigidTransform(R=R_ci, t=np.zeros(3))
    return CameraCalibration(
        width=w,
        height=h,
        K=K,
        D=np.zeros(5),
        T_imu_lidar=RigidTransform.identity(),
        T_cam_lidar=T_ci,
        T_cam_imu=T_ci,
    )


def _sample_solid_box(min_pt: list[float], max_pt: list[float], n: int = 350, seed: int = 0) -> np.ndarray:
    rng = np.random.default_rng(seed)
    return rng.uniform(min_pt, max_pt, size=(n, 3))


def _project_det(
    pts_odom: np.ndarray,
    T_cam_odom: RigidTransform,
    calib: CameraCalibration,
    label: str,
    group: str,
    score: float,
    emb: np.ndarray | None = None,
) -> Detection2D:
    u, v, _z, _idx = calib.project_points(pts_odom, T_cam_odom)
    x1 = max(0, int(np.floor(u.min())) - 3)
    y1 = max(0, int(np.floor(v.min())) - 3)
    x2 = min(calib.width, int(np.ceil(u.max())) + 3)
    y2 = min(calib.height, int(np.ceil(v.max())) + 3)
    mask = np.zeros((calib.height, calib.width), dtype=bool)
    mask[y1:y2, x1:x2] = True
    return Detection2D(
        label=label,
        category_group=group,
        score=score,
        bbox_xyxy=np.array([x1, y1, x2, y2], dtype=np.float32),
        mask=mask,
        embedding=emb,
    )


def test_tracker_fusion_relations_loop_reprojection_and_query(tmp_path: Path) -> None:
    calib = _make_calib()
    tracker = SemanticObjectTracker(
        calib=calib,
        proj_cfg=ProjectionConfig(min_depth_m=0.5, max_depth_m=12.0, mask_erode_px=1, zbuffer_cell_px=4, zbuffer_margin_m=0.25),
        clust_cfg=ClusteringConfig(voxel_size_m=0.04, dbscan_eps_m=0.18, dbscan_min_samples=5, min_points=10),
        tracker_cfg=TrackerConfig(min_observations=2, reproject_translation_m=0.05, reproject_yaw_deg=1.0),
    )

    # Scene in odom frame:
    # 1. table at x=[3.0, 4.0], y=[-0.5, 0.5], z=[0.0, 0.75]
    # 2. fire extinguisher ON table at x=[3.3, 3.6], y=[-0.15, 0.15], z=[0.76, 1.30]
    # 3. stairs structure nearby at x=[4.8, 5.8], y=[0.8, 1.8], z=[0.0, 0.9]
    # 4. dynamic person at x=[2.5, 2.9], y=[-1.2, -0.8], z=[0.0, 1.6]
    # 5. single-frame false-positive box at x=[3.8, 4.2], y=[-1.6, -1.2], z=[0.0, 0.4]
    table_pts = _sample_solid_box([3.0, -0.5, 0.0], [4.0, 0.5, 0.75], n=450, seed=1)
    ext_pts = _sample_solid_box([3.3, -0.15, 0.76], [3.6, 0.15, 1.30], n=300, seed=2)
    stairs_pts = _sample_solid_box([4.8, 0.8, 0.0], [5.8, 1.8, 0.9], n=450, seed=3)
    person_pts = _sample_solid_box([2.5, -1.2, 0.0], [2.9, -0.8, 1.6], n=250, seed=4)
    fp_box_pts = _sample_solid_box([3.8, -1.6, 0.0], [4.2, -1.2, 0.4], n=250, seed=5)
    scene_pts = np.concatenate([table_pts, ext_pts, stairs_pts, person_pts, fp_box_pts], axis=0)

    emb_table = np.array([1.0, 0.0, 0.0, 0.0], dtype=np.float32)
    emb_ext = np.array([0.0, 1.0, 0.0, 0.0], dtype=np.float32)

    img = np.full((calib.height, calib.width, 3), 128, dtype=np.uint8)

    # Viewpoints 0 & 1 (before loop closure, T_map_odom = I)
    poses = [
        RigidTransform(R=np.eye(3), t=np.array([0.0, 0.0, 0.6])),
        RigidTransform(R=np.eye(3), t=np.array([0.35, 0.15, 0.6])),
    ]
    for kf_idx, T_oi in enumerate(poses):
        T_co = calib.T_cam_odom(T_oi)
        dets = [
            _project_det(table_pts, T_co, calib, "table", "object", 0.88, emb_table),
            _project_det(ext_pts, T_co, calib, "fire extinguisher", "object", 0.93, emb_ext),
            _project_det(stairs_pts, T_co, calib, "stairs", "structure", 0.85, None),
            _project_det(person_pts, T_co, calib, "person", "dynamic", 0.95, None),
        ]
        if kf_idx == 0:
            dets.append(_project_det(fp_box_pts, T_co, calib, "box", "object", 0.60, None))
        tracker.update(
            stamp_ns=(kf_idx + 1) * 1_000_000_000,
            pts_odom=scene_pts,
            T_odom_imu=T_oi,
            T_map_odom=RigidTransform.identity(),
            detections=dets,
            image_undistorted=img,
        )

    # Viewpoint 2: simulate go2_slam_backend loop-closure jump (+0.5m X, +10 deg yaw)
    yaw_corr = np.radians(10.0)
    T_map_odom_loop = RigidTransform(
        R=np.array(
            [
                [np.cos(yaw_corr), -np.sin(yaw_corr), 0.0],
                [np.sin(yaw_corr), np.cos(yaw_corr), 0.0],
                [0.0, 0.0, 1.0],
            ]
        ),
        t=np.array([0.5, 0.0, 0.0]),
    )
    T_oi_2 = RigidTransform(R=np.eye(3), t=np.array([0.60, -0.10, 0.6]))
    T_co_2 = calib.T_cam_odom(T_oi_2)
    tracker.update(
        stamp_ns=3_000_000_000,
        pts_odom=scene_pts,
        T_odom_imu=T_oi_2,
        T_map_odom=T_map_odom_loop,
        detections=[
            _project_det(table_pts, T_co_2, calib, "table", "object", 0.90, emb_table),
            _project_det(ext_pts, T_co_2, calib, "fire extinguisher", "object", 0.95, emb_ext),
        ],
        image_undistorted=img,
    )

    assert tracker.reprojection_count == 1

    sg = tracker.build_scene_graph(source={"mode": "unit_test"})
    obj_labels = {o.label for o in sg.objects}
    struct_labels = {s.label for s in sg.structures}

    # Dynamic person and 1-observation box must be excluded; table & extinguisher fused cleanly
    assert obj_labels == {"table", "fire extinguisher"}
    assert struct_labels == {"stairs"}
    assert len(sg.objects) == 2

    # Check loop-closure transformed centroid of fire extinguisher matches T_map_odom_loop * [3.45, 0, 1.03]
    ext_obj = next(o for o in sg.objects if o.label == "fire extinguisher")
    expected_ext = T_map_odom_loop.transform_points(np.array([[3.45, 0.0, 1.03]]))[0]
    assert np.linalg.norm(ext_obj.centroid - expected_ext) < 0.15
    assert ext_obj.observations == 3

    # Check spatial relation edge: fire extinguisher ON table
    table_obj = next(o for o in sg.objects if o.label == "table")
    assert any(
        e.source == ext_obj.id and e.target == table_obj.id and e.relation == "on"
        for e in sg.edges
    )

    # Persistence save & load round-trip
    out_dir = tmp_path / "semantic_map_out"
    json_path = sg.save(out_dir)
    assert json_path.exists()
    assert (out_dir / "embeddings.npy").exists()
    assert (out_dir / "semantic_cloud.pcd").exists()
    assert (out_dir / "crops" / f"{ext_obj.id}.jpg").exists()

    loaded = SemanticSceneGraph.load(out_dir)
    assert len(loaded.objects) == 2
    assert loaded.objects[0].embedding is not None

    # Open-vocabulary embedding query (query text doesn't share letters with 'fire extinguisher')
    def mock_text_enc(q: str) -> np.ndarray:
        return emb_ext if "red safety" in q else emb_table

    engine = SemanticQueryEngine(loaded, text_encoder=mock_text_enc)
    res = engine.query("red safety cylinder", top_k=2)
    assert len(res) >= 1
    assert res[0].label == "fire extinguisher"

    # OccupancyGrid-aware standoff pose avoids occupied side
    grid = np.zeros((200, 200), dtype=np.int8)
    # Mark everything left of x=3.8 as occupied (value=100) so robot must stand on +x side
    grid[:, :138] = 100  # origin_x = -10.0, res = 0.1 -> gx=138 is x=3.8
    standoff = compute_nav_standoff_pose(
        ext_obj.aabb,
        ext_obj.centroid,
        occupancy_grid={"data": grid, "resolution": 0.1, "origin_xy": (-10.0, -10.0)},
        standoff_m=0.70,
    )
    assert standoff["x"] > 3.8

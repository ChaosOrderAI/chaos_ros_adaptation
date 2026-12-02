"""Unit tests for 3D dense panoptic voxel mapping, normal estimation, and Web panoptic serving."""

from __future__ import annotations

from pathlib import Path
import numpy as np

from go2_semantic_map.core.panoptic_map import DensePanopticVoxelMap, PanopticMapConfig
from go2_semantic_map.core.scene_graph import SemanticSceneGraph, write_pcd_xyzrgb
from go2_semantic_map.offline.run_offline_pipeline import run_3d_stage1_seg
from go2_semantic_map.perception.base_3d import (
    MockPointCloudSegBackend,
    PointCloudSegResult,
    canonicalize_label,
    estimate_normals,
    prepare_hybrid_colors,
)
from go2_semantic_map.web.server import MapStore


def _make_synthetic_room_cloud(rng: np.random.Generator) -> tuple[np.ndarray, np.ndarray, PointCloudSegResult]:
    """Create a synthetic room with dense floor, two walls, a door, and two separated chairs."""
    # Floor: 4m x 4m at z = 0 (1600 pts)
    fx, fy = np.meshgrid(np.linspace(-2.0, 2.0, 40), np.linspace(-2.0, 2.0, 40))
    floor_pts = np.column_stack([fx.ravel(), fy.ravel(), rng.normal(0.0, 0.004, fx.size)])

    # Wall: x = 2.0, y in [-2, 2], z in [0, 2.2] (900 pts)
    wy, wz = np.meshgrid(np.linspace(-2.0, 2.0, 30), np.linspace(0.05, 2.2, 30))
    wall_pts = np.column_stack([np.full(wy.size, 2.0) + rng.normal(0.0, 0.004, wy.size), wy.ravel(), wz.ravel()])

    # Door landmark at y = -2.0, x in [-0.4, 0.4], z in [0.05, 2.0] (144 pts)
    dx, dz = np.meshgrid(np.linspace(-0.4, 0.4, 12), np.linspace(0.05, 2.0, 12))
    door_pts = np.column_stack([dx.ravel(), np.full(dx.size, -2.0), dz.ravel()])

    # Chair 1 centered at (-0.8, 0.0, 0.45) (125 pts)
    cx, cy, cz = np.meshgrid(
        np.linspace(-1.05, -0.55, 5),
        np.linspace(-0.25, 0.25, 5),
        np.linspace(0.15, 0.75, 5),
    )
    chair1 = np.column_stack([cx.ravel(), cy.ravel(), cz.ravel()])

    # Chair 2 centered at (+0.8, 0.6, 0.45) (125 pts)
    chair2 = chair1.copy()
    chair2[:, 0] += 1.6
    chair2[:, 1] += 0.6

    pts = np.vstack([floor_pts, wall_pts, door_pts, chair1, chair2]).astype(np.float32)
    rgb = np.full((len(pts), 3), 160, dtype=np.uint8)

    classes = ("wall", "floor", "door", "chair")
    sem_ids = np.concatenate([
        np.full(len(floor_pts), 1, dtype=np.int32),
        np.full(len(wall_pts), 0, dtype=np.int32),
        np.full(len(door_pts), 2, dtype=np.int32),
        np.full(len(chair1), 3, dtype=np.int32),
        np.full(len(chair2), 3, dtype=np.int32),
    ])
    scores = np.full(len(pts), 0.90, dtype=np.float32)

    # Distinct normalized features per semantic/spatial region
    feats = np.zeros((len(pts), 8), dtype=np.float32)
    feats[:, :3] = pts * 0.25
    feats[np.arange(len(pts)), 4 + sem_ids] = 1.0
    feats /= np.maximum(np.linalg.norm(feats, axis=-1, keepdims=True), 1e-6)

    seg = PointCloudSegResult(
        sem_ids=sem_ids,
        sem_scores=scores,
        class_names=classes,
        features=feats.astype(np.float16),
    )
    return pts, rgb, seg


def test_taxonomy_and_normals_and_hybrid_rgb() -> None:
    assert canonicalize_label("office chair") == "chair"
    assert canonicalize_label("couch") == "sofa"
    assert canonicalize_label("recycling bin") == "trash can"
    assert canonicalize_label("fire extinguisher") == "fire extinguisher"

    gx, gy = np.meshgrid(np.linspace(-1.0, 1.0, 20), np.linspace(-1.0, 1.0, 20))
    plane = np.column_stack([gx.ravel(), gy.ravel(), np.zeros(gx.size)]).astype(np.float32)
    origins = np.array([[0.0, 0.0, 0.8]], dtype=np.float32)
    normals = estimate_normals(plane, sensor_origins=origins, k=15)
    assert normals.shape == plane.shape
    # Floor normals must point upward (+Z) toward the sensor at z=+0.8
    assert float(np.mean(normals[:, 2])) > 0.95

    rgb = np.zeros((len(plane), 3), dtype=np.uint8)
    rgb[:50] = [200, 100, 50]
    rgb_clean, has_true = prepare_hybrid_colors(plane, rgb, nn_radius_m=0.25, neutral_gray=148)
    assert int(np.sum(has_true)) == 50
    assert np.all(rgb_clean > 10.0)


def test_dense_panoptic_voxel_map_and_incremental_fusion(tmp_path: Path) -> None:
    rng = np.random.default_rng(7)
    pts, rgb, seg = _make_synthetic_room_cloud(rng)

    cfg = PanopticMapConfig(
        voxel_size_m=0.03,
        thing_dbscan_eps_m=0.22,
        thing_min_samples=5,
        thing_min_points=20,
        landmark_dbscan_eps_m=0.25,
        landmark_min_samples=5,
        landmark_min_points=20,
    )
    pmap = DensePanopticVoxelMap(cfg)
    v_count = pmap.integrate_cloud(pts, rgb, seg)
    assert v_count > 500

    # Second incremental observation boosts confidence without duplicating voxels
    pmap.integrate_cloud(pts[:300], rgb[:300], PointCloudSegResult(
        sem_ids=seg.sem_ids[:300],
        sem_scores=seg.sem_scores[:300],
        class_names=seg.class_names,
        features=seg.features[:300] if seg.features is not None else None,
    ))
    assert pmap.num_voxels == v_count

    sg = pmap.build_panoptic_and_scene_graph(source_meta={"mode": "offline_3d_panoptic"})
    chair_objs = [o for o in sg.objects if o.label == "chair"]
    assert len(chair_objs) == 2

    struct_labels = {s.label for s in sg.structures}
    assert {"floor", "wall", "door"}.issubset(struct_labels)

    # Verify 100% point-level lookup and dense panoptic bundle persistence
    sem_ids, confs, inst_ids = pmap.lookup_points(pts)
    assert len(sem_ids) == len(pts)
    assert np.all(confs > 0.5)
    # Stuff points have inst_id == 0; chair points have two distinct positive instance IDs
    assert set(np.unique(inst_ids[inst_ids > 0])) == {1, 2}

    out_dir = tmp_path / "pan_scene"
    pmap.save_panoptic_outputs(out_dir, sg, dense_pts_xyz=pts)
    assert (out_dir / "semantic_map.json").is_file()
    assert (out_dir / "semantic_cloud.pcd").is_file()
    assert (out_dir / "panoptic_cloud.pcd").is_file()
    assert (out_dir / "panoptic_labels.npz").is_file()

    npz = np.load(out_dir / "panoptic_labels.npz")
    assert npz["xyz"].shape == pts.shape
    assert npz["inst_id"].shape == (len(pts),)

    # Verify Web MapStore serves panoptic cloud and flags is_dense_3d
    store = MapStore(single_map_dir=out_dir)
    payload = store.load_scene_graph_payload("pan_scene")
    assert payload is not None
    assert payload["_ui"]["has_panoptic_cloud"] is True
    assert payload["_ui"]["is_dense_3d"] is True
    pan_blob = store.load_cloud_binary("pan_scene", kind="panoptic")
    assert pan_blob is not None and len(pan_blob) > 4 + len(pts) * 15 - 10


def test_run_3d_stage1_seg_with_mock_backend(tmp_path: Path) -> None:
    rng = np.random.default_rng(11)
    pts, rgb, _ = _make_synthetic_room_cloud(rng)
    pcd_file = tmp_path / "input.pcd"
    write_pcd_xyzrgb(pcd_file, pts, rgb)

    out_dir = tmp_path / "out_3d"
    cfg = {
        "panoptic": {
            "voxel_size_m": 0.04,
            "thing_dbscan_eps_m": 0.24,
            "thing_min_samples": 5,
            "thing_min_points": 18,
            "landmark_min_points": 18,
        }
    }
    json_path = run_3d_stage1_seg(
        cfg=cfg,
        pcd_path=pcd_file,
        out_dir=out_dir,
        backend_3d=MockPointCloudSegBackend(),
    )
    loaded = SemanticSceneGraph.load(json_path)
    assert loaded.source["mode"] == "offline_3d_panoptic"
    assert len(loaded.objects) >= 2
    assert len(loaded.structures) >= 2


def test_dynamic_voxels_excluded_from_snap_and_mixed_features_safe() -> None:
    from go2_semantic_map.core.panoptic_map import DensePanopticVoxelMap, PanopticMapConfig

    pmap = DensePanopticVoxelMap(
        PanopticMapConfig(
            voxel_size_m=0.05,
            thing_dbscan_eps_m=0.20,
            thing_min_samples=4,
            thing_min_points=10,
            snap_radius_m=0.15,
            exclude_dynamic_from_graph=True,
        )
    )
    # 12 chair points at x in [0, 0.2], plus 3 nearby person points within snap_radius_m=0.15
    cx, cy, cz = np.meshgrid(
        np.linspace(0.0, 0.2, 4),
        np.linspace(0.0, 0.15, 4),
        np.array([0.4]),
    )
    chair_pts = np.column_stack([cx.ravel(), cy.ravel(), cz.ravel()]).astype(np.float32)
    person_pts = np.array([[0.26, 0.06, 0.4], [0.31, 0.06, 0.4], [0.26, 0.11, 0.4]], dtype=np.float32)
    pts1 = np.vstack([chair_pts, person_pts])
    sem1 = np.array([0] * len(chair_pts) + [1] * len(person_pts), dtype=np.int32)
    seg1 = PointCloudSegResult(
        sem_ids=sem1,
        sem_scores=np.full(len(pts1), 0.9, dtype=np.float32),
        class_names=("chair", "person"),
        features=np.ones((len(pts1), 8), dtype=np.float16),
    )
    pmap.integrate_cloud(pts1, None, seg1)
    sg = pmap.build_panoptic_and_scene_graph(smooth=False)
    assert len(sg.objects) == 1
    person_cid = pmap._canon_to_id["person"]
    person_mask = pmap.voxel_sem_id == person_cid
    assert int(np.sum(person_mask)) == 3
    assert np.all(pmap.voxel_inst_id[person_mask] == 0)

    # Subsequent scan with features=None must not raise IndexError
    pts2 = np.array([[2.0, 2.0, 0.4], [2.1, 2.0, 0.4]], dtype=np.float32)
    seg2 = PointCloudSegResult(
        sem_ids=np.zeros(2, dtype=np.int32),
        sem_scores=np.full(2, 0.8, dtype=np.float32),
        class_names=("chair", "person"),
        features=None,
    )
    pmap.integrate_cloud(pts2, None, seg2)
    assert pmap.voxel_feat is None or len(pmap.voxel_feat) == pmap.num_voxels

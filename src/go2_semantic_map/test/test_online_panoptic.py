"""Unit & HTTP tests for Step 2: real-time online 3D semantic/panoptic submap streaming."""

from __future__ import annotations

import json
from pathlib import Path
import struct
import threading
import urllib.request

import numpy as np

from go2_semantic_map.core.online_worker import OnlinePanopticConfig, OnlinePanopticWorker
from go2_semantic_map.core.panoptic_map import PanopticMapConfig
from go2_semantic_map.perception.base_3d import MockPointCloudSegBackend
from go2_semantic_map.web.live_livo_bridge import LiveLivoAccumulator
from go2_semantic_map.web.server import MapStore, create_server


def _synthetic_room_scan(offset_x: float = 0.0) -> tuple[np.ndarray, np.ndarray]:
    fx, fy = np.meshgrid(np.linspace(-2.0, 2.0, 25), np.linspace(-2.0, 2.0, 25))
    floor = np.column_stack([fx.ravel() + offset_x, fy.ravel(), np.zeros(fx.size)])

    wy, wz = np.meshgrid(np.linspace(-2.0, 2.0, 20), np.linspace(0.1, 2.0, 15))
    wall = np.column_stack([np.full(wy.size, 2.0 + offset_x), wy.ravel(), wz.ravel()])

    cx, cy, cz = np.meshgrid(
        np.linspace(-0.3, 0.3, 5),
        np.linspace(-0.3, 0.3, 5),
        np.linspace(0.2, 0.75, 5),
    )
    chair = np.column_stack([cx.ravel() + offset_x, cy.ravel(), cz.ravel()])

    pts = np.vstack([floor, wall, chair]).astype(np.float32)
    rgb = np.full((len(pts), 3), 120, dtype=np.uint8)
    return pts, rgb


def test_online_worker_in_place_color_upgrade_and_distant_catchup(tmp_path: Path) -> None:
    acc = LiveLivoAccumulator(voxel_m=0.04, max_points=200_000)
    worker = OnlinePanopticWorker(
        accumulator=acc,
        cfg=OnlinePanopticConfig(
            enabled=True,
            preset="mock",
            submap_half_xy_m=3.5,
            min_submap_points=30,
            panoptic_every_n=1,
            catchup_every_n=2,
        ),
        pan_cfg=PanopticMapConfig(
            voxel_size_m=0.04,
            thing_dbscan_eps_m=0.25,
            thing_min_samples=5,
            thing_min_points=15,
            landmark_min_points=15,
        ),
        backend_3d=MockPointCloudSegBackend(),
    )
    acc.online_worker = worker

    # 1. Push LiDAR-only scan around origin -> immediate gray preview in semantic_stream
    acc.push_odom((0.0, 0.0, 0.4), (1.0, 0.0, 0.0, 0.0))
    pts1, rgb1 = _synthetic_room_scan(offset_x=0.0)
    acc.push_cloud(pts1, rgb1, is_rgb=False)

    reset0, seq1, p_prev, c_prev = acc.semantic_stream.select_since(0)
    assert reset0 == 1 and seq1 == 1 and len(p_prev) > 200

    # 2. Run online worker step -> paints semantic & panoptic colors in-place (exact same XYZ!)
    assert worker.step_once(force=True) is True
    reset1, seq2, p_upd, c_upd = acc.semantic_stream.select_since(seq1)
    assert reset1 == 0 and seq2 == 2 and len(p_upd) > 200
    assert np.any(c_upd[:, 0] != c_upd[:, 1])  # colorful semantic palette, no longer gray!

    st = acc.get_state()
    assert st["online_3d"]["online_3d_active"] is True
    assert st["online_3d"]["sem_objects"] >= 1
    assert len(st["live_entities"]) >= 1

    # 3. Push distant scan at x = +12.0m while robot stays at x = 0.0m -> catch-up segments it!
    pts_far, rgb_far = _synthetic_room_scan(offset_x=12.0)
    acc.push_cloud(pts_far, rgb_far, is_rgb=False)
    assert worker.step_once(force=False) is True  # step 2 triggers catchup_every_n=2!

    # 4. Export live semantic map via HTTP server endpoint
    maps_root = tmp_path / "maps"
    store = MapStore(maps_root=maps_root)
    srv = create_server("127.0.0.1", 0, store, live=acc)
    port = srv.server_address[1]
    th = threading.Thread(target=srv.serve_forever, daemon=True)
    th.start()
    try:
        frame_bytes = urllib.request.urlopen(
            f"http://127.0.0.1:{port}/api/live/frame?source=panoptic&since=0", timeout=5
        ).read()
        jlen, _rst, _seq, n_pts = struct.unpack("<IIII", frame_bytes[:16])
        assert jlen > 20 and n_pts > 400

        req = urllib.request.Request(
            f"http://127.0.0.1:{port}/api/live/save_semantic",
            data=json.dumps({"name": "online_test_01"}).encode("utf-8"),
            headers={"Content-Type": "application/json"},
            method="POST",
        )
        resp = json.loads(urllib.request.urlopen(req, timeout=10).read().decode("utf-8"))
        assert resp["ok"] is True
        assert resp["map_id"] == "online_test_01"
        assert (maps_root / "online_test_01" / "panoptic_cloud.pcd").is_file()
        assert (maps_root / "online_test_01" / "semantic_map.json").is_file()
    finally:
        srv.shutdown()
        srv.server_close()


def test_panoptic_map_evicts_excess_voxels_when_bounded() -> None:
    from go2_semantic_map.core.panoptic_map import DensePanopticVoxelMap
    from go2_semantic_map.perception.base_3d import PointCloudSegResult

    pmap = DensePanopticVoxelMap(PanopticMapConfig(voxel_size_m=0.1, max_voxels=50))
    rng = np.random.default_rng(7)
    pts1 = rng.uniform(0.0, 2.0, size=(80, 3)).astype(np.float32)
    seg1 = PointCloudSegResult(
        sem_ids=np.zeros(len(pts1), dtype=np.int32),
        sem_scores=np.full(len(pts1), 0.9, dtype=np.float32),
        class_names=("wall", "chair"),
        features=np.ones((len(pts1), 8), dtype=np.float16),
    )
    pmap.integrate_cloud(pts1, None, seg1, center_xyz=np.array([1.0, 1.0, 1.0], dtype=np.float32))
    assert pmap.num_voxels <= 50
    assert np.all(pmap.voxel_keys[:-1] < pmap.voxel_keys[1:])

    # Simulate diverged far scan at +1000m; map must stay <= max_voxels and center around new center
    pts2 = rng.uniform(1000.0, 1002.0, size=(80, 3)).astype(np.float32)
    pmap.integrate_cloud(pts2, None, seg1, center_xyz=np.array([1001.0, 1001.0, 1001.0], dtype=np.float32))
    assert pmap.num_voxels <= 50
    assert np.all(pmap.voxel_keys[:-1] < pmap.voxel_keys[1:])
    assert float(np.mean(pmap.voxel_xyz[:, 0])) > 500.0


def test_online_worker_aborts_commit_on_concurrent_clear() -> None:
    from go2_semantic_map.perception.base_3d import PointCloudSegBackend, PointCloudSegResult

    acc = LiveLivoAccumulator(voxel_m=0.05, max_points=50_000)
    pts, rgb = _synthetic_room_scan(offset_x=0.0)
    acc.push_cloud(pts, rgb, is_rgb=False)
    acc.push_odom((0.0, 0.0, 0.4), (1.0, 0.0, 0.0, 0.0))

    class ClearingBackend(PointCloudSegBackend):
        @property
        def class_names(self) -> tuple[str, ...]:
            return ("wall", "floor", "chair")

        def infer_points(self, pts_xyz, rgb_u8=None, normals=None, sensor_origins=None) -> PointCloudSegResult:
            # Simulate user pressing Clear while GPU inference is running
            acc.clear()
            return PointCloudSegResult(
                sem_ids=np.zeros(len(pts_xyz), dtype=np.int32),
                sem_scores=np.full(len(pts_xyz), 0.9, dtype=np.float32),
                class_names=self.class_names,
                features=None,
            )

    worker = OnlinePanopticWorker(
        acc,
        cfg=OnlinePanopticConfig(min_submap_points=32, panoptic_every_n=1),
        pan_cfg=PanopticMapConfig(voxel_size_m=0.05, smooth_knn=3, max_voxels=20_000),
        backend_3d=ClearingBackend(),
    )
    acc.online_worker = worker
    assert worker.step_once(force=True) is False
    assert worker.panoptic_map.num_voxels == 0
    assert acc.semantic_stream.unique_voxels == 0

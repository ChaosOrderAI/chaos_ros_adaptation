"""Real-time background 3D semantic & panoptic submap worker for Go2 + FAST-LIVO2.

Slices a robot-centric local dense 3cm voxel window (`~9m x 9m x 5m`) from `LiveLivoAccumulator`
in `< 0.5 ms`, runs spconv-free `PTv3` inference asynchronously on GPU (`~0.28-0.40s` on Orin,
`~520 MiB` VRAM), fuses predictions into a persistent `DensePanopticVoxelMap`, and streams delta
semantic/panoptic colors + 3D `YawOBB` object boxes back to WebGL and ROS 2.
"""

from __future__ import annotations

from dataclasses import dataclass
from pathlib import Path
import threading
import time
from typing import TYPE_CHECKING, Any

import numpy as np

from .panoptic_map import (
    DensePanopticVoxelMap,
    PanopticMapConfig,
    panoptic_rgb,
    semantic_rgb,
)
from .scene_graph import write_pcd_xyzrgb
from ..perception.base_3d import PointCloudSegBackend, STUFF_LABELS

if TYPE_CHECKING:
    from ..web.live_livo_bridge import LiveLivoAccumulator


@dataclass
class OnlinePanopticConfig:
    enabled: bool = True
    preset: str = "ptv3_scannet200"
    submap_half_xy_m: float = 4.5
    submap_z_min_m: float = -2.2
    submap_z_max_m: float = 2.8
    min_submap_points: int = 48
    max_submap_points: int = 85_000
    min_interval_s: float = 0.35
    panoptic_every_n: int = 3
    catchup_every_n: int = 5


def _summarize_live_entities(sg_objects: list, sg_structures: list, max_items: int = 120) -> list[dict[str, Any]]:
    """Build a compact JSON-serializable list of live 3D objects & landmarks for WebGL/ROS 2."""
    items: list[dict[str, Any]] = []
    for o in sg_objects:
        d: dict[str, Any] = {
            "id": o.id,
            "label": o.label,
            "kind": "object",
            "conf": round(float(o.confidence), 3),
            "centroid": [round(float(x), 3) for x in o.centroid],
            "aabb": o.aabb.to_dict(),
            "color": list(semantic_rgb(o.label)),
        }
        if o.yaw_obb is not None:
            d["yaw_obb"] = o.yaw_obb.to_dict()
        items.append(d)

    for s in sg_structures:
        if s.label in STUFF_LABELS:
            continue
        items.append(
            {
                "id": s.id,
                "label": s.label,
                "kind": "structure",
                "conf": round(float(s.confidence), 3),
                "centroid": [round(float(x), 3) for x in s.centroid],
                "aabb": s.aabb.to_dict(),
                "color": list(semantic_rgb(s.label)),
            }
        )
    return items[:max_items]


class OnlinePanopticWorker:
    """Asynchronous local-submap 3D segmentation & global panoptic fusion worker."""

    def __init__(
        self,
        accumulator: LiveLivoAccumulator,
        cfg: OnlinePanopticConfig | None = None,
        pan_cfg: PanopticMapConfig | None = None,
        backend_3d: PointCloudSegBackend | None = None,
        device: str | None = None,
    ) -> None:
        self.acc = accumulator
        self.cfg = cfg or OnlinePanopticConfig()
        self.pan_cfg = pan_cfg or PanopticMapConfig(smooth_knn=5, max_voxels=450_000)
        self._backend = backend_3d
        self._device = device

        self._map_lock = threading.Lock()
        self.panoptic_map = DensePanopticVoxelMap(self.pan_cfg)

        self._stop_evt = threading.Event()
        self._thread: threading.Thread | None = None
        self._step_count = 0
        self._last_scan_seen = 0
        self._last_infer_mono = 0.0
        self._live_entities: list[dict[str, Any]] = []
        self._num_objects = 0
        self._num_structures = 0
        self.model_loaded = backend_3d is not None
        self.last_latency_ms = 0.0
        self.error_msg: str | None = None

    def clear(self) -> None:
        with self._map_lock:
            self.panoptic_map = DensePanopticVoxelMap(self.pan_cfg)
            self._step_count = 0
            self._last_scan_seen = 0
            self._live_entities = []
            self._num_objects = 0
            self._num_structures = 0

    def _ensure_backend(self) -> PointCloudSegBackend:
        if self._backend is None:
            from ..perception.ptv3_backend import PTv3SegBackend

            self._backend = PTv3SegBackend(
                preset=self.cfg.preset,
                device=self._device,
                tile_size_m=max(10.0, 2.2 * self.cfg.submap_half_xy_m),
                tile_stride_m=max(7.0, 1.5 * self.cfg.submap_half_xy_m),
                max_tile_points=self.cfg.max_submap_points,
                tta_rotations=1,
                warmup=False,
            )
            self.model_loaded = True
        return self._backend

    def step_once(self, force: bool = False) -> bool:
        """Run one submap segmentation + global fusion cycle. Returns True if voxels were updated."""
        if not self.cfg.enabled:
            return False

        epoch_before = self.acc.get_clear_epoch() if hasattr(self.acc, "get_clear_epoch") else None
        prefer_catchup = (self._step_count > 0) and ((self._step_count + 1) % max(1, self.cfg.catchup_every_n) == 0)
        sub_pts, sub_rgb, trail_xyz, scan_count = self.acc.sample_online_submap(
            half_xy_m=self.cfg.submap_half_xy_m,
            z_min_m=self.cfg.submap_z_min_m,
            z_max_m=self.cfg.submap_z_max_m,
            max_points=self.cfg.max_submap_points,
            prefer_unsegmented_seed=prefer_catchup,
            min_points=self.cfg.min_submap_points,
            last_scan_seen=0 if force else self._last_scan_seen,
        )
        if len(sub_pts) < self.cfg.min_submap_points:
            return False

        t0 = time.perf_counter()
        backend = self._ensure_backend()
        seg_res = backend.infer_points(sub_pts, rgb_u8=sub_rgb, sensor_origins=trail_xyz)

        sub_center = np.mean(sub_pts, axis=0)
        with self._map_lock:
            if epoch_before is not None and self.acc.get_clear_epoch() != epoch_before:
                return False
            self.panoptic_map.integrate_cloud(sub_pts, sub_rgb, seg_res, center_xyz=sub_center)
            self._step_count += 1
            self._last_scan_seen = scan_count

            run_pan = (self._step_count == 1) or (
                self._step_count % max(1, self.cfg.panoptic_every_n) == 0
            )
            if run_pan:
                sg = self.panoptic_map.build_panoptic_and_scene_graph(
                    source_meta={
                        "slam": "fast_livo2",
                        "mode": "online_3d_panoptic",
                        "model_3d": self.cfg.preset,
                    },
                    smooth=False,
                )
                self._live_entities = _summarize_live_entities(sg.objects, sg.structures)
                self._num_objects = len(sg.objects)
                self._num_structures = len(sg.structures)

            canon_vocab = self.panoptic_map.canonical_classes
            sem_ids, _confs, inst_ids = self.panoptic_map.lookup_points(sub_pts)
            lut_sem = np.array([semantic_rgb(lbl) for lbl in canon_vocab], dtype=np.uint8)
            sem_colors = lut_sem[sem_ids]

            stuff_lut = np.array([panoptic_rgb(lbl, 0) for lbl in canon_vocab], dtype=np.uint8)
            pan_colors = np.empty((len(sub_pts), 3), dtype=np.uint8)
            is_stuff = inst_ids == 0
            pan_colors[is_stuff] = stuff_lut[sem_ids[is_stuff]]
            inst_mask = ~is_stuff
            if np.any(inst_mask):
                for iid in np.unique(inst_ids[inst_mask]):
                    pan_colors[inst_ids == iid] = panoptic_rgb("", int(iid))

            total_sem_voxels = self.panoptic_map.num_voxels
            entities_snapshot = list(self._live_entities)
            n_obj = self._num_objects
            n_struct = self._num_structures
            step_snapshot = self._step_count

        dt_ms = (time.perf_counter() - t0) * 1000.0
        self.last_latency_ms = dt_ms
        self._last_infer_mono = time.monotonic()

        applied = self.acc.apply_online_segmentation(
            pts=sub_pts,
            sem_rgb=sem_colors,
            pan_rgb=pan_colors,
            entities=entities_snapshot,
            stats={
                "online_3d_active": True,
                "online_3d_model": self.cfg.preset,
                "sem_voxels": total_sem_voxels,
                "sem_latency_ms": round(dt_ms, 1),
                "sem_objects": n_obj,
                "sem_structures": n_struct,
                "sem_steps": step_snapshot,
            },
            expected_epoch=epoch_before,
        )
        return bool(applied) if applied is not None else True

    def export_semantic_map(self, out_dir: str | Path) -> dict[str, Any]:
        """Export accumulated online 3D panoptic map to `maps/semantic/<name>`."""
        out = Path(out_dir)
        bg_pts, bg_rgb = self.acc.export_hybrid_cloud()
        with self._map_lock:
            if self.panoptic_map.num_voxels == 0:
                return {"ok": False, "error": "尚未累积到 3D 语义体素"}
            sg = self.panoptic_map.build_panoptic_and_scene_graph(
                source_meta={
                    "slam": "fast_livo2",
                    "mode": "online_3d_panoptic",
                    "model_3d": self.cfg.preset,
                    "dense_points": int(len(bg_pts)) if len(bg_pts) > 0 else int(self.panoptic_map.num_voxels),
                    "voxels": int(self.panoptic_map.num_voxels),
                },
                smooth=True,
            )
            dense_ref = bg_pts if len(bg_pts) > 0 else None
            json_path = self.panoptic_map.save_panoptic_outputs(out, sg, dense_pts_xyz=dense_ref)
            n_vox = self.panoptic_map.num_voxels

        if len(bg_pts) > 0:
            write_pcd_xyzrgb(out / "background.pcd", bg_pts, bg_rgb)
        return {
            "ok": True,
            "map_id": out.name,
            "path": str(json_path),
            "voxels": int(n_vox),
            "objects": len(sg.objects),
            "structures": len(sg.structures),
            "edges": len(sg.edges),
        }

    def start(self) -> None:
        if not self.cfg.enabled or self._thread is not None:
            return
        self._stop_evt.clear()
        self._thread = threading.Thread(target=self._loop, name="online_3d_panoptic", daemon=True)
        self._thread.start()

    def stop(self) -> None:
        self._stop_evt.set()
        if self._thread is not None:
            self._thread.join(timeout=3.0)
            self._thread = None

    def _loop(self) -> None:
        while not self._stop_evt.is_set():
            now = time.monotonic()
            wait_rem = self.cfg.min_interval_s - (now - self._last_infer_mono)
            if wait_rem > 0.01:
                self._stop_evt.wait(timeout=min(0.12, wait_rem))
                continue
            try:
                did_work = self.step_once(force=False)
                if not did_work:
                    self._stop_evt.wait(timeout=0.15)
            except Exception as exc:
                self.error_msg = str(exc)
                print(f"[online_3d_panoptic] Warning during submap inference: {exc}")
                self._stop_evt.wait(timeout=1.0)

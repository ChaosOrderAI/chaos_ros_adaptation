"""Unified 3D Dense Panoptic Voxel Map shared by offline global PCD and online ROS 2 submaps.

Maintains a collision-free 63-bit spatial voxel grid storing XYZ, RGB, Bayesian-fused semantic
classes/confidences, compact 3D decoder features, and panoptic instance IDs:
  - `Stuff` surfaces (`floor`, `wall`, `ceiling`, ...): `inst_id = 0`, 100% dense points retained.
  - `Structure` landmarks (`door`, `window`, `stairs`, `pillar`): discrete navigable `SemanticStructure`s.
  - `Thing` objects (`chair`, `desk`, `table`, `cabinet`, `fire extinguisher`, ...): feature +
    geometry 3D DBSCAN instances (`inst_id >= 1`) exported as `SemanticObject`s with `AABB`,
    `YawOBB`, `nav_standoff_pose`, optional camera `best_crop`, and `MobileCLIP` embeddings.
"""

from __future__ import annotations

from collections import deque
import colorsys
from dataclasses import dataclass
from pathlib import Path
from typing import Any

import cv2
import numpy as np
from scipy.spatial import cKDTree

from .calibration import CameraCalibration
from .clustering import fit_aabb, fit_yaw_obb
from .projector import build_zbuffer_visibility
from .query import compute_nav_standoff_pose
from .scene_graph import (
    SemanticObject,
    SemanticSceneGraph,
    SemanticStructure,
    build_spatial_edges,
    label_to_rgb,
    write_pcd_xyzrgb,
)
from ..perception.base_3d import (
    DYNAMIC_LABELS,
    GENERIC_OBJECT_LABELS,
    PointCloudSegResult,
    STRUCTURE_LANDMARK_LABELS,
    STUFF_LABELS,
    canonicalize_label,
)


# Curated high-contrast architectural + indoor object RGB palette (ScanNet / ADE20K style).
CURATED_SEMANTIC_RGB: dict[str, tuple[int, int, int]] = {
    "floor": (122, 184, 142),
    "wall": (158, 185, 218),
    "ceiling": (195, 178, 214),
    "door": (224, 130, 56),
    "window": (86, 188, 238),
    "stairs": (242, 201, 68),
    "pillar": (186, 152, 118),
    "chair": (255, 127, 36),
    "desk": (46, 190, 148),
    "table": (58, 166, 198),
    "sofa": (227, 112, 188),
    "bed": (198, 128, 216),
    "cabinet": (148, 108, 196),
    "shelf": (176, 124, 92),
    "monitor": (48, 128, 238),
    "trash can": (182, 204, 48),
    "fire extinguisher": (240, 48, 48),
    "potted plant": (52, 188, 64),
    "backpack": (245, 92, 92),
    "box": (212, 164, 90),
    "cart": (238, 156, 48),
    "sign": (248, 224, 56),
    "bottle": (72, 212, 212),
    "refrigerator": (120, 206, 232),
    "whiteboard": (232, 236, 242),
    "printer": (132, 148, 216),
    "sink": (96, 198, 224),
    "toilet": (156, 212, 228),
    "counter": (192, 144, 108),
    "person": (255, 64, 112),
    "bicycle": (255, 160, 64),
    "furniture": (168, 156, 142),
}


def semantic_rgb(label: str) -> tuple[int, int, int]:
    canon = canonicalize_label(label)
    if canon in CURATED_SEMANTIC_RGB:
        return CURATED_SEMANTIC_RGB[canon]
    return label_to_rgb(canon)


def panoptic_rgb(label: str, inst_id: int) -> tuple[int, int, int]:
    """Muted architectural color for Stuff (`inst_id == 0`), golden-angle distinct HSV for Things."""
    if inst_id == 0:
        r, g, b = semantic_rgb(label)
        # Soften background surfaces so foreground Thing instances stand out clearly
        return (int(r * 0.56 + 24), int(g * 0.56 + 26), int(b * 0.56 + 30))
    idx = abs(int(inst_id))
    hue = (idx * 0.618033988749895) % 1.0
    sat = 0.78 if (idx % 2 == 0) else 0.88
    val = 0.96 if (idx % 3 != 0) else 0.86
    rf, gf, bf = colorsys.hsv_to_rgb(hue, sat, val)
    return (int(round(rf * 255)), int(round(gf * 255)), int(round(bf * 255)))


def pack_voxel_keys_64(pts: np.ndarray, voxel_size_m: float) -> np.ndarray:
    """Pack metric XYZ coordinates into collision-free 63-bit integer keys (+/- 30 km range @ 3cm)."""
    inv = 1.0 / float(voxel_size_m)
    bias = np.int64(1 << 20)
    mask = np.int64((1 << 21) - 1)
    ix = (np.floor(pts[:, 0] * inv).astype(np.int64) + bias) & mask
    iy = (np.floor(pts[:, 1] * inv).astype(np.int64) + bias) & mask
    iz = (np.floor(pts[:, 2] * inv).astype(np.int64) + bias) & mask
    return (ix << np.int64(42)) | (iy << np.int64(21)) | iz


@dataclass
class PanopticMapConfig:
    voxel_size_m: float = 0.03
    smooth_knn: int = 9
    smooth_radius_m: float = 0.12
    thing_dbscan_eps_m: float = 0.14
    thing_min_samples: int = 8
    thing_min_points: int = 24
    thing_min_conf: float = 0.22
    generic_min_points: int = 65
    generic_min_conf: float = 0.42
    feat_sim_thresh: float = 0.52
    snap_radius_m: float = 0.08
    landmark_dbscan_eps_m: float = 0.22
    landmark_min_samples: int = 10
    landmark_min_points: int = 32
    exclude_dynamic_from_graph: bool = True
    standoff_distance_m: float = 0.70
    ema_alpha: float = 0.45
    max_voxels: int = 0  # <= 0 means unlimited (offline); > 0 bounds online RAM on Orin


def _feature_aware_dbscan(
    pts: np.ndarray,
    feats: np.ndarray | None,
    eps: float,
    min_samples: int,
    feat_sim_thresh: float,
    use_gpu: bool | None = None,
) -> np.ndarray:
    """GPU Triton (for >= 256 pts) or CPU KDTree DBSCAN gated by feature cosine similarity."""
    n = len(pts)
    labels = np.full(n, -1, dtype=np.int32)
    if n < min_samples:
        return labels

    from .gpu_accel import gpu_feature_aware_dbscan, triton_cuda_available

    run_gpu = triton_cuda_available() if use_gpu is None else (bool(use_gpu) and triton_cuda_available())
    if run_gpu and (n >= 256 or use_gpu is True):
        return gpu_feature_aware_dbscan(
            pts,
            feats,
            eps=float(eps),
            min_samples=int(min_samples),
            feat_sim_thresh=float(feat_sim_thresh),
        )

    tree = cKDTree(pts)
    raw_nbrs = tree.query_ball_point(pts, r=float(eps), workers=2)

    use_feat = feats is not None and len(feats) == n and feat_sim_thresh > 0.0
    if use_feat:
        f32 = feats.astype(np.float32, copy=False)
        filtered_nbrs: list[list[int]] = []
        for i in range(n):
            nb = raw_nbrs[i]
            if len(nb) <= 1:
                filtered_nbrs.append(nb)
                continue
            nb_arr = np.asarray(nb, dtype=np.int32)
            sims = f32[nb_arr] @ f32[i]
            # Very close geometric neighbors (< 0.45 * eps) bypass strict feature gate
            d2 = np.sum((pts[nb_arr] - pts[i]) ** 2, axis=1)
            keep = (sims >= feat_sim_thresh) | (d2 <= (0.45 * eps) ** 2)
            filtered_nbrs.append(nb_arr[keep].tolist())
        nbrs_list = filtered_nbrs
    else:
        nbrs_list = raw_nbrs

    visited = np.zeros(n, dtype=bool)
    cid = 0
    for i in range(n):
        if visited[i]:
            continue
        visited[i] = True
        nb = nbrs_list[i]
        if len(nb) < min_samples:
            continue
        labels[i] = cid
        q = deque(nb)
        while q:
            j = q.popleft()
            if not visited[j]:
                visited[j] = True
                j_nb = nbrs_list[j]
                if len(j_nb) >= min_samples:
                    q.extend(j_nb)
            if labels[j] == -1:
                labels[j] = cid
        cid += 1
    return labels


class DensePanopticVoxelMap:
    """Global 3D dense panoptic voxel map supporting batch and incremental multi-scan fusion."""

    def __init__(self, cfg: PanopticMapConfig | None = None) -> None:
        self.cfg = cfg or PanopticMapConfig()
        self._canon_vocab: list[str] = []
        self._canon_to_id: dict[str, int] = {}

        # Sorted/indexed voxel arrays (rebuilt cleanly on batch/incremental updates)
        self.voxel_keys = np.empty(0, dtype=np.int64)
        self.voxel_xyz = np.empty((0, 3), dtype=np.float32)
        self.voxel_rgb = np.empty((0, 3), dtype=np.uint8)
        self.voxel_has_rgb = np.empty(0, dtype=bool)
        self.voxel_sem_id = np.empty(0, dtype=np.int32)
        self.voxel_raw_label_idx = np.empty(0, dtype=np.int32)
        self.voxel_conf = np.empty(0, dtype=np.float32)
        self.voxel_obs = np.empty(0, dtype=np.uint16)
        self.voxel_feat: np.ndarray | None = None
        self.voxel_inst_id = np.empty(0, dtype=np.int32)
        self._raw_vocab: tuple[str, ...] = ()

    @property
    def canonical_classes(self) -> tuple[str, ...]:
        return tuple(self._canon_vocab)

    @property
    def num_voxels(self) -> int:
        return int(len(self.voxel_keys))

    def _ensure_canonical_ids(self, raw_class_names: tuple[str, ...]) -> np.ndarray:
        """Map raw model `sem_id` indices onto compact canonical class indices."""
        lut = np.empty(len(raw_class_names), dtype=np.int32)
        for i, raw_name in enumerate(raw_class_names):
            canon = canonicalize_label(raw_name)
            cid = self._canon_to_id.get(canon)
            if cid is None:
                cid = len(self._canon_vocab)
                self._canon_to_id[canon] = cid
                self._canon_vocab.append(canon)
            lut[i] = cid
        self._raw_vocab = raw_class_names
        return lut

    def integrate_cloud(
        self,
        pts_xyz: np.ndarray,
        rgb_u8: np.ndarray | None,
        seg: PointCloudSegResult,
        center_xyz: np.ndarray | None = None,
    ) -> int:
        """Fuse a segmented 3D point cloud into the global voxel grid.

        Returns number of updated/inserted voxels.
        """
        pts = np.asarray(pts_xyz, dtype=np.float32)
        n = len(pts)
        if n == 0:
            return 0

        lut = self._ensure_canonical_ids(seg.class_names)
        pt_canon_ids = lut[seg.sem_ids]
        pt_scores = np.asarray(seg.sem_scores, dtype=np.float32)

        if rgb_u8 is None or rgb_u8.shape != (n, 3):
            rgb = np.full((n, 3), 150, dtype=np.uint8)
            has_rgb = np.zeros(n, dtype=bool)
        else:
            rgb = np.asarray(rgb_u8, dtype=np.uint8)
            has_rgb = np.any(rgb > 2, axis=1)

        keys = pack_voxel_keys_64(pts, self.cfg.voxel_size_m)
        # Sort by key once so duplicate points within the same voxel aggregate cleanly
        order = np.argsort(keys, kind="mergesort")
        s_keys = keys[order]
        u_keys, first_pos, counts = np.unique(s_keys, return_index=True, return_counts=True)
        m = len(u_keys)

        # Pick highest-confidence point per voxel for semantic label/feature, centroid for XYZ
        s_pts = pts[order]
        inv = np.repeat(np.arange(m, dtype=np.int64), counts)
        vox_xyz = np.zeros((m, 3), dtype=np.float64)
        np.add.at(vox_xyz, inv, s_pts)
        vox_xyz = (vox_xyz / counts[:, None]).astype(np.float32)

        # Within each voxel, choose the representative observation with highest confidence
        # (tie-broken by order) via segmented maximum trick
        s_scores = pt_scores[order]
        best_pos = first_pos.copy()
        multi = np.flatnonzero(counts > 1)
        for vi in multi:
            st = int(first_pos[vi])
            ed = st + int(counts[vi])
            best_pos[vi] = st + int(np.argmax(s_scores[st:ed]))

        rep_orig = order[best_pos]
        vox_rgb = rgb[rep_orig]
        vox_has_rgb = has_rgb[rep_orig]
        vox_sem = pt_canon_ids[rep_orig]
        vox_raw_idx = seg.sem_ids[rep_orig].astype(np.int32)
        vox_conf = pt_scores[rep_orig]
        vox_obs = np.minimum(counts, 65535).astype(np.uint16)
        vox_feat = seg.features[rep_orig].copy() if seg.features is not None else None

        if len(self.voxel_keys) == 0:
            self.voxel_keys = u_keys
            self.voxel_xyz = vox_xyz
            self.voxel_rgb = vox_rgb
            self.voxel_has_rgb = vox_has_rgb
            self.voxel_sem_id = vox_sem
            self.voxel_raw_label_idx = vox_raw_idx
            self.voxel_conf = vox_conf
            self.voxel_obs = vox_obs
            self.voxel_feat = vox_feat
            self.voxel_inst_id = np.zeros(m, dtype=np.int32)
            if self.cfg.max_voxels > 0 and len(self.voxel_keys) > self.cfg.max_voxels:
                self._evict_excess_voxels(center_xyz=center_xyz)
            return m

        # Incremental merge against existing sorted `self.voxel_keys`
        pos = np.searchsorted(self.voxel_keys, u_keys)
        in_bounds = pos < len(self.voxel_keys)
        exists = np.zeros(m, dtype=bool)
        exists[in_bounds] = self.voxel_keys[pos[in_bounds]] == u_keys[in_bounds]

        if np.any(exists):
            dst = pos[exists]
            alpha = self.cfg.ema_alpha
            self.voxel_xyz[dst] = (1.0 - alpha) * self.voxel_xyz[dst] + alpha * vox_xyz[exists]

            # Upgrade RGB when new scan carries camera color or old voxel had none
            upd_rgb = vox_has_rgb[exists] | (~self.voxel_has_rgb[dst])
            dst_rgb = dst[upd_rgb]
            self.voxel_rgb[dst_rgb] = vox_rgb[exists][upd_rgb]
            self.voxel_has_rgb[dst_rgb] = vox_has_rgb[exists][upd_rgb]

            same_cls = self.voxel_sem_id[dst] == vox_sem[exists]
            # Same class reinforces confidence; different class competes via confidence margin
            old_c = self.voxel_conf[dst]
            new_c = vox_conf[exists]
            boosted = 1.0 - (1.0 - old_c) * (1.0 - 0.55 * new_c)
            decayed = old_c * (1.0 - alpha)
            switch = (~same_cls) & (new_c > decayed)

            self.voxel_conf[dst] = np.where(same_cls, boosted, np.where(switch, new_c, decayed))
            sw_dst = dst[switch]
            if len(sw_dst) > 0:
                self.voxel_sem_id[sw_dst] = vox_sem[exists][switch]
                self.voxel_raw_label_idx[sw_dst] = vox_raw_idx[exists][switch]

            self.voxel_obs[dst] = np.minimum(
                65535, self.voxel_obs[dst].astype(np.int32) + vox_obs[exists].astype(np.int32)
            ).astype(np.uint16)

            if self.voxel_feat is not None and vox_feat is not None and self.voxel_feat.shape[1] == vox_feat.shape[1]:
                f_comb = (
                    (1.0 - alpha) * self.voxel_feat[dst].astype(np.float32)
                    + alpha * vox_feat[exists].astype(np.float32)
                )
                f_norm = np.linalg.norm(f_comb, axis=-1, keepdims=True)
                self.voxel_feat[dst] = (f_comb / np.maximum(f_norm, 1e-6)).astype(np.float16)

        new_mask = ~exists
        if np.any(new_mask):
            self.voxel_keys = np.concatenate([self.voxel_keys, u_keys[new_mask]])
            self.voxel_xyz = np.concatenate([self.voxel_xyz, vox_xyz[new_mask]], axis=0)
            self.voxel_rgb = np.concatenate([self.voxel_rgb, vox_rgb[new_mask]], axis=0)
            self.voxel_has_rgb = np.concatenate([self.voxel_has_rgb, vox_has_rgb[new_mask]])
            self.voxel_sem_id = np.concatenate([self.voxel_sem_id, vox_sem[new_mask]])
            self.voxel_raw_label_idx = np.concatenate([self.voxel_raw_label_idx, vox_raw_idx[new_mask]])
            self.voxel_conf = np.concatenate([self.voxel_conf, vox_conf[new_mask]])
            self.voxel_obs = np.concatenate([self.voxel_obs, vox_obs[new_mask]])
            self.voxel_inst_id = np.concatenate(
                [self.voxel_inst_id, np.zeros(int(np.sum(new_mask)), dtype=np.int32)]
            )
            if self.voxel_feat is not None and vox_feat is not None:
                if self.voxel_feat.shape[1] == vox_feat.shape[1]:
                    self.voxel_feat = np.concatenate([self.voxel_feat, vox_feat[new_mask]], axis=0)
                else:
                    self.voxel_feat = None
            elif self.voxel_feat is not None and vox_feat is None:
                pad_feat = np.zeros(
                    (int(np.sum(new_mask)), self.voxel_feat.shape[1]),
                    dtype=self.voxel_feat.dtype,
                )
                self.voxel_feat = np.concatenate([self.voxel_feat, pad_feat], axis=0)

            re_ord = np.argsort(self.voxel_keys, kind="mergesort")
            self.voxel_keys = self.voxel_keys[re_ord]
            self.voxel_xyz = self.voxel_xyz[re_ord]
            self.voxel_rgb = self.voxel_rgb[re_ord]
            self.voxel_has_rgb = self.voxel_has_rgb[re_ord]
            self.voxel_sem_id = self.voxel_sem_id[re_ord]
            self.voxel_raw_label_idx = self.voxel_raw_label_idx[re_ord]
            self.voxel_conf = self.voxel_conf[re_ord]
            self.voxel_obs = self.voxel_obs[re_ord]
            self.voxel_inst_id = self.voxel_inst_id[re_ord]
            if self.voxel_feat is not None:
                self.voxel_feat = self.voxel_feat[re_ord]

        if self.cfg.max_voxels > 0 and len(self.voxel_keys) > self.cfg.max_voxels:
            self._evict_excess_voxels(center_xyz=center_xyz)

        return m

    def _evict_excess_voxels(self, center_xyz: np.ndarray | None = None) -> None:
        """Retain the closest (or highest-observation) `max_voxels` while preserving sorted keys."""
        cap = int(self.cfg.max_voxels)
        n = len(self.voxel_keys)
        if cap <= 0 or n <= cap:
            return
        if center_xyz is not None:
            c = np.asarray(center_xyz, dtype=np.float32).reshape(1, 3)
            d2 = np.sum((self.voxel_xyz - c) ** 2, axis=1)
            keep = np.sort(np.argpartition(d2, cap)[:cap])
        else:
            keep = np.sort(np.argpartition(-self.voxel_obs.astype(np.int32), cap)[:cap])
        self.voxel_keys = self.voxel_keys[keep]
        self.voxel_xyz = self.voxel_xyz[keep]
        self.voxel_rgb = self.voxel_rgb[keep]
        self.voxel_has_rgb = self.voxel_has_rgb[keep]
        self.voxel_sem_id = self.voxel_sem_id[keep]
        self.voxel_raw_label_idx = self.voxel_raw_label_idx[keep]
        self.voxel_conf = self.voxel_conf[keep]
        self.voxel_obs = self.voxel_obs[keep]
        self.voxel_inst_id = self.voxel_inst_id[keep]
        if self.voxel_feat is not None:
            self.voxel_feat = self.voxel_feat[keep]

    def _smooth_voxel_semantics(self, use_gpu: bool | None = None) -> None:
        """Confidence-weighted local 3D majority filter removing isolated 1-2 voxel speckles."""
        v = self.num_voxels
        k = int(self.cfg.smooth_knn)
        if v < k or k <= 1 or len(self._canon_vocab) <= 1:
            return

        from .gpu_accel import gpu_smooth_voxel_semantics, triton_cuda_available

        run_gpu = triton_cuda_available() if use_gpu is None else (bool(use_gpu) and triton_cuda_available())
        if run_gpu and (v >= 256 or use_gpu is True):
            self.voxel_sem_id = gpu_smooth_voxel_semantics(
                self.voxel_xyz,
                self.voxel_sem_id,
                self.voxel_conf,
                k=min(k, v),
                radius_m=float(self.cfg.smooth_radius_m),
            )
            return

        tree = cKDTree(self.voxel_xyz)
        dists, nbrs = tree.query(
            self.voxel_xyz,
            k=min(k, v),
            distance_upper_bound=float(self.cfg.smooth_radius_m),
            workers=2,
        )
        valid = np.isfinite(dists) & (nbrs < v)
        safe_nbrs = np.where(valid, nbrs, 0)
        nbr_sem = self.voxel_sem_id[safe_nbrs]
        nbr_w = np.where(valid, self.voxel_conf[safe_nbrs], 0.0)
        # Center point gets slight self-prior so crisp edges don't erode unnecessarily
        nbr_w[:, 0] *= 1.35

        # Fast vectorized voting: test each point's neighbor candidates (at most K per row)
        best_sem = self.voxel_sem_id.copy()
        best_w = np.zeros(v, dtype=np.float32)
        for col in range(nbr_sem.shape[1]):
            cand = nbr_sem[:, col]
            match = nbr_sem == cand[:, None]
            score = np.sum(nbr_w * match, axis=1)
            improve = valid[:, col] & (score > best_w)
            best_w[improve] = score[improve]
            best_sem[improve] = cand[improve]

        changed = best_sem != self.voxel_sem_id
        if np.any(changed):
            self.voxel_sem_id[changed] = best_sem[changed]

    def build_panoptic_and_scene_graph(
        self,
        source_meta: dict[str, Any] | None = None,
        smooth: bool = True,
    ) -> SemanticSceneGraph:
        """Segment global voxels into Stuff + Thing instances + Landmarks and build SceneGraph."""
        v = self.num_voxels
        if v == 0:
            return SemanticSceneGraph(frame_id="map", source=source_meta or {})

        if smooth:
            self._smooth_voxel_semantics()

        self.voxel_inst_id = np.zeros(v, dtype=np.int32)
        objects: list[SemanticObject] = []
        structures: list[SemanticStructure] = []

        next_obj_id = 1
        next_struct_id = 1

        # 1. Stuff continuous surfaces (`floor`, `wall`, `ceiling`, ...): inst_id = 0, full dense cloud!
        for cid, label in enumerate(self._canon_vocab):
            if label not in STUFF_LABELS or label == "structure":
                continue
            mask = self.voxel_sem_id == cid
            cnt = int(np.sum(mask))
            if cnt < self.cfg.landmark_min_points:
                continue
            pts_s = self.voxel_xyz[mask].astype(np.float64)
            structures.append(
                SemanticStructure(
                    id=f"struct_{next_struct_id:04d}",
                    label=label,
                    centroid=np.mean(pts_s, axis=0),
                    aabb=fit_aabb(pts_s),
                    observations=int(np.max(self.voxel_obs[mask])),
                    confidence=float(np.mean(self.voxel_conf[mask])),
                    points_map=pts_s,
                )
            )
            next_struct_id += 1

        # 2. Discrete architectural landmarks (`door`, `window`, `stairs`, `pillar`): negative inst_id
        for cid, label in enumerate(self._canon_vocab):
            if label not in STRUCTURE_LANDMARK_LABELS:
                continue
            idx = np.flatnonzero(self.voxel_sem_id == cid)
            if len(idx) < self.cfg.landmark_min_points:
                continue
            c_labels = _feature_aware_dbscan(
                self.voxel_xyz[idx],
                None,
                eps=self.cfg.landmark_dbscan_eps_m,
                min_samples=self.cfg.landmark_min_samples,
                feat_sim_thresh=0.0,
            )
            for cl in np.unique(c_labels):
                if cl < 0:
                    continue
                mem = idx[c_labels == cl]
                if len(mem) < self.cfg.landmark_min_points:
                    continue
                pts_m = self.voxel_xyz[mem].astype(np.float64)
                self.voxel_inst_id[mem] = -next_struct_id
                structures.append(
                    SemanticStructure(
                        id=f"struct_{next_struct_id:04d}",
                        label=label,
                        centroid=np.mean(pts_m, axis=0),
                        aabb=fit_aabb(pts_m),
                        observations=max(2, int(np.percentile(self.voxel_obs[mem], 75))),
                        confidence=float(np.mean(self.voxel_conf[mem])),
                        points_map=pts_m,
                    )
                )
                next_struct_id += 1

        # 3. Foreground `Thing` object instances (`inst_id >= 1`)
        for cid, label in enumerate(self._canon_vocab):
            if label in STUFF_LABELS or label in STRUCTURE_LANDMARK_LABELS:
                continue
            if label in DYNAMIC_LABELS and self.cfg.exclude_dynamic_from_graph:
                continue

            is_generic = label in GENERIC_OBJECT_LABELS
            min_pts = self.cfg.generic_min_points if is_generic else self.cfg.thing_min_points
            min_conf = self.cfg.generic_min_conf if is_generic else self.cfg.thing_min_conf

            idx = np.flatnonzero(self.voxel_sem_id == cid)
            if len(idx) < min_pts:
                continue

            feats_sub = self.voxel_feat[idx] if self.voxel_feat is not None else None
            c_labels = _feature_aware_dbscan(
                self.voxel_xyz[idx],
                feats_sub,
                eps=self.cfg.thing_dbscan_eps_m,
                min_samples=self.cfg.thing_min_samples,
                feat_sim_thresh=self.cfg.feat_sim_thresh,
            )

            for cl in np.unique(c_labels):
                if cl < 0:
                    continue
                mem = idx[c_labels == cl]
                if len(mem) < min_pts:
                    continue
                mean_conf = float(np.mean(self.voxel_conf[mem]))
                if mean_conf < min_conf:
                    continue

                inst_num = next_obj_id
                next_obj_id += 1
                self.voxel_inst_id[mem] = inst_num

                pts_m = self.voxel_xyz[mem].astype(np.float64)
                aabb = fit_aabb(pts_m)
                yaw_obb = fit_yaw_obb(pts_m)
                centroid = np.mean(pts_m, axis=0)
                standoff = compute_nav_standoff_pose(
                    aabb, centroid, standoff_m=self.cfg.standoff_distance_m
                )

                # Build top_labels preserving fine-grained ScanNet200 sub-labels (e.g. "office chair")
                top_labels: list[dict[str, Any]] = [{"label": label, "score": round(mean_conf, 4)}]
                if len(self._raw_vocab) > 0:
                    raw_ids = self.voxel_raw_label_idx[mem]
                    u_raw, c_raw = np.unique(raw_ids, return_counts=True)
                    total_m = float(len(mem))
                    for r_ord in np.argsort(-c_raw)[:3]:
                        r_idx = int(u_raw[r_ord])
                        if 0 <= r_idx < len(self._raw_vocab):
                            r_name = self._raw_vocab[r_idx]
                            if r_name != label and all(t["label"] != r_name for t in top_labels):
                                top_labels.append(
                                    {"label": r_name, "score": round(float(c_raw[r_ord]) / total_m, 4)}
                                )

                objects.append(
                    SemanticObject(
                        id=f"obj_{inst_num:04d}",
                        label=label,
                        category_group="object",
                        top_labels=top_labels[:3],
                        status="confirmed",
                        observations=max(2, int(np.percentile(self.voxel_obs[mem], 75))),
                        confidence=mean_conf,
                        centroid=centroid,
                        aabb=aabb,
                        yaw_obb=yaw_obb,
                        nav_standoff_pose=standoff,
                        points_map=pts_m,
                    )
                )

        # 4. Snap nearby unassigned generic/noisy object voxels within `snap_radius_m` to Thing instances
        assigned_thing = np.flatnonzero(self.voxel_inst_id > 0)
        unassigned_fg = np.flatnonzero(
            (self.voxel_inst_id == 0)
            & np.isin(
                self.voxel_sem_id,
                [
                    i
                    for i, lbl in enumerate(self._canon_vocab)
                    if lbl not in STUFF_LABELS
                    and lbl not in STRUCTURE_LANDMARK_LABELS
                    and not (self.cfg.exclude_dynamic_from_graph and lbl in DYNAMIC_LABELS)
                ],
            )
        )
        if len(assigned_thing) > 0 and len(unassigned_fg) > 0 and self.cfg.snap_radius_m > 0.0:
            from .gpu_accel import cuda_available, gpu_radius_1nn

            if cuda_available() and (len(assigned_thing) + len(unassigned_fg)) >= 512:
                dist, nn = gpu_radius_1nn(
                    self.voxel_xyz[assigned_thing],
                    self.voxel_xyz[unassigned_fg],
                    float(self.cfg.snap_radius_m),
                )
                ok = np.isfinite(dist) & (nn >= 0)
            else:
                atree = cKDTree(self.voxel_xyz[assigned_thing])
                dist, nn = atree.query(
                    self.voxel_xyz[unassigned_fg],
                    k=1,
                    distance_upper_bound=float(self.cfg.snap_radius_m),
                    workers=2,
                )
                ok = np.isfinite(dist)
            if np.any(ok):
                src_v = assigned_thing[nn[ok]]
                dst_v = unassigned_fg[ok]
                self.voxel_inst_id[dst_v] = self.voxel_inst_id[src_v]
                self.voxel_sem_id[dst_v] = self.voxel_sem_id[src_v]

        edges = build_spatial_edges(objects, structures)
        return SemanticSceneGraph(
            frame_id="map",
            source=source_meta or {},
            objects=objects,
            structures=structures,
            regions=[],
            edges=edges,
        )

    def lookup_points(self, pts_xyz: np.ndarray) -> tuple[np.ndarray, np.ndarray, np.ndarray]:
        """Map voxel `(sem_id, sem_conf, inst_id)` onto arbitrary query points (100% coverage)."""
        pts = np.asarray(pts_xyz, dtype=np.float32)
        n = len(pts)
        if n == 0 or self.num_voxels == 0:
            return (
                np.zeros(n, dtype=np.int32),
                np.zeros(n, dtype=np.float32),
                np.zeros(n, dtype=np.int32),
            )

        keys = pack_voxel_keys_64(pts, self.cfg.voxel_size_m)
        pos = np.searchsorted(self.voxel_keys, keys)
        in_b = pos < self.num_voxels
        exact = np.zeros(n, dtype=bool)
        exact[in_b] = self.voxel_keys[pos[in_b]] == keys[in_b]

        sem_out = np.zeros(n, dtype=np.int32)
        conf_out = np.zeros(n, dtype=np.float32)
        inst_out = np.zeros(n, dtype=np.int32)

        if np.any(exact):
            matched_v = pos[exact]
            sem_out[exact] = self.voxel_sem_id[matched_v]
            conf_out[exact] = self.voxel_conf[matched_v]
            inst_out[exact] = self.voxel_inst_id[matched_v]

        miss = ~exact
        if np.any(miss):
            from .gpu_accel import cuda_available, gpu_knn1

            if cuda_available() and self.num_voxels >= 512 and int(np.sum(miss)) >= 64:
                nn = gpu_knn1(
                    self.voxel_xyz,
                    pts[miss],
                    hint_radius_m=max(0.15, 4.0 * float(self.cfg.voxel_size_m)),
                )
            else:
                _, nn = cKDTree(self.voxel_xyz).query(pts[miss], k=1, workers=2)
            sem_out[miss] = self.voxel_sem_id[nn]
            conf_out[miss] = self.voxel_conf[nn]
            inst_out[miss] = self.voxel_inst_id[nn]

        return sem_out, conf_out, inst_out

    def colorize_voxels(self, mode: str = "semantic") -> tuple[np.ndarray, np.ndarray]:
        """Return `(N, 3) float32 XYZ` and `(N, 3) uint8 RGB` for `rgb`, `semantic`, or `panoptic`."""
        v = self.num_voxels
        if v == 0:
            return np.empty((0, 3), dtype=np.float32), np.empty((0, 3), dtype=np.uint8)
        if mode == "rgb":
            return self.voxel_xyz.copy(), self.voxel_rgb.copy()

        lut_sem = np.array([semantic_rgb(lbl) for lbl in self._canon_vocab], dtype=np.uint8)
        if mode == "semantic":
            return self.voxel_xyz.copy(), lut_sem[self.voxel_sem_id]

        # Panoptic: Stuff (`inst_id == 0`) gets softened semantic palette; instances get golden-angle HSV
        rgb_pan = np.empty((v, 3), dtype=np.uint8)
        stuff_lut = np.array([panoptic_rgb(lbl, 0) for lbl in self._canon_vocab], dtype=np.uint8)
        is_stuff = self.voxel_inst_id == 0
        rgb_pan[is_stuff] = stuff_lut[self.voxel_sem_id[is_stuff]]

        inst_mask = ~is_stuff
        if np.any(inst_mask):
            u_inst = np.unique(self.voxel_inst_id[inst_mask])
            for iid in u_inst:
                rows = self.voxel_inst_id == iid
                rgb_pan[rows] = panoptic_rgb("", int(iid))
        return self.voxel_xyz.copy(), rgb_pan

    def save_panoptic_outputs(
        self,
        out_dir: str | Path,
        scene_graph: SemanticSceneGraph,
        dense_pts_xyz: np.ndarray | None = None,
    ) -> Path:
        """Persist full-scene `semantic_cloud.pcd`, `panoptic_cloud.pcd`, `panoptic_labels.npz`,
        and `semantic_map.json` (+ `embeddings.npy` & `crops/`)."""
        out = Path(out_dir)
        out.mkdir(parents=True, exist_ok=True)

        # Save scene graph JSON + crops + embeddings first
        json_path = scene_graph.save(out)

        # Export full-scene 100% dense semantic & panoptic point clouds (overwriting sparse object-only PCD)
        if dense_pts_xyz is not None and len(dense_pts_xyz) > 0:
            pts_export = np.asarray(dense_pts_xyz, dtype=np.float32)
            sem_ids, confs, inst_ids = self.lookup_points(pts_export)
        else:
            pts_export = self.voxel_xyz
            sem_ids = self.voxel_sem_id
            confs = self.voxel_conf
            inst_ids = self.voxel_inst_id

        lut_sem = np.array([semantic_rgb(lbl) for lbl in self._canon_vocab], dtype=np.uint8)
        sem_rgb = lut_sem[sem_ids] if len(pts_export) > 0 else np.empty((0, 3), dtype=np.uint8)
        write_pcd_xyzrgb(out / "semantic_cloud.pcd", pts_export, sem_rgb)

        stuff_lut = np.array([panoptic_rgb(lbl, 0) for lbl in self._canon_vocab], dtype=np.uint8)
        pan_rgb = np.empty((len(pts_export), 3), dtype=np.uint8)
        if len(pts_export) > 0:
            is_stuff = inst_ids == 0
            pan_rgb[is_stuff] = stuff_lut[sem_ids[is_stuff]]
            inst_mask = ~is_stuff
            if np.any(inst_mask):
                for iid in np.unique(inst_ids[inst_mask]):
                    pan_rgb[inst_ids == iid] = panoptic_rgb("", int(iid))
        write_pcd_xyzrgb(out / "panoptic_cloud.pcd", pts_export, pan_rgb)

        np.savez_compressed(
            out / "panoptic_labels.npz",
            xyz=pts_export.astype(np.float32),
            sem_id=sem_ids.astype(np.int16),
            inst_id=inst_ids.astype(np.int32),
            conf=confs.astype(np.float16),
            class_names=np.array(self._canon_vocab, dtype="<U32"),
        )
        return json_path


def attach_colmap_crops_to_objects(
    objects: list[SemanticObject],
    colmap_dir: str | Path,
    calib: CameraCalibration,
    global_pts_odom: np.ndarray,
    max_keyframes: int = 80,
    use_gpu: bool | None = None,
) -> int:
    """Project 3D `SemanticObject` instances into COLMAP keyframes with Z-buffer occlusion checks
    and extract the clearest unoccluded RGB crop (`obj.crop_image`) for each visible object."""
    from .gpu_accel import cuda_available, gpu_select_best_colmap_crops
    from ..offline.colmap_adapter import parse_colmap_images_txt

    cdir = Path(colmap_dir)
    images_txt = cdir / "sparse" / "0" / "images.txt"
    images_dir = cdir / "images"
    if not objects or not images_txt.is_file() or not images_dir.is_dir():
        return 0

    entries = parse_colmap_images_txt(images_txt)
    if not entries:
        return 0
    if len(entries) > max_keyframes:
        step = max(1, len(entries) // max_keyframes)
        entries = entries[::step]

    # Pre-subsample global cloud to ~5cm for fast Z-buffer occlusion checks per frame
    if len(global_pts_odom) > 120_000:
        step_p = max(1, len(global_pts_odom) // 120_000)
        zbuf_pts = global_pts_odom[::step_p].astype(np.float64)
    else:
        zbuf_pts = global_pts_odom.astype(np.float64)

    run_gpu = cuda_available() if use_gpu is None else (bool(use_gpu) and cuda_available())
    if run_gpu:
        best_meta = gpu_select_best_colmap_crops(objects, entries, images_dir, calib, zbuf_pts)
    else:
        best_scores = np.full(len(objects), -1.0, dtype=np.float64)
        best_meta = [None] * len(objects)
        obj_centroids = np.array([o.centroid for o in objects], dtype=np.float64)

        for _img_id, img_name, T_cam_odom in entries:
            img_path = images_dir / img_name
            if not img_path.is_file():
                continue
            cam_origin = T_cam_odom.inverse().t
            dists_c = np.linalg.norm(obj_centroids - cam_origin[None, :], axis=1)
            cand_obj_indices = np.flatnonzero((dists_c >= 0.45) & (dists_c <= 8.5))
            if len(cand_obj_indices) == 0:
                continue

            # Build coarse Z-buffer for local points around camera
            local_mask = np.sum((zbuf_pts - cam_origin[None, :]) ** 2, axis=1) <= 9.0 * 9.0
            u_bg, v_bg, z_bg, _ = calib.project_points(
                zbuf_pts[local_mask], T_cam_odom, min_depth=0.4, max_depth=9.0
            )
            cell_px = 8
            gw = (calib.width + cell_px - 1) // cell_px
            gh = (calib.height + cell_px - 1) // cell_px
            min_z_grid = np.full(gw * gh, np.inf, dtype=np.float32)
            if len(z_bg) > 0:
                cid_bg = np.clip((v_bg.astype(np.int32)) // cell_px, 0, gh - 1) * gw + np.clip(
                    (u_bg.astype(np.int32)) // cell_px, 0, gw - 1
                )
                np.minimum.at(min_z_grid, cid_bg, z_bg)

            for oi in cand_obj_indices:
                obj = objects[int(oi)]
                pts_o = obj.points_map
                if pts_o is None or len(pts_o) < 8:
                    continue
                if len(pts_o) > 400:
                    pts_o = pts_o[:: max(1, len(pts_o) // 400)]
                u, v, z, _ = calib.project_points(pts_o, T_cam_odom, min_depth=0.45, max_depth=8.5)
                if len(z) < 6:
                    continue

                cid = np.clip((v.astype(np.int32)) // cell_px, 0, gh - 1) * gw + np.clip(
                    (u.astype(np.int32)) // cell_px, 0, gw - 1
                )
                vis = z <= (min_z_grid[cid] + 0.22)
                vis_ratio = float(np.mean(vis))
                if vis_ratio < 0.35:
                    continue

                u_v, v_v = u[vis], v[vis]
                x1, y1 = int(np.floor(u_v.min())) - 10, int(np.floor(v_v.min())) - 10
                x2, y2 = int(np.ceil(u_v.max())) + 10, int(np.ceil(v_v.max())) + 10
                x1, y1 = max(0, x1), max(0, y1)
                x2, y2 = min(calib.width, x2), min(calib.height, y2)
                bw, bh = x2 - x1, y2 - y1
                if bw < 20 or bh < 20:
                    continue

                area_norm = float(bw * bh) / float(calib.width * calib.height)
                if area_norm > 0.70:
                    continue
                cx_n = 0.5 * (x1 + x2) / float(calib.width)
                cy_n = 0.5 * (y1 + y2) / float(calib.height)
                center_bonus = max(0.25, 1.0 - np.hypot(cx_n - 0.5, cy_n - 0.5))
                quality = vis_ratio * np.sqrt(area_norm) * center_bonus
                if quality > best_scores[oi]:
                    best_scores[oi] = quality
                    best_meta[int(oi)] = (img_path, (x1, y1, x2, y2))

    # Load each selected image at most once
    by_img: dict[Path, list[tuple[int, tuple[int, int, int, int]]]] = {}
    for oi, meta in enumerate(best_meta):
        if meta is not None:
            by_img.setdefault(meta[0], []).append((oi, meta[1]))

    attached = 0
    for img_path, items in by_img.items():
        img = cv2.imread(str(img_path), cv2.IMREAD_COLOR)
        if img is None:
            continue
        if img.shape[1] != calib.width or img.shape[0] != calib.height:
            img = cv2.resize(img, (calib.width, calib.height), interpolation=cv2.INTER_LINEAR)
        for oi, (x1, y1, x2, y2) in items:
            crop = img[y1:y2, x1:x2].copy()
            if crop.size > 0:
                objects[oi].crop_image = crop
                attached += 1
    return attached

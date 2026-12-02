"""Multi-view 3D semantic object association, incremental fusion, and loop-closure reprojection."""

from __future__ import annotations

from dataclasses import dataclass, field
from typing import Any, Sequence

import numpy as np
from scipy.optimize import linear_sum_assignment

from .calibration import CameraCalibration, RigidTransform
from .clustering import AABB, ClusteringConfig, YawOBB, extract_instance_3d, fit_aabb, fit_yaw_obb, voxel_downsample
from .projector import ProjectionConfig, extract_masked_points
from .query import compute_nav_standoff_pose
from .scene_graph import SemanticObject, SemanticSceneGraph, SemanticStructure, build_spatial_edges
from ..perception.base import Detection2D


@dataclass
class TrackerConfig:
    match_dist_max_m: float = 1.50
    w_geo: float = 0.55
    w_sem: float = 0.45
    same_label_bonus: float = 0.15
    match_threshold: float = 0.45
    min_observations: int = 2
    voxel_size_m: float = 0.04
    max_points_per_object: int = 2000
    reproject_translation_m: float = 0.05
    reproject_yaw_deg: float = 1.0
    dedup_dist_m: float = 0.60
    dedup_iou_thresh: float = 0.25
    standoff_distance_m: float = 0.70


@dataclass
class _TrackedEntity:
    entity_id: str
    category_group: str                 # "object" | "structure"
    points_odom: np.ndarray             # (N, 3) float64 stored in odom frame for exact reprojection
    points_map: np.ndarray              # (N, 3) float64 cached in map frame
    centroid_map: np.ndarray
    aabb_map: AABB
    yaw_obb_map: YawOBB
    label_votes: dict[str, float] = field(default_factory=dict)
    observations: int = 1
    embedding: np.ndarray | None = None
    embedding_weight: float = 0.0
    best_crop_score: float = -1.0
    best_crop_image: np.ndarray | None = None
    last_seen_ns: int = 0

    @property
    def primary_label(self) -> str:
        if not self.label_votes:
            return "unknown"
        return max(self.label_votes.items(), key=lambda kv: kv[1])[0]

    @property
    def confidence(self) -> float:
        if not self.label_votes:
            return 0.0
        top_w = max(self.label_votes.values())
        return float(min(1.0, top_w / max(1, self.observations)))

    def top_labels(self, k: int = 3) -> list[dict[str, Any]]:
        total = max(sum(self.label_votes.values()), 1e-6)
        ranked = sorted(self.label_votes.items(), key=lambda kv: kv[1], reverse=True)[:k]
        return [{"label": lbl, "score": round(float(w / total), 4)} for lbl, w in ranked]

    def update_map_geometry(self, T_map_odom: RigidTransform) -> None:
        self.points_map = T_map_odom.transform_points(self.points_odom)
        self.centroid_map = np.mean(self.points_map, axis=0)
        self.aabb_map = fit_aabb(self.points_map)
        self.yaw_obb_map = fit_yaw_obb(self.points_map)


def _point_overlap_ratio(pts: np.ndarray, box: AABB, margin: float = 0.08) -> float:
    if pts.shape[0] == 0:
        return 0.0
    b = box.inflated(margin)
    inside = np.all((pts >= b.min_pt) & (pts <= b.max_pt), axis=1)
    return float(np.mean(inside))


def _crop_quality(det: Detection2D, img_w: int, img_h: int) -> float:
    x1, y1, x2, y2 = det.bbox_xyxy
    area_norm = max(0.0, (x2 - x1) * (y2 - y1)) / max(float(img_w * img_h), 1.0)
    cx = 0.5 * (x1 + x2) / max(float(img_w), 1.0)
    cy = 0.5 * (y1 + y2) / max(float(img_h), 1.0)
    center_bonus = max(0.2, 1.0 - np.hypot(cx - 0.5, cy - 0.5))
    return float(det.score * np.sqrt(max(area_norm, 1e-4)) * center_bonus)


def _extract_crop(image: np.ndarray | None, bbox_xyxy: np.ndarray, pad: int = 8) -> np.ndarray | None:
    if image is None or image.size == 0:
        return None
    h, w = image.shape[:2]
    x1 = max(0, int(np.floor(bbox_xyxy[0])) - pad)
    y1 = max(0, int(np.floor(bbox_xyxy[1])) - pad)
    x2 = min(w, int(np.ceil(bbox_xyxy[2])) + pad)
    y2 = min(h, int(np.ceil(bbox_xyxy[3])) + pad)
    if x2 <= x1 + 4 or y2 <= y1 + 4:
        return None
    return image[y1:y2, x1:x2].copy()


class SemanticObjectTracker:
    """Incremental 3D semantic object & structure tracker with loop-closure reprojection."""

    def __init__(
        self,
        calib: CameraCalibration,
        proj_cfg: ProjectionConfig | None = None,
        clust_cfg: ClusteringConfig | None = None,
        tracker_cfg: TrackerConfig | None = None,
    ) -> None:
        self.calib = calib
        self.proj_cfg = proj_cfg or ProjectionConfig()
        self.clust_cfg = clust_cfg or ClusteringConfig()
        self.cfg = tracker_cfg or TrackerConfig()

        self._entities: list[_TrackedEntity] = []
        self._next_obj_num = 1
        self._next_struct_num = 1
        self._last_T_map_odom = RigidTransform.identity()
        self.reprojection_count = 0
        self.processed_keyframes = 0

    def _should_reproject(self, T_map_odom: RigidTransform) -> bool:
        dt = float(np.linalg.norm(T_map_odom.t - self._last_T_map_odom.t))
        dyaw_deg = abs(
            float(
                np.degrees(
                    np.arctan2(
                        np.sin(T_map_odom.yaw_rad() - self._last_T_map_odom.yaw_rad()),
                        np.cos(T_map_odom.yaw_rad() - self._last_T_map_odom.yaw_rad()),
                    )
                )
            )
        )
        return dt >= self.cfg.reproject_translation_m or dyaw_deg >= self.cfg.reproject_yaw_deg

    def reproject_all(self, T_map_odom: RigidTransform) -> int:
        """Batch-reproject all tracked entities into the updated map frame and deduplicate."""
        for ent in self._entities:
            ent.update_map_geometry(T_map_odom)
        self._last_T_map_odom = T_map_odom
        self.reprojection_count += 1
        return self._deduplicate_entities(T_map_odom)

    def _deduplicate_entities(self, T_map_odom: RigidTransform) -> int:
        merged_count = 0
        i = 0
        while i < len(self._entities):
            a = self._entities[i]
            j = i + 1
            while j < len(self._entities):
                b = self._entities[j]
                if a.category_group != b.category_group:
                    j += 1
                    continue
                same_lbl = a.primary_label == b.primary_label
                dist = float(np.linalg.norm(a.centroid_map - b.centroid_map))
                iou = a.aabb_map.iou_3d(b.aabb_map)
                sem_sim = 0.0
                if a.embedding is not None and b.embedding is not None:
                    sem_sim = float(np.dot(a.embedding, b.embedding))

                should_merge = (
                    (same_lbl or sem_sim >= 0.80)
                    and (iou >= self.cfg.dedup_iou_thresh or dist <= self.cfg.dedup_dist_m)
                )
                if should_merge:
                    self._merge_entities(a, b, T_map_odom)
                    self._entities.pop(j)
                    merged_count += 1
                else:
                    j += 1
            i += 1
        return merged_count

    def _merge_entities(self, dst: _TrackedEntity, src: _TrackedEntity, T_map_odom: RigidTransform) -> None:
        merged_odom = np.concatenate([dst.points_odom, src.points_odom], axis=0)
        dst.points_odom = voxel_downsample(
            merged_odom,
            voxel_size=self.cfg.voxel_size_m,
            max_points=self.cfg.max_points_per_object,
        )
        dst.observations += src.observations
        for lbl, w in src.label_votes.items():
            dst.label_votes[lbl] = dst.label_votes.get(lbl, 0.0) + w
        if src.embedding is not None:
            if dst.embedding is None:
                dst.embedding = src.embedding.copy()
                dst.embedding_weight = src.embedding_weight
            else:
                comb = dst.embedding * dst.embedding_weight + src.embedding * src.embedding_weight
                norm = float(np.linalg.norm(comb))
                if norm > 1e-8:
                    dst.embedding = comb / norm
                dst.embedding_weight += src.embedding_weight
        if src.best_crop_score > dst.best_crop_score and src.best_crop_image is not None:
            dst.best_crop_score = src.best_crop_score
            dst.best_crop_image = src.best_crop_image
        dst.last_seen_ns = max(dst.last_seen_ns, src.last_seen_ns)
        dst.update_map_geometry(T_map_odom)

    def _pair_similarity(
        self,
        det: Detection2D,
        pts_map: np.ndarray,
        aabb_map: AABB,
        centroid_map: np.ndarray,
        ent: _TrackedEntity,
    ) -> float:
        if det.category_group != ent.category_group:
            return 0.0
        dist = float(np.linalg.norm(centroid_map - ent.centroid_map))
        if dist > self.cfg.match_dist_max_m:
            return 0.0

        iou = aabb_map.iou_3d(ent.aabb_map)
        ov1 = _point_overlap_ratio(pts_map, ent.aabb_map)
        ov2 = _point_overlap_ratio(ent.points_map, aabb_map)
        s_geo = max(iou, 0.5 * (ov1 + ov2))
        if s_geo <= 0.0:
            # Soft proximity fallback for narrow partial views of same object.
            s_geo = max(0.0, 1.0 - dist / self.cfg.match_dist_max_m) * 0.45

        if det.embedding is not None and ent.embedding is not None:
            cos = max(0.0, float(np.dot(det.embedding, ent.embedding)))
            bonus = self.cfg.same_label_bonus if det.label == ent.primary_label else 0.0
            s_sem = min(1.0, cos + bonus)
        else:
            s_sem = 1.0 if det.label == ent.primary_label else 0.0

        return self.cfg.w_geo * s_geo + self.cfg.w_sem * s_sem

    def update(
        self,
        stamp_ns: int,
        pts_odom: np.ndarray,
        T_odom_imu: RigidTransform,
        detections: Sequence[Detection2D],
        T_map_odom: RigidTransform | None = None,
        image_undistorted: np.ndarray | None = None,
        T_cam_odom_override: RigidTransform | None = None,
    ) -> dict[str, Any]:
        """Process one synchronized keyframe and update tracked 3D objects/structures."""
        if T_map_odom is None:
            T_map_odom = RigidTransform.identity()

        if self._entities and self._should_reproject(T_map_odom):
            self.reproject_all(T_map_odom)
        else:
            self._last_T_map_odom = T_map_odom

        self.processed_keyframes += 1

        # Separate dynamic classes from persistent static map entities.
        static_dets = [d for d in detections if d.category_group != "dynamic"]
        dynamic_count = len(detections) - len(static_dets)

        T_cam_odom = (
            T_cam_odom_override if T_cam_odom_override is not None else self.calib.T_cam_odom(T_odom_imu)
        )
        masked_list = extract_masked_points(pts_odom, T_cam_odom, self.calib, static_dets, self.proj_cfg)

        # Extract per-frame 3D instances in odom frame, then compute map-frame geometry for association.
        candidates: list[tuple[Detection2D, np.ndarray, np.ndarray, AABB, YawOBB, np.ndarray]] = []
        for mp in masked_list:
            inst_odom = extract_instance_3d(mp.points_world, mp.depths, mp.center_depth, self.clust_cfg)
            if inst_odom is None:
                continue
            pts_map = T_map_odom.transform_points(inst_odom.points)
            aabb_map = fit_aabb(pts_map)
            yaw_obb_map = fit_yaw_obb(pts_map)
            centroid_map = np.mean(pts_map, axis=0)
            candidates.append((mp.detection, inst_odom.points, pts_map, aabb_map, yaw_obb_map, centroid_map))

        matched_cand_idx: set[int] = set()
        if candidates and self._entities:
            n_c = len(candidates)
            n_e = len(self._entities)
            sim_mat = np.zeros((n_c, n_e), dtype=np.float64)
            for ci, (det, _pts_o, pts_m, aabb_m, _obb_m, cent_m) in enumerate(candidates):
                for ei, ent in enumerate(self._entities):
                    sim_mat[ci, ei] = self._pair_similarity(det, pts_m, aabb_m, cent_m, ent)

            row_ind, col_ind = linear_sum_assignment(-sim_mat)
            for ci, ei in zip(row_ind, col_ind):
                if sim_mat[ci, ei] < self.cfg.match_threshold:
                    continue
                matched_cand_idx.add(int(ci))
                det, pts_o, _pts_m, _aabb_m, _obb_m, _cent_m = candidates[ci]
                self._fuse_observation(self._entities[ei], det, pts_o, T_map_odom, stamp_ns, image_undistorted)

        # Spawn new entities for unmatched candidates.
        created = 0
        for ci, (det, pts_o, pts_m, aabb_m, obb_m, cent_m) in enumerate(candidates):
            if ci in matched_cand_idx:
                continue
            if det.category_group == "structure":
                eid = f"struct_{self._next_struct_num:04d}"
                self._next_struct_num += 1
            else:
                eid = f"obj_{self._next_obj_num:04d}"
                self._next_obj_num += 1

            emb = None
            emb_w = 0.0
            if det.embedding is not None:
                norm = float(np.linalg.norm(det.embedding))
                if norm > 1e-8:
                    emb = (det.embedding / norm).astype(np.float32)
                    emb_w = float(max(det.score, 0.1))

            crop_img = _extract_crop(image_undistorted, det.bbox_xyxy)
            crop_sc = _crop_quality(det, self.calib.width, self.calib.height) if crop_img is not None else -1.0

            self._entities.append(
                _TrackedEntity(
                    entity_id=eid,
                    category_group=det.category_group,
                    points_odom=pts_o,
                    points_map=pts_m,
                    centroid_map=cent_m,
                    aabb_map=aabb_m,
                    yaw_obb_map=obb_m,
                    label_votes={det.label: float(det.score)},
                    observations=1,
                    embedding=emb,
                    embedding_weight=emb_w,
                    best_crop_score=crop_sc,
                    best_crop_image=crop_img,
                    last_seen_ns=stamp_ns,
                )
            )
            created += 1

        return {
            "dynamic_filtered": dynamic_count,
            "instances_3d": len(candidates),
            "matched": len(matched_cand_idx),
            "created": created,
            "total_entities": len(self._entities),
        }

    def _fuse_observation(
        self,
        ent: _TrackedEntity,
        det: Detection2D,
        pts_odom: np.ndarray,
        T_map_odom: RigidTransform,
        stamp_ns: int,
        image_undistorted: np.ndarray | None,
    ) -> None:
        merged_odom = np.concatenate([ent.points_odom, pts_odom], axis=0)
        ent.points_odom = voxel_downsample(
            merged_odom,
            voxel_size=self.cfg.voxel_size_m,
            max_points=self.cfg.max_points_per_object,
        )
        ent.observations += 1
        ent.label_votes[det.label] = ent.label_votes.get(det.label, 0.0) + float(det.score)
        ent.last_seen_ns = max(ent.last_seen_ns, stamp_ns)

        if det.embedding is not None:
            norm = float(np.linalg.norm(det.embedding))
            if norm > 1e-8:
                e_new = (det.embedding / norm).astype(np.float32)
                w_new = float(max(det.score, 0.1))
                if ent.embedding is None:
                    ent.embedding = e_new
                    ent.embedding_weight = w_new
                else:
                    comb = ent.embedding * ent.embedding_weight + e_new * w_new
                    c_norm = float(np.linalg.norm(comb))
                    if c_norm > 1e-8:
                        ent.embedding = (comb / c_norm).astype(np.float32)
                    ent.embedding_weight += w_new

        crop_img = _extract_crop(image_undistorted, det.bbox_xyxy)
        if crop_img is not None:
            q = _crop_quality(det, self.calib.width, self.calib.height)
            if q > ent.best_crop_score:
                ent.best_crop_score = q
                ent.best_crop_image = crop_img

        ent.update_map_geometry(T_map_odom)

    def build_scene_graph(
        self,
        source: dict[str, Any] | None = None,
        include_tentative: bool = False,
        occupancy_grid: dict[str, Any] | None = None,
    ) -> SemanticSceneGraph:
        """Build a SemanticSceneGraph snapshot from tracked entities."""
        objects: list[SemanticObject] = []
        structures: list[SemanticStructure] = []

        for ent in self._entities:
            confirmed = ent.observations >= self.cfg.min_observations
            if not confirmed and not include_tentative:
                continue

            if ent.category_group == "structure":
                structures.append(
                    SemanticStructure(
                        id=ent.entity_id,
                        label=ent.primary_label,
                        centroid=ent.centroid_map.copy(),
                        aabb=ent.aabb_map,
                        observations=ent.observations,
                        confidence=ent.confidence,
                        points_map=ent.points_map.copy(),
                    )
                )
            else:
                standoff = compute_nav_standoff_pose(
                    ent.aabb_map,
                    ent.centroid_map,
                    occupancy_grid=occupancy_grid,
                    standoff_m=self.cfg.standoff_distance_m,
                )
                objects.append(
                    SemanticObject(
                        id=ent.entity_id,
                        label=ent.primary_label,
                        category_group=ent.category_group,
                        top_labels=ent.top_labels(3),
                        status="confirmed" if confirmed else "tentative",
                        observations=ent.observations,
                        confidence=ent.confidence,
                        centroid=ent.centroid_map.copy(),
                        aabb=ent.aabb_map,
                        yaw_obb=ent.yaw_obb_map,
                        nav_standoff_pose=standoff,
                        last_seen_ns=ent.last_seen_ns,
                        points_map=ent.points_map.copy(),
                        embedding=ent.embedding.copy() if ent.embedding is not None else None,
                        crop_image=ent.best_crop_image,
                    )
                )

        edges = build_spatial_edges(objects, structures)
        return SemanticSceneGraph(
            frame_id="map",
            source=source or {},
            objects=objects,
            structures=structures,
            regions=[],
            edges=edges,
        )

"""3-stage memory-safe offline semantic mapping pipeline for 15 GiB Jetson Orin.

Stages run in isolated processes so GPU VRAM is fully reclaimed between models:
  Stage 1 (stage1-detect): Extract keyframes (Bag or COLMAP+PCD) + run 2D YOLOE-seg -> save detections & crops.
  Stage 2 (stage2-embed):  Encode detection crops with MobileCLIP/SigLIP -> save float16 embeddings.
  Stage 3 (stage3-fuse):   Pure-CPU 3D Z-buffer lifting, DBSCAN, multi-view fusion, and Scene Graph export.

Usage:
  python -m go2_semantic_map.offline.run_offline_pipeline all \
      --colmap-dir ~/.ros/fast_livo2/Log/Colmap \
      --pcd ~/.ros/fast_livo2/Log/pcd/all_downsampled_points.pcd \
      --out-dir maps/semantic/corridor_01
"""

from __future__ import annotations

import argparse
import json
from pathlib import Path
import subprocess
import sys
from typing import Any

import cv2
import numpy as np
import yaml

from ..core.calibration import CameraCalibration, RigidTransform, load_calibration
from ..core.clustering import ClusteringConfig
from ..core.panoptic_map import (
    DensePanopticVoxelMap,
    PanopticMapConfig,
    attach_colmap_crops_to_objects,
    semantic_rgb,
)
from ..core.projector import ProjectionConfig
from ..core.scene_graph import SemanticSceneGraph, read_pcd_xyzrgb, write_pcd_xyzrgb
from ..core.tracker import SemanticObjectTracker, TrackerConfig
from ..perception.base import Detection2D, PerceptionBackend, VocabConfig, load_vocab
from ..perception.base_3d import (
    GENERIC_OBJECT_LABELS,
    PointCloudSegBackend,
    load_lidar_trajectory_xyz,
)
from .bag_adapter import iter_bag_keyframes
from .colmap_adapter import OfflineKeyframe, iter_colmap_keyframes


def load_pipeline_config(config_path: str | Path) -> dict[str, Any]:
    with Path(config_path).open("r", encoding="utf-8") as f:
        return yaml.safe_load(f) or {}


def _save_stage1_frame(
    work_dir: Path,
    kf: OfflineKeyframe,
    dets: list[Detection2D],
) -> dict[str, Any]:
    kf_dir = work_dir / "keyframes"
    det_dir = work_dir / "stage1_dets"
    crop_dir = work_dir / "stage1_crops"
    kf_dir.mkdir(parents=True, exist_ok=True)
    det_dir.mkdir(parents=True, exist_ok=True)
    crop_dir.mkdir(parents=True, exist_ok=True)

    tag = f"kf_{kf.index:05d}"
    img_rel = f"keyframes/{tag}.jpg"
    pts_rel = f"keyframes/{tag}_pts.npy"
    cv2.imwrite(str(work_dir / img_rel), kf.image_bgr_undistorted, [cv2.IMWRITE_JPEG_QUALITY, 92])
    np.save(work_dir / pts_rel, kf.local_pts_odom.astype(np.float32))

    h, w = kf.image_bgr_undistorted.shape[:2]
    det_meta: list[dict[str, Any]] = []
    packed_masks: list[np.ndarray] = []

    for di, d in enumerate(dets):
        x1, y1, x2, y2 = [float(v) for v in d.bbox_xyxy]
        cx1 = max(0, int(np.floor(x1)) - 4)
        cy1 = max(0, int(np.floor(y1)) - 4)
        cx2 = min(w, int(np.ceil(x2)) + 4)
        cy2 = min(h, int(np.ceil(y2)) + 4)

        crop_rel = None
        if cx2 > cx1 + 4 and cy2 > cy1 + 4:
            crop_rel = f"stage1_crops/{tag}_det{di:03d}.jpg"
            cv2.imwrite(str(work_dir / crop_rel), kf.image_bgr_undistorted[cy1:cy2, cx1:cx2])

        packed_masks.append(np.packbits(d.mask.astype(np.uint8).reshape(-1)))
        det_meta.append(
            {
                "label": d.label,
                "category_group": d.category_group,
                "score": float(d.score),
                "bbox_xyxy": [x1, y1, x2, y2],
                "crop_rel": crop_rel,
            }
        )

    masks_rel = f"stage1_dets/{tag}_masks.npz"
    if packed_masks:
        np.savez_compressed(
            work_dir / masks_rel,
            packed=np.stack(packed_masks, axis=0),
            shape=np.array([h, w], dtype=np.int32),
        )
    else:
        np.savez_compressed(
            work_dir / masks_rel,
            packed=np.empty((0, 0), dtype=np.uint8),
            shape=np.array([h, w], dtype=np.int32),
        )

    return {
        "index": kf.index,
        "stamp_ns": kf.stamp_ns,
        "image_name": kf.image_name,
        "img_rel": img_rel,
        "pts_rel": pts_rel,
        "masks_rel": masks_rel,
        "T_odom_imu": kf.T_odom_imu.as_matrix().tolist(),
        "T_cam_odom": kf.T_cam_odom.as_matrix().tolist(),
        "T_map_odom": kf.T_map_odom.as_matrix().tolist(),
        "detections": det_meta,
    }


def run_stage1(
    calib: CameraCalibration,
    cfg: dict[str, Any],
    work_dir: Path,
    backend: PerceptionBackend,
    colmap_dir: str | None = None,
    pcd_path: str | None = None,
    bag_path: str | None = None,
    max_keyframes: int | None = None,
) -> Path:
    """Stage 1: extract keyframes and run 2D fixed + open-vocabulary segmentation."""
    kf_cfg = cfg.get("keyframe", {})
    if bag_path:
        kfs = iter_bag_keyframes(
            bag_path=bag_path,
            calib=calib,
            min_translation_m=float(kf_cfg.get("min_translation_m", 0.30)),
            min_rotation_deg=float(kf_cfg.get("min_rotation_deg", 15.0)),
            max_time_sync_ms=float(kf_cfg.get("max_time_sync_ms", 25.0)),
            sliding_window_scans=int(kf_cfg.get("sliding_window_scans", 10)),
            sliding_window_radius_m=float(kf_cfg.get("sliding_window_radius_m", 10.0)),
            sliding_window_voxel_m=float(kf_cfg.get("sliding_window_voxel_m", 0.03)),
            max_keyframes=max_keyframes,
        )
        source_mode = "offline_bag"
    elif colmap_dir and pcd_path:
        kfs = iter_colmap_keyframes(
            colmap_dir=colmap_dir,
            pcd_path=pcd_path,
            calib=calib,
            min_translation_m=float(kf_cfg.get("min_translation_m", 0.30)),
            min_rotation_deg=float(kf_cfg.get("min_rotation_deg", 15.0)),
            local_radius_m=float(kf_cfg.get("sliding_window_radius_m", 10.0)),
            max_keyframes=max_keyframes,
        )
        source_mode = "offline_colmap"
    else:
        raise ValueError("Stage 1 requires either --bag or both --colmap-dir and --pcd.")

    work_dir.mkdir(parents=True, exist_ok=True)
    frames_manifest: list[dict[str, Any]] = []
    for kf in kfs:
        dets = backend.infer(kf.image_bgr_undistorted)
        rec = _save_stage1_frame(work_dir, kf, dets)
        frames_manifest.append(rec)
        print(f"[stage1] kf={kf.index:04d} pts={kf.local_pts_odom.shape[0]} dets={len(dets)}")

    manifest_path = work_dir / "stage1_manifest.json"
    with manifest_path.open("w", encoding="utf-8") as f:
        json.dump({"source_mode": source_mode, "frames": frames_manifest}, f, indent=2)
    print(f"[stage1] Saved {len(frames_manifest)} keyframes to {manifest_path}")
    return manifest_path


def run_stage2(
    work_dir: Path,
    cfg: dict[str, Any],
    device: str | None = None,
) -> Path:
    """Stage 2: encode saved object crops using MobileCLIP/SigLIP in an isolated process."""
    from ..perception.yoloe_torch import OpenClipEmbedder

    manifest_path = work_dir / "stage1_manifest.json"
    with manifest_path.open("r", encoding="utf-8") as f:
        manifest = json.load(f)

    perc_cfg = cfg.get("perception", {})
    embedder = OpenClipEmbedder(
        model_name=str(perc_cfg.get("clip_model", "MobileCLIP-S2")),
        pretrained=str(perc_cfg.get("clip_pretrained", "datacompdr")),
        device=device,
    )

    emb_dir = work_dir / "stage2_embs"
    emb_dir.mkdir(parents=True, exist_ok=True)

    total_crops = 0
    for frame in manifest["frames"]:
        idx = int(frame["index"])
        dets = frame["detections"]
        valid_pos: list[int] = []
        crops: list[np.ndarray] = []
        for di, d in enumerate(dets):
            if d["category_group"] == "dynamic" or not d.get("crop_rel"):
                continue
            crop_img = cv2.imread(str(work_dir / d["crop_rel"]), cv2.IMREAD_COLOR)
            if crop_img is not None and crop_img.size > 0:
                valid_pos.append(di)
                crops.append(crop_img)

        if crops:
            embs = embedder.encode_crops(crops)
            dim = embs.shape[1]
            full_embs = np.zeros((len(dets), dim), dtype=np.float16)
            valid_mask = np.zeros(len(dets), dtype=bool)
            for row_i, di in enumerate(valid_pos):
                full_embs[di] = embs[row_i].astype(np.float16)
                valid_mask[di] = True
            total_crops += len(crops)
        else:
            full_embs = np.empty((0, 0), dtype=np.float16)
            valid_mask = np.zeros(len(dets), dtype=bool)

        np.savez_compressed(emb_dir / f"kf_{idx:05d}.npz", embeddings=full_embs, valid=valid_mask)

    print(f"[stage2] Encoded {total_crops} crops across {len(manifest['frames'])} keyframes.")
    return emb_dir


def run_stage3(
    calib: CameraCalibration,
    cfg: dict[str, Any],
    work_dir: Path,
    out_dir: Path,
    include_tentative: bool = False,
) -> Path:
    """Stage 3: pure-CPU 3D projection, DBSCAN clustering, multi-view fusion, and Scene Graph save."""
    manifest_path = work_dir / "stage1_manifest.json"
    with manifest_path.open("r", encoding="utf-8") as f:
        manifest = json.load(f)

    p_cfg = cfg.get("projection", {})
    c_cfg = cfg.get("clustering", {})
    t_cfg = cfg.get("tracker", {})
    sg_cfg = cfg.get("scene_graph", {})

    tracker = SemanticObjectTracker(
        calib=calib,
        proj_cfg=ProjectionConfig(
            min_depth_m=float(p_cfg.get("min_depth_m", 0.50)),
            max_depth_m=float(p_cfg.get("max_depth_m", 10.0)),
            mask_erode_px=int(p_cfg.get("mask_erode_px", 3)),
            zbuffer_cell_px=int(p_cfg.get("zbuffer_cell_px", 4)),
            zbuffer_margin_m=float(p_cfg.get("zbuffer_margin_m", 0.15)),
        ),
        clust_cfg=ClusteringConfig(
            voxel_size_m=float(c_cfg.get("voxel_size_m", 0.04)),
            dbscan_eps_m=float(c_cfg.get("dbscan_eps_m", 0.12)),
            dbscan_min_samples=int(c_cfg.get("dbscan_min_samples", 8)),
            min_points=int(c_cfg.get("min_points", 15)),
            max_points_per_instance=int(c_cfg.get("max_points_per_instance", 2000)),
        ),
        tracker_cfg=TrackerConfig(
            match_dist_max_m=float(t_cfg.get("match_dist_max_m", 1.50)),
            w_geo=float(t_cfg.get("w_geo", 0.55)),
            w_sem=float(t_cfg.get("w_sem", 0.45)),
            same_label_bonus=float(t_cfg.get("same_label_bonus", 0.15)),
            match_threshold=float(t_cfg.get("match_threshold", 0.45)),
            min_observations=int(t_cfg.get("min_observations", 2)),
            voxel_size_m=float(t_cfg.get("voxel_size_m", 0.04)),
            max_points_per_object=int(t_cfg.get("max_points_per_object", 2000)),
            reproject_translation_m=float(t_cfg.get("reproject_translation_m", 0.05)),
            reproject_yaw_deg=float(t_cfg.get("reproject_yaw_deg", 1.0)),
            dedup_dist_m=float(t_cfg.get("dedup_dist_m", 0.60)),
            dedup_iou_thresh=float(t_cfg.get("dedup_iou_thresh", 0.25)),
            standoff_distance_m=float(sg_cfg.get("standoff_distance_m", 0.70)),
        ),
    )

    emb_dir = work_dir / "stage2_embs"
    for frame in manifest["frames"]:
        idx = int(frame["index"])
        img = cv2.imread(str(work_dir / frame["img_rel"]), cv2.IMREAD_COLOR)
        pts_odom = np.load(work_dir / frame["pts_rel"]).astype(np.float64)
        T_odom_imu = RigidTransform.from_matrix(np.asarray(frame["T_odom_imu"], dtype=np.float64))
        T_cam_odom = RigidTransform.from_matrix(np.asarray(frame["T_cam_odom"], dtype=np.float64))
        T_map_odom = RigidTransform.from_matrix(np.asarray(frame["T_map_odom"], dtype=np.float64))

        m_data = np.load(work_dir / frame["masks_rel"])
        packed = m_data["packed"]
        h, w = int(m_data["shape"][0]), int(m_data["shape"][1])

        embs = None
        emb_valid = None
        emb_file = emb_dir / f"kf_{idx:05d}.npz"
        if emb_file.exists():
            e_data = np.load(emb_file)
            embs = e_data["embeddings"]
            emb_valid = e_data["valid"]

        dets: list[Detection2D] = []
        for di, d in enumerate(frame["detections"]):
            flat = np.unpackbits(packed[di])[: h * w]
            mask = flat.reshape(h, w).astype(bool)
            emb = None
            if embs is not None and emb_valid is not None and di < len(emb_valid) and emb_valid[di]:
                emb = embs[di].astype(np.float32)
            dets.append(
                Detection2D(
                    label=str(d["label"]),
                    category_group=str(d["category_group"]),
                    score=float(d["score"]),
                    bbox_xyxy=np.asarray(d["bbox_xyxy"], dtype=np.float32),
                    mask=mask,
                    embedding=emb,
                )
            )

        summary = tracker.update(
            stamp_ns=int(frame["stamp_ns"]),
            pts_odom=pts_odom,
            T_odom_imu=T_odom_imu,
            T_map_odom=T_map_odom,
            detections=dets,
            image_undistorted=img,
            T_cam_odom_override=T_cam_odom,
        )
        print(
            f"[stage3] kf={idx:04d} inst3d={summary['instances_3d']} "
            f"matched={summary['matched']} created={summary['created']} total={summary['total_entities']}"
        )

    sg = tracker.build_scene_graph(
        source={
            "slam": "fast_livo2 + go2_slam_backend",
            "mode": manifest.get("source_mode", "offline"),
            "keyframes": tracker.processed_keyframes,
            "reprojections": tracker.reprojection_count,
        },
        include_tentative=include_tentative,
    )
    json_path = sg.save(out_dir)
    print(
        f"[stage3] Saved scene graph -> {json_path} "
        f"(objects={len(sg.objects)}, structures={len(sg.structures)}, edges={len(sg.edges)})"
    )
    return json_path


def run_3d_stage1_seg(
    cfg: dict[str, Any],
    pcd_path: str | Path,
    out_dir: Path,
    backend_3d: PointCloudSegBackend | None = None,
    colmap_dir: str | Path | None = None,
    calib: CameraCalibration | None = None,
    poses_path: str | Path | None = None,
    preset_override: str | None = None,
    device: str | None = None,
) -> Path:
    """Native 3D Stage 1: full-scene 3D semantic + panoptic voxel segmentation & Scene Graph export."""
    pcd_file = Path(pcd_path).expanduser()
    if not pcd_file.is_file():
        raise FileNotFoundError(f"PCD file not found: {pcd_file}")

    pts, rgb = read_pcd_xyzrgb(pcd_file)
    if poses_path is None:
        cand_poses = pcd_file.parent / "lidar_poses.txt"
        if cand_poses.is_file():
            poses_path = cand_poses
    poses_xyz = load_lidar_trajectory_xyz(poses_path)

    p3d_cfg = cfg.get("perception_3d", {})
    preset_name = str(preset_override or p3d_cfg.get("offline_preset", "ptv3_scannet200"))
    if backend_3d is None:
        from ..perception.ptv3_backend import PTv3SegBackend

        backend_3d = PTv3SegBackend(
            preset=preset_name,
            device=device,
            grid_size_m=float(p3d_cfg.get("grid_size_m", 0.02)),
            tile_size_m=float(p3d_cfg.get("tile_size_m", 9.0)),
            tile_stride_m=float(p3d_cfg.get("tile_stride_m", 6.0)),
            max_tile_points=int(p3d_cfg.get("max_tile_points", 160_000)),
            tta_rotations=int(p3d_cfg.get("tta_rotations", 1)),
            normal_k=int(p3d_cfg.get("normal_k", 25)),
        )

    seg_res = backend_3d.infer_points(pts, rgb_u8=rgb, sensor_origins=poses_xyz)

    pan_cfg_raw = cfg.get("panoptic", {})
    sg_cfg_raw = cfg.get("scene_graph", {})
    pan_cfg = PanopticMapConfig(
        voxel_size_m=float(pan_cfg_raw.get("voxel_size_m", 0.03)),
        smooth_knn=int(pan_cfg_raw.get("smooth_knn", 9)),
        smooth_radius_m=float(pan_cfg_raw.get("smooth_radius_m", 0.12)),
        thing_dbscan_eps_m=float(pan_cfg_raw.get("thing_dbscan_eps_m", 0.14)),
        thing_min_samples=int(pan_cfg_raw.get("thing_min_samples", 8)),
        thing_min_points=int(pan_cfg_raw.get("thing_min_points", 24)),
        thing_min_conf=float(pan_cfg_raw.get("thing_min_conf", 0.22)),
        generic_min_points=int(pan_cfg_raw.get("generic_min_points", 65)),
        generic_min_conf=float(pan_cfg_raw.get("generic_min_conf", 0.42)),
        feat_sim_thresh=float(pan_cfg_raw.get("feat_sim_thresh", 0.52)),
        snap_radius_m=float(pan_cfg_raw.get("snap_radius_m", 0.08)),
        landmark_dbscan_eps_m=float(pan_cfg_raw.get("landmark_dbscan_eps_m", 0.22)),
        landmark_min_samples=int(pan_cfg_raw.get("landmark_min_samples", 10)),
        landmark_min_points=int(pan_cfg_raw.get("landmark_min_points", 32)),
        exclude_dynamic_from_graph=bool(pan_cfg_raw.get("exclude_dynamic_from_graph", True)),
        standoff_distance_m=float(sg_cfg_raw.get("standoff_distance_m", 0.70)),
        ema_alpha=float(pan_cfg_raw.get("ema_alpha", 0.45)),
    )

    pmap = DensePanopticVoxelMap(pan_cfg)
    pmap.integrate_cloud(pts, rgb, seg_res)
    sg = pmap.build_panoptic_and_scene_graph(
        source_meta={
            "slam": "fast_livo2 + go2_slam_backend",
            "mode": "offline_3d_panoptic",
            "model_3d": preset_name,
            "dense_points": int(len(pts)),
            "voxels": int(pmap.num_voxels),
        }
    )

    crops_attached = 0
    if colmap_dir and calib is not None and Path(colmap_dir).exists():
        crops_attached = attach_colmap_crops_to_objects(sg.objects, colmap_dir, calib, pts)

    json_path = pmap.save_panoptic_outputs(out_dir, sg, dense_pts_xyz=pts)
    print(
        f"[3d-stage1] Saved dense 3D panoptic map -> {json_path} "
        f"(pts={len(pts)}, voxels={pmap.num_voxels}, objects={len(sg.objects)}, "
        f"structures={len(sg.structures)}, edges={len(sg.edges)}, crops={crops_attached})"
    )
    return json_path


def run_3d_stage2_embed(
    out_dir: Path,
    cfg: dict[str, Any],
    extra_vocab: list[str] | None = None,
    device: str | None = None,
) -> Path:
    """Native 3D Stage 2: encode 3D object camera crops with MobileCLIP in an isolated process."""
    from ..perception.yoloe_torch import OpenClipEmbedder

    sg = SemanticSceneGraph.load(out_dir)
    valid_objs: list[int] = []
    crops_bgr: list[np.ndarray] = []
    for idx, obj in enumerate(sg.objects):
        if not obj.best_crop:
            continue
        crop_path = out_dir / obj.best_crop
        if not crop_path.is_file():
            continue
        img = cv2.imread(str(crop_path), cv2.IMREAD_COLOR)
        if img is not None and img.size > 0:
            valid_objs.append(idx)
            crops_bgr.append(img)

    json_path = out_dir / "semantic_map.json"
    if not crops_bgr:
        print("[3d-stage2] No camera crops present; skipping MobileCLIP embedding.")
        return json_path

    perc_cfg = cfg.get("perception", {})
    embedder = OpenClipEmbedder(
        model_name=str(perc_cfg.get("clip_model", "MobileCLIP-S2")),
        pretrained=str(perc_cfg.get("clip_pretrained", "datacompdr")),
        device=device,
    )
    embs = embedder.encode_crops(crops_bgr)

    # Optional open-vocabulary refinement for generic 3D classes ("furniture", "object")
    vocab = load_vocab(perc_cfg.get("vocab_file", "src/go2_semantic_map/config/vocab_default.yaml"))
    if extra_vocab:
        vocab.add_open_vocab(extra_vocab)
    cand_prompts = list(vocab.object)
    prompt_embs: np.ndarray | None = None
    if cand_prompts:
        prompt_embs = np.stack([embedder.encode_text(f"a photo of a {p}") for p in cand_prompts], axis=0)

    emb_rows: list[np.ndarray] = []
    relabeled_inst: dict[int, str] = {}
    for row_i, obj_i in enumerate(valid_objs):
        vec = embs[row_i]
        obj = sg.objects[obj_i]
        obj.embedding_idx = len(emb_rows)
        emb_rows.append(vec.astype(np.float16))

        if prompt_embs is not None:
            sims = prompt_embs @ vec
            best_pi = int(np.argmax(sims))
            best_sim = float(sims[best_pi])
            best_lbl = cand_prompts[best_pi]
            if obj.label in GENERIC_OBJECT_LABELS and best_sim >= 0.27:
                obj.label = best_lbl
                if obj.id.startswith("obj_"):
                    try:
                        relabeled_inst[int(obj.id.split("_")[-1])] = best_lbl
                    except ValueError:
                        pass
            if best_sim >= 0.25 and all(t.get("label") != best_lbl for t in obj.top_labels):
                obj.top_labels.append({"label": best_lbl, "score": round(best_sim, 4)})

    np.save(out_dir / "embeddings.npy", np.stack(emb_rows, axis=0))
    with json_path.open("w", encoding="utf-8") as f:
        json.dump(sg.to_dict(), f, ensure_ascii=False, indent=2)

    labels_npz = out_dir / "panoptic_labels.npz"
    if relabeled_inst and labels_npz.is_file():
        with np.load(labels_npz) as zdata:
            xyz_p = zdata["xyz"].copy()
            sem_p = zdata["sem_id"].copy()
            inst_p = zdata["inst_id"].copy()
            conf_p = zdata["conf"].copy()
            cls_list = [str(c) for c in zdata["class_names"].tolist()]
        cls_to_id = {c: idx for idx, c in enumerate(cls_list)}
        for iid, new_lbl in relabeled_inst.items():
            cid = cls_to_id.get(new_lbl)
            if cid is None:
                cid = len(cls_list)
                cls_list.append(new_lbl)
                cls_to_id[new_lbl] = cid
            sem_p[inst_p == iid] = cid
        np.savez_compressed(
            labels_npz,
            xyz=xyz_p,
            sem_id=sem_p,
            inst_id=inst_p,
            conf=conf_p,
            class_names=np.array(cls_list, dtype="<U32"),
        )
        lut_sem = np.array([semantic_rgb(lbl) for lbl in cls_list], dtype=np.uint8)
        if len(xyz_p) > 0:
            write_pcd_xyzrgb(out_dir / "semantic_cloud.pcd", xyz_p, lut_sem[sem_p])

    print(f"[3d-stage2] Encoded {len(emb_rows)} 3D object crops -> {out_dir / 'embeddings.npy'}")
    return json_path


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(description="Offline 2D-lifting & 3D-panoptic semantic mapping pipeline.")
    parser.add_argument(
        "stage",
        choices=[
            "stage1-detect",
            "stage2-embed",
            "stage3-fuse",
            "all",
            "3d-stage1-seg",
            "3d-stage2-embed",
            "3d-panoptic",
        ],
    )
    parser.add_argument("--config", default="src/go2_semantic_map/config/semantic_map.yaml")
    parser.add_argument("--colmap-dir", default=None)
    parser.add_argument("--pcd", default=None)
    parser.add_argument("--poses-file", default=None, help="Optional TUM lidar_poses.txt for normal orientation.")
    parser.add_argument("--bag", default=None)
    parser.add_argument("--work-dir", default=None, help="Intermediate stage directory (defaults to <out-dir>/_work).")
    parser.add_argument("--out-dir", required=True, help="Final semantic map output directory.")
    parser.add_argument("--preset-3d", default=None, help="3D model preset (e.g. ptv3_scannet200, ptv3_scannet).")
    parser.add_argument("--extra-vocab", nargs="*", default=[], help="Extra open-vocabulary prompts.")
    parser.add_argument("--max-keyframes", type=int, default=None)
    parser.add_argument("--skip-clip", action="store_true", help="Skip Stage 2 CLIP crop embeddings.")
    parser.add_argument("--include-tentative", action="store_true")
    parser.add_argument("--device", default=None)
    args = parser.parse_args(argv)

    out_dir = Path(args.out_dir)
    work_dir = Path(args.work_dir) if args.work_dir else (out_dir / "_work")

    if args.stage == "3d-panoptic":
        if not args.pcd:
            raise ValueError("3d-panoptic requires --pcd <path/to/points.pcd>.")
        base_cmd = [
            sys.executable,
            "-m",
            "go2_semantic_map.offline.run_offline_pipeline",
        ]
        common = ["--config", args.config, "--out-dir", str(out_dir)]
        if args.device:
            common += ["--device", args.device]

        s1_cmd = base_cmd + ["3d-stage1-seg", "--pcd", args.pcd] + common
        if args.colmap_dir:
            s1_cmd += ["--colmap-dir", args.colmap_dir]
        if args.poses_file:
            s1_cmd += ["--poses-file", args.poses_file]
        if args.preset_3d:
            s1_cmd += ["--preset-3d", args.preset_3d]
        subprocess.run(s1_cmd, check=True)

        crops_dir = out_dir / "crops"
        has_crops = crops_dir.is_dir() and any(crops_dir.glob("*.jpg"))
        if not args.skip_clip and has_crops:
            s2_cmd = base_cmd + ["3d-stage2-embed"] + common
            if args.extra_vocab:
                s2_cmd += ["--extra-vocab", *args.extra_vocab]
            subprocess.run(s2_cmd, check=True)
        return 0

    if args.stage == "all":
        base_cmd = [
            sys.executable,
            "-m",
            "go2_semantic_map.offline.run_offline_pipeline",
        ]
        common = ["--config", args.config, "--work-dir", str(work_dir), "--out-dir", str(out_dir)]
        if args.device:
            common += ["--device", args.device]

        s1_cmd = base_cmd + ["stage1-detect"] + common
        if args.colmap_dir:
            s1_cmd += ["--colmap-dir", args.colmap_dir]
        if args.pcd:
            s1_cmd += ["--pcd", args.pcd]
        if args.bag:
            s1_cmd += ["--bag", args.bag]
        if args.extra_vocab:
            s1_cmd += ["--extra-vocab", *args.extra_vocab]
        if args.max_keyframes is not None:
            s1_cmd += ["--max-keyframes", str(args.max_keyframes)]

        subprocess.run(s1_cmd, check=True)
        if not args.skip_clip:
            subprocess.run(base_cmd + ["stage2-embed"] + common, check=True)
        s3_cmd = base_cmd + ["stage3-fuse"] + common
        if args.include_tentative:
            s3_cmd.append("--include-tentative")
        subprocess.run(s3_cmd, check=True)
        return 0

    cfg = load_pipeline_config(args.config)
    cal_cfg = cfg.get("calibration", {})
    calib = load_calibration(
        cal_cfg.get("livo_config", "src/fast_livo2/config/go2_mid360.yaml"),
        cal_cfg.get("camera_config", "src/fast_livo2/config/camera_go2_front.yaml"),
    )

    if args.stage == "stage1-detect":
        from ..perception.yoloe_torch import YoloeSegBackend

        perc_cfg = cfg.get("perception", {})
        vocab = load_vocab(perc_cfg.get("vocab_file", "src/go2_semantic_map/config/vocab_default.yaml"))
        if args.extra_vocab:
            vocab.add_open_vocab(args.extra_vocab)

        backend = YoloeSegBackend(
            vocab=vocab,
            model_path=str(perc_cfg.get("detector_model", "yoloe-11m-seg.pt")),
            conf=float(perc_cfg.get("detector_conf", 0.30)),
            iou=float(perc_cfg.get("detector_iou", 0.50)),
            imgsz=int(perc_cfg.get("detector_imgsz", 640)),
            device=args.device,
        )
        run_stage1(
            calib=calib,
            cfg=cfg,
            work_dir=work_dir,
            backend=backend,
            colmap_dir=args.colmap_dir,
            pcd_path=args.pcd,
            bag_path=args.bag,
            max_keyframes=args.max_keyframes,
        )
    elif args.stage == "stage2-embed":
        run_stage2(work_dir=work_dir, cfg=cfg, device=args.device)
    elif args.stage == "stage3-fuse":
        run_stage3(
            calib=calib,
            cfg=cfg,
            work_dir=work_dir,
            out_dir=out_dir,
            include_tentative=args.include_tentative,
        )
    elif args.stage == "3d-stage1-seg":
        if not args.pcd:
            raise ValueError("3d-stage1-seg requires --pcd <path/to/points.pcd>.")
        run_3d_stage1_seg(
            cfg=cfg,
            pcd_path=args.pcd,
            out_dir=out_dir,
            colmap_dir=args.colmap_dir,
            calib=calib,
            poses_path=args.poses_file,
            preset_override=args.preset_3d,
            device=args.device,
        )
    elif args.stage == "3d-stage2-embed":
        run_3d_stage2_embed(
            out_dir=out_dir,
            cfg=cfg,
            extra_vocab=args.extra_vocab,
            device=args.device,
        )
    return 0


if __name__ == "__main__":
    raise SystemExit(main())

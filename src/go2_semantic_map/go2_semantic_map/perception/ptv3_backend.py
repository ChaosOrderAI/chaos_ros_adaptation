"""Spconv-free PointTransformerV3 (PTv3) 3D semantic & feature backend for Jetson Orin.

Supports:
  - `ptv3_scannet200`: 200-class indoor ScanNet200 segmentor (MIT license, 64-d decoder features)
  - `ptv3_scannet`:    20-class indoor ScanNet segmentor (MIT license, 64-d decoder features)
  - `utonia` / `sonata` / `concerto_large`: self-supervised 3D foundation encoders + `scannet20` head

Includes memory-safe overlapping XY sliding-window tiling (with local floor Z-centering and smooth
cosine border blending) so multi-room / multi-floor 38m+ FAST-LIVO2 maps run comfortably inside
15 GiB Jetson Orin unified memory.
"""

from __future__ import annotations

from pathlib import Path
import time
from typing import Sequence

import numpy as np

from .base_3d import (
    PointCloudSegBackend,
    PointCloudSegResult,
    SCANNET20_CLASSES,
    SCANNET200_CLASSES,
    estimate_normals,
    prepare_hybrid_colors,
)

PTV3_HF_REPO = "Pointcept/PointTransformerV3"
PTV3_HF_REVISION = "5e25cfaf759289b03db1f90f143b3dc5172929d3"
SCANNET200_CKPT_FILE = "scannet200-semseg-pt-v3m1-0-base/model/model_best.pth"


def _compute_xy_tiles(
    pts_xy: np.ndarray,
    tile_size_m: float,
    stride_m: float,
) -> list[tuple[float, float, float, float]]:
    """Generate overlapping [x0, x1, y0, y1] bounding boxes covering `pts_xy`."""
    min_xy = pts_xy.min(axis=0)
    max_xy = pts_xy.max(axis=0)
    span_x = float(max_xy[0] - min_xy[0])
    span_y = float(max_xy[1] - min_xy[1])

    def _starts(lo: float, hi: float, span: float) -> list[float]:
        if span <= tile_size_m + 1e-4:
            return [lo - 0.05]
        starts: list[float] = []
        cur = lo - 0.05
        end_limit = hi + 0.05 - tile_size_m
        while cur < end_limit - 1e-4:
            starts.append(cur)
            cur += stride_m
        starts.append(max(lo - 0.05, hi + 0.05 - tile_size_m))
        # Deduplicate nearly identical trailing starts
        dedup = [starts[0]]
        for s in starts[1:]:
            if s - dedup[-1] > 0.35:
                dedup.append(s)
            else:
                dedup[-1] = s
        return dedup

    xs = _starts(float(min_xy[0]), float(max_xy[0]), span_x)
    ys = _starts(float(min_xy[1]), float(max_xy[1]), span_y)
    tiles: list[tuple[float, float, float, float]] = []
    for x0 in xs:
        for y0 in ys:
            tiles.append((x0, x0 + tile_size_m, y0, y0 + tile_size_m))
    return tiles


def _tile_blend_weights(
    pts_xy: np.ndarray,
    x0: float,
    x1: float,
    y0: float,
    y1: float,
    margin_m: float,
) -> np.ndarray:
    """Smooth interior-peaked weight in [0.15, 1.0] suppressing tile boundary seams."""
    if margin_m <= 1e-3:
        return np.ones(len(pts_xy), dtype=np.float32)
    dx = np.minimum(pts_xy[:, 0] - x0, x1 - pts_xy[:, 0])
    dy = np.minimum(pts_xy[:, 1] - y0, y1 - pts_xy[:, 1])
    wx = np.clip(dx / margin_m, 0.0, 1.0)
    wy = np.clip(dy / margin_m, 0.0, 1.0)
    return (0.15 + 0.85 * wx * wy).astype(np.float32)


def _rotate_z(arr: np.ndarray, k_quarter: int) -> np.ndarray:
    """Exact 90-degree multiple rotation around +Z for coordinates or normals."""
    k = k_quarter % 4
    if k == 0:
        return arr
    out = arr.copy()
    if k == 1:
        out[:, 0] = -arr[:, 1]
        out[:, 1] = arr[:, 0]
    elif k == 2:
        out[:, 0] = -arr[:, 0]
        out[:, 1] = -arr[:, 1]
    else:
        out[:, 0] = arr[:, 1]
        out[:, 1] = -arr[:, 0]
    return out


class PTv3SegBackend(PointCloudSegBackend):
    """Pure-PyTorch + Triton PointTransformerV3 3D segmentation backend."""

    def __init__(
        self,
        preset: str = "ptv3_scannet200",
        weights_path: str | Path | None = None,
        device: str | None = None,
        grid_size_m: float = 0.02,
        tile_size_m: float = 9.0,
        tile_stride_m: float = 6.0,
        max_tile_points: int = 160_000,
        tta_rotations: int = 1,
        normal_k: int = 25,
        keep_features: bool = True,
        warmup: bool = False,
    ) -> None:
        import os

        os.environ.setdefault("TRITON_DEFAULT_FP_FUSION", "1")
        import torch
        import point_transformer_v3 as ptv3
        from point_transformer_v3.presets import PC_M1_RELEASE, get_preset
        from point_transformer_v3.weights import read_checkpoint, state_dict_of

        self.preset_name = preset.strip().lower()
        self.device_str = device or ("cuda" if torch.cuda.is_available() else "cpu")
        self.device = torch.device(self.device_str)
        self.grid_size_m = float(grid_size_m)
        self.tile_size_m = float(tile_size_m)
        self.tile_stride_m = float(tile_stride_m)
        self.max_tile_points = int(max_tile_points)
        self.tta_rotations = max(1, min(4, int(tta_rotations)))
        self.normal_k = int(normal_k)
        self.keep_features = bool(keep_features)

        if self.preset_name == "ptv3_scannet200":
            self._class_names = SCANNET200_CLASSES
            self._feat_cols: Sequence[str] = ("color", "normal")
            self._color_range = "signed"
            self._scale = 1.0
            if weights_path is not None:
                ckpt_file = Path(weights_path).expanduser()
            else:
                from huggingface_hub import hf_hub_download

                ckpt_file = Path(
                    hf_hub_download(
                        repo_id=PTV3_HF_REPO,
                        filename=SCANNET200_CKPT_FILE,
                        revision=PTV3_HF_REVISION,
                    )
                )
            with torch.device("meta"):
                model = ptv3.PointTransformerV3(
                    config=ptv3.Config.from_dict(PC_M1_RELEASE),
                    precision="auto",
                )
                model.attach_head(len(SCANNET200_CLASSES), 64)
            ckpt = read_checkpoint(ckpt_file)
            model.load_state_dict(state_dict_of(ckpt), strict=True, assign=True)
            model.to(self.device)
            model.eval()
            self.model = model
            if warmup and self.device.type == "cuda":
                ptv3.warmup(self.model)
        else:
            head_arg = "scannet20"
            self.model = ptv3.load(
                self.preset_name,
                device=self.device,
                precision="auto",
                head=head_arg,
                weights=weights_path,
                warmup=warmup,
            )
            p_spec = get_preset(self.preset_name)
            self._class_names = tuple(p_spec.heads[head_arg].class_names) if head_arg in p_spec.heads else SCANNET20_CLASSES
            self._feat_cols = p_spec.prepare.feat
            self._color_range = p_spec.prepare.color_range
            self._scale = p_spec.prepare.scale
            self.grid_size_m = float(p_spec.prepare.grid_size)

    @property
    def class_names(self) -> tuple[str, ...]:
        return self._class_names

    def _forward_single_chunk(
        self,
        pts_chunk: np.ndarray,
        rgb_chunk: np.ndarray,
        nrm_chunk: np.ndarray,
    ) -> tuple[np.ndarray, np.ndarray | None]:
        """Run PTv3 forward (with optional Z-rotation TTA) on a single bounded local sub-cloud."""
        import torch

        n_pts = len(pts_chunk)
        n_cls = len(self._class_names)
        if n_pts == 0:
            return np.empty((0, n_cls), dtype=np.float32), None

        # Subsample randomly if an ultra-dense tile exceeds max_tile_points, then NN-interpolate back
        sub_idx: np.ndarray | None = None
        back_idx: np.ndarray | None = None
        if n_pts > self.max_tile_points:
            rng = np.random.default_rng(42)
            sub_idx = np.sort(rng.choice(n_pts, size=self.max_tile_points, replace=False))
            if self.device.type == "cuda":
                from ..core.gpu_accel import gpu_knn1

                back_idx = gpu_knn1(pts_chunk[sub_idx], pts_chunk, hint_radius_m=0.25)
            else:
                from scipy.spatial import cKDTree

                _, back_idx = cKDTree(pts_chunk[sub_idx]).query(pts_chunk, k=1, workers=-1)
            pts_in = pts_chunk[sub_idx]
            rgb_in = rgb_chunk[sub_idx]
            nrm_in = nrm_chunk[sub_idx]
        else:
            pts_in = pts_chunk
            rgb_in = rgb_chunk
            nrm_in = nrm_chunk

        rot_steps = [0] if self.tta_rotations == 1 else (
            [0, 2] if self.tta_rotations == 2 else [0, 1, 2, 3]
        )

        probs_sum: torch.Tensor | None = None
        feats_sum: torch.Tensor | None = None
        head = self.model.seg_head
        assert head is not None

        with torch.inference_mode():
            for rot_k in rot_steps:
                c_rot = _rotate_z(pts_in, rot_k)
                n_rot = _rotate_z(nrm_in, rot_k)
                feats = self.model.embed(
                    c_rot,
                    rgb_in,
                    n_rot,
                    grid_size=self.grid_size_m,
                    feat=self._feat_cols,
                    color_range=self._color_range,
                    center=True,
                    scale=self._scale,
                )
                logits = head(feats.to(head.weight.dtype)).float()
                probs = torch.softmax(logits, dim=-1)
                probs_sum = probs if probs_sum is None else (probs_sum + probs)

                if self.keep_features:
                    # Keep compact <=64-d normalized point embedding for 3D instance separation
                    f_slice = feats[:, :64].float() if feats.shape[1] > 64 else feats.float()
                    f_norm = torch.nn.functional.normalize(f_slice, dim=-1)
                    feats_sum = f_norm if feats_sum is None else (feats_sum + f_norm)

        assert probs_sum is not None
        probs_np = (probs_sum / float(len(rot_steps))).cpu().numpy()
        feats_np: np.ndarray | None = None
        if feats_sum is not None:
            f_avg = torch.nn.functional.normalize(feats_sum, dim=-1)
            feats_np = f_avg.to(torch.float16).cpu().numpy()

        if back_idx is not None:
            probs_np = probs_np[back_idx]
            if feats_np is not None:
                feats_np = feats_np[back_idx]
        return probs_np, feats_np

    def infer_points(
        self,
        pts_xyz: np.ndarray,
        rgb_u8: np.ndarray | None = None,
        normals: np.ndarray | None = None,
        sensor_origins: np.ndarray | None = None,
    ) -> PointCloudSegResult:
        """Infer dense per-point 3D semantic classes & features over arbitrary-scale scenes."""
        import torch

        pts = np.asarray(pts_xyz, dtype=np.float32)
        n = len(pts)
        n_cls = len(self._class_names)
        if n == 0:
            return PointCloudSegResult(
                sem_ids=np.empty(0, dtype=np.int32),
                sem_scores=np.empty(0, dtype=np.float32),
                class_names=self._class_names,
                features=None,
            )

        rgb_clean, _ = prepare_hybrid_colors(pts, rgb_u8)
        if normals is None:
            normals = estimate_normals(pts, sensor_origins=sensor_origins, k=self.normal_k)
        else:
            normals = np.asarray(normals, dtype=np.float32)

        tiles = _compute_xy_tiles(pts[:, :2], self.tile_size_m, self.tile_stride_m)
        if len(tiles) == 1 and n <= self.max_tile_points:
            probs_np, feats_np = self._forward_single_chunk(pts, rgb_clean, normals)
            if (
                self.device.type == "cuda"
                and (torch.cuda.memory_reserved(self.device) - torch.cuda.memory_allocated(self.device))
                > 256 * 1024 * 1024
            ):
                torch.cuda.empty_cache()
            sem_ids = np.argmax(probs_np, axis=-1).astype(np.int32)
            sem_scores = probs_np[np.arange(n), sem_ids].astype(np.float32)
            return PointCloudSegResult(
                sem_ids=sem_ids,
                sem_scores=sem_scores,
                class_names=self._class_names,
                features=feats_np,
            )

        margin_m = max(0.5, 0.5 * (self.tile_size_m - self.tile_stride_m))
        prob_acc = np.zeros((n, n_cls), dtype=np.float32)
        weight_acc = np.zeros(n, dtype=np.float32)
        feat_dim = min(64, int(self.model.feature_channels))
        feat_acc = np.zeros((n, feat_dim), dtype=np.float32) if self.keep_features else None

        t0 = time.perf_counter()
        active_tiles = 0
        for x0, x1, y0, y1 in tiles:
            in_tile = (
                (pts[:, 0] >= x0)
                & (pts[:, 0] <= x1)
                & (pts[:, 1] >= y0)
                & (pts[:, 1] <= y1)
            )
            idx = np.flatnonzero(in_tile)
            # Tiny sparse fringe (<64 pts) needs contextual padding from neighboring meters
            if 0 < len(idx) < 64:
                pad_mask = (
                    (pts[:, 0] >= x0 - 1.5)
                    & (pts[:, 0] <= x1 + 1.5)
                    & (pts[:, 1] >= y0 - 1.5)
                    & (pts[:, 1] <= y1 + 1.5)
                )
                idx = np.flatnonzero(pad_mask)
            if len(idx) < 16:
                continue

            active_tiles += 1
            w = _tile_blend_weights(pts[idx, :2], x0, x1, y0, y1, margin_m)
            probs_t, feats_t = self._forward_single_chunk(pts[idx], rgb_clean[idx], normals[idx])
            prob_acc[idx] += probs_t * w[:, None]
            weight_acc[idx] += w
            if feat_acc is not None and feats_t is not None:
                feat_acc[idx] += feats_t.astype(np.float32) * w[:, None]

        if self.device.type == "cuda":
            torch.cuda.empty_cache()

        # Fallback for any degenerate isolated point (<16 in a wide empty sector)
        unseen = weight_acc <= 1e-8
        if np.any(unseen):
            seen_idx = np.flatnonzero(~unseen)
            if len(seen_idx) > 0:
                if self.device.type == "cuda":
                    from ..core.gpu_accel import gpu_knn1

                    nn = gpu_knn1(pts[seen_idx], pts[unseen], hint_radius_m=0.50)
                else:
                    from scipy.spatial import cKDTree

                    _, nn = cKDTree(pts[seen_idx]).query(pts[unseen], k=1, workers=2)
                prob_acc[unseen] = prob_acc[seen_idx[nn]]
                weight_acc[unseen] = 1.0
                if feat_acc is not None:
                    feat_acc[unseen] = feat_acc[seen_idx[nn]]

        inv_w = 1.0 / np.maximum(weight_acc, 1e-8)
        prob_acc *= inv_w[:, None]
        sem_ids = np.argmax(prob_acc, axis=-1).astype(np.int32)
        sem_scores = prob_acc[np.arange(n), sem_ids].astype(np.float32)

        feats_out: np.ndarray | None = None
        if feat_acc is not None:
            f_norms = np.linalg.norm(feat_acc, axis=-1, keepdims=True)
            feats_out = (feat_acc / np.maximum(f_norms, 1e-6)).astype(np.float16)

        print(
            f"[ptv3] Tiled 3D inference ({self.preset_name}): {n} pts across "
            f"{active_tiles}/{len(tiles)} tiles in {time.perf_counter() - t0:.2f}s"
        )
        return PointCloudSegResult(
            sem_ids=sem_ids,
            sem_scores=sem_scores,
            class_names=self._class_names,
            features=feats_out,
        )
